import os


class Settings:
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "postgresql://swardsense:swardsense@db:5432/swardsense",
    )
    S3_ENDPOINT_URL: str = os.getenv("S3_ENDPOINT_URL", "http://minio:9000")
    S3_PUBLIC_URL: str = os.getenv("S3_PUBLIC_URL", "http://localhost:9000")
    S3_ACCESS_KEY: str = os.getenv("S3_ACCESS_KEY", "minioadmin")
    S3_SECRET_KEY: str = os.getenv("S3_SECRET_KEY", "minioadmin")
    S3_BUCKET: str = os.getenv("S3_BUCKET", "swardsense")
    S3_ARCHIVE_BUCKET: str = os.getenv("S3_ARCHIVE_BUCKET", "swardsense-raw-archive")
    TITILER_INTERNAL_URL: str = os.getenv("TITILER_INTERNAL_URL", "http://titiler:80")
    TITILER_PUBLIC_URL: str = os.getenv("TITILER_PUBLIC_URL", "http://localhost:8080")
    COMPUTATION_CRS: str = "EPSG:3059"
    EXCHANGE_CRS: str = "EPSG:4326"
    DATA_DIR: str = os.getenv("DATA_DIR", "/app/data")


settings = Settings()
