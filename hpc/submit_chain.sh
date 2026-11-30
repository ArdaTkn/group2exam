#!/bin/bash
# Chained qsub submission invoked via SSH by the Cloud Worker (Prefect / Airflow)
# Usage: ./submit_chain.sh P01_2026-07-14 2026-07-14T07:40:00Z
set -euo pipefail

FLIGHT=${1:-P01_2026-07-14}
DATE_UTC=${2:-2026-07-14T07:40:00Z}

JOB_ODM=$(qsub -v "FLIGHT=$FLIGHT" hpc/odm_flight.pbs)
echo "Submitted ODM job: $JOB_ODM"

JOB_GDAL=$(qsub -W "depend=afterok:$JOB_ODM" -v "FLIGHT=$FLIGHT,DATE_UTC=$DATE_UTC" hpc/gdal_chm_grid.pbs)
echo "Submitted GDAL/CHM/COG job: $JOB_GDAL"

JOB_YOLO=$(qsub -W "depend=afterok:$JOB_ODM" -v "FLIGHT=$FLIGHT" hpc/yolo_dung.pbs)
echo "Submitted YOLO GPU dung inference job: $JOB_YOLO"
