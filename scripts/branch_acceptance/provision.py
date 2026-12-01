"""只在隔离网络中准备空Bucket，不读取开发配置。"""

import os

import boto3

database = os.environ.get("INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL", "").split("/")[-1]
shared_prefix = os.environ.get("BRANCH_STORAGE_PREFIX")
if database != "branch_acceptance" and not (
    shared_prefix and database.startswith("branch_acceptance_")
):
    raise RuntimeError("IsolatedDatabaseRequired")
client = boto3.client(
    "s3",
    endpoint_url=os.environ.get(
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL", "http://object-storage:9000"
    ),
    aws_access_key_id=os.environ["INVOICE_INTELLIGENCE_OBJECT_STORAGE_ACCESS_KEY"],
    aws_secret_access_key=os.environ["INVOICE_INTELLIGENCE_OBJECT_STORAGE_SECRET_KEY"],
    region_name="us-east-1",
)
names = (
    tuple(shared_prefix + "-" + suffix for suffix in ("originals", "rendered", "text", "gold"))
    if shared_prefix
    else ("invoice-originals", "invoice-rendered", "invoice-derived-text", "branch-gold")
)
for name in names:
    client.create_bucket(Bucket=name)
print('{"isolated_buckets_ready":true}')
