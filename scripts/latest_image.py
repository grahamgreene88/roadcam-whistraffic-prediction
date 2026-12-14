"""Show the newest images for one camera in R2 and open the latest one.

Usage (from the repo root):
    uv run --env-file .env python scripts/latest_image.py 704
"""

import os
import subprocess
import sys

import boto3

s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["R2_ENDPOINT_URL"],
    aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
    region_name="auto",
)
bucket = os.environ["R2_BUCKET"]
camera = sys.argv[1] if len(sys.argv) > 1 else "704"
prefix = f"raw/webcams/{camera}/"

objs = []
for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
    objs += page.get("Contents", [])
objs.sort(key=lambda o: o["Key"])  # keys are timestamps, so this is chronological

print(f"{len(objs)} images for camera {camera}")
for o in objs[-5:]:
    print(o["LastModified"].isoformat(), o["Key"])

latest = objs[-1]["Key"]
local = f"/tmp/{camera}_latest.jpg"
s3.download_file(bucket, latest, local)
subprocess.run(["open", local])  # opens in Preview
