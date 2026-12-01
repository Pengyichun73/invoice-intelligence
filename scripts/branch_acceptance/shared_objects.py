"""仅备份并恢复本批次合成Bucket，禁止任何原业务Bucket。"""

import hashlib
import json
import os
import re

import boto3


def guarded_buckets(environment):
    prefix = environment["BRANCH_STORAGE_PREFIX"]
    database = environment["INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL"].rsplit("/", 1)[-1]
    if not re.fullmatch(r"branch-[a-f0-9]{12}", prefix) or database != (
        "branch_acceptance_" + prefix.removeprefix("branch-")
    ):
        raise ValueError("Owned synthetic object namespace required")
    keys = (
        "OBJECT_STORAGE_ORIGINALS_BUCKET",
        "OBJECT_STORAGE_RENDERED_BUCKET",
        "OBJECT_STORAGE_DERIVED_TEXT_BUCKET",
        "MEMORY_GOLD_BUCKET",
    )
    buckets = [environment["INVOICE_INTELLIGENCE_" + name] for name in keys]
    expected = {prefix + "-" + suffix for suffix in ("originals", "rendered", "text", "gold")}
    if set(buckets) != expected:
        raise ValueError("Original business buckets cannot be restored")
    return buckets


def main():
    buckets = guarded_buckets(os.environ)
    client = boto3.client(
        "s3",
        endpoint_url=os.environ["INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL"],
        aws_access_key_id=os.environ["INVOICE_INTELLIGENCE_OBJECT_STORAGE_ACCESS_KEY"],
        aws_secret_access_key=os.environ["INVOICE_INTELLIGENCE_OBJECT_STORAGE_SECRET_KEY"],
        region_name="us-east-1",
    )

    def snapshot(bucket):
        result = {}
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for item in page.get("Contents", []):
                body = client.get_object(Bucket=bucket, Key=item["Key"])["Body"]
                with body:
                    result[item["Key"]] = hashlib.sha256(body.read()).hexdigest()
        return result

    counts = {}
    for bucket in buckets:
        before = snapshot(bucket)
        archive = bucket + "-backup"
        client.create_bucket(Bucket=archive)
        for key in before:
            client.copy_object(Bucket=archive, Key=key, CopySource={"Bucket": bucket, "Key": key})
        assert snapshot(archive) == before
        assert snapshot(bucket) == before
        # 删除仅作用于本批次的四个合成Bucket；备份已逐对象校验后才清空。
        keys = list(before)
        for start in range(0, len(keys), 1000):
            result = client.delete_objects(
                Bucket=bucket,
                Delete={"Objects": [{"Key": key} for key in keys[start : start + 1000]]},
            )
            assert not result.get("Errors")
        assert not snapshot(bucket)
        for key in before:
            client.copy_object(Bucket=bucket, Key=key, CopySource={"Bucket": archive, "Key": key})
        assert snapshot(bucket) == before
        counts[bucket] = len(before)
    print(json.dumps({"object_restore_passed": True, "counts": counts}))


if __name__ == "__main__":
    main()
