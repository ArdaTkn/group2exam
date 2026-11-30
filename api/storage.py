import json
from pathlib import Path
import boto3
from botocore.client import Config
from botocore.exceptions import ClientError
from api.config import settings


def get_s3_client():
    return boto3.client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT_URL,
        aws_access_key_id=settings.S3_ACCESS_KEY,
        aws_secret_access_key=settings.S3_SECRET_KEY,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        region_name="us-east-1",
    )


def ensure_buckets():
    s3 = get_s3_client()
    for bucket in (settings.S3_BUCKET, settings.S3_ARCHIVE_BUCKET):
        try:
            s3.head_bucket(Bucket=bucket)
        except ClientError:
            s3.create_bucket(Bucket=bucket)
    # Allow public read on swardsense bucket for direct STAC/COG browser inspection
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": ["*"]},
                "Action": ["s3:GetObject"],
                "Resource": [f"arn:aws:s3:::{settings.S3_BUCKET}/*"],
            }
        ],
    }
    try:
        s3.put_bucket_policy(Bucket=settings.S3_BUCKET, Policy=json.dumps(policy))
    except Exception:
        pass


def upload_file(local_path: str | Path, key: str, bucket: str | None = None, content_type: str | None = None) -> str:
    bucket = bucket or settings.S3_BUCKET
    s3 = get_s3_client()
    extra = {}
    if content_type:
        extra["ContentType"] = content_type
    s3.upload_file(str(local_path), bucket, key, ExtraArgs=extra or None)
    return f"s3://{bucket}/{key}"


def upload_json(data: dict, key: str, bucket: str | None = None) -> str:
    bucket = bucket or settings.S3_BUCKET
    s3 = get_s3_client()
    body = json.dumps(data, indent=2).encode("utf-8")
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="application/json")
    return f"s3://{bucket}/{key}"


def list_objects(prefix: str = "", bucket: str | None = None) -> list[dict]:
    bucket = bucket or settings.S3_BUCKET
    s3 = get_s3_client()
    resp = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
    items = []
    for obj in resp.get("Contents", []):
        items.append({
            "key": obj["Key"],
            "size_bytes": obj["Size"],
            "last_modified": obj["LastModified"].isoformat(),
            "s3_uri": f"s3://{bucket}/{obj['Key']}",
            "http_url": f"{settings.S3_PUBLIC_URL}/{bucket}/{obj['Key']}",
        })
    return items


def build_and_upload_stac_item(
    flight_id: str,
    pasture_id: str,
    date_utc: str,
    bbox_wgs84: list[float],
    assets_s3: dict[str, str],
    chm_calibration: dict,
    source_meta: dict | None = None,
) -> str:
    """Build a STAC 1.0.0 Item + update root catalog.json in MinIO."""
    minx, miny, maxx, maxy = bbox_wgs84
    geom = {
        "type": "Polygon",
        "coordinates": [[[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny]]],
    }
    stac_assets = {}
    roles_map = {
        "ortho_rgb": ("image/tiff; application=geotiff; profile=cloud-optimized", ["visual", "data"]),
        "dsm": ("image/tiff; application=geotiff; profile=cloud-optimized", ["data"]),
        "dtm": ("image/tiff; application=geotiff; profile=cloud-optimized", ["data"]),
        "chm_cm": ("image/tiff; application=geotiff; profile=cloud-optimized", ["data"]),
        "ndvi": ("image/tiff; application=geotiff; profile=cloud-optimized", ["data"]),
    }
    for name, s3_uri in assets_s3.items():
        if not s3_uri:
            continue
        media_type, roles = roles_map.get(name, ("application/octet-stream", ["data"]))
        stac_assets[name] = {
            "href": s3_uri,
            "type": media_type,
            "roles": roles,
            "title": name,
        }

    item = {
        "stac_version": "1.0.0",
        "type": "Feature",
        "id": flight_id,
        "bbox": bbox_wgs84,
        "geometry": geom,
        "properties": {
            "datetime": date_utc,
            "swardsense:pasture_id": pasture_id,
            "swardsense:chm_calibration": chm_calibration,
            "swardsense:source": source_meta or {},
        },
        "assets": stac_assets,
        "links": [
            {"rel": "root", "href": f"s3://{settings.S3_BUCKET}/stac/catalog.json", "type": "application/json"},
            {"rel": "self", "href": f"s3://{settings.S3_BUCKET}/stac/items/{flight_id}.json", "type": "application/json"},
        ],
    }
    item_uri = upload_json(item, f"stac/items/{flight_id}.json")

    # Update root STAC catalog
    s3 = get_s3_client()
    catalog_key = "stac/catalog.json"
    try:
        obj = s3.get_object(Bucket=settings.S3_BUCKET, Key=catalog_key)
        catalog = json.loads(obj["Body"].read().decode("utf-8"))
    except ClientError:
        catalog = {
            "stac_version": "1.0.0",
            "type": "Catalog",
            "id": "swardsense-stac",
            "title": "SwardSense Pasture Imagery Catalog",
            "description": "Cloud-Optimized GeoTIFF (COG) products for SwardSense sheep parasite risk monitoring.",
            "links": [],
        }
    existing_hrefs = {lnk.get("href") for lnk in catalog.get("links", [])}
    if item_uri not in existing_hrefs:
        catalog.setdefault("links", []).append({
            "rel": "item",
            "href": item_uri,
            "type": "application/geo+json",
            "title": flight_id,
        })
    upload_json(catalog, catalog_key)
    return item_uri
