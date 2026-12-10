import boto3
import os

S3_ENDPOINT = os.getenv("S3_ENDPOINT", "http://localhost:9000")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "minioadmin")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "minioadmin")
S3_BUCKET = os.getenv("S3_BUCKET", "metamorph-documents")

# Where ingested documents are persisted. This deployment has no object store:
# MinIO was dropped with the rest of the compose stack, so the default is the
# local volume the pipeline already writes to. "s3" restores the upload step for
# a deployment that does have one.
STORAGE_PROVIDER = os.getenv("STORAGE_PROVIDER", "local")


def store_document(local_path: str, dest_key: str = None) -> str:
    """Persist an ingested document and return its location.

    Ingestion must not fail because no object store is configured, so the local
    backend is the default and S3 is the opt-in. The file is already on the
    container volume at this point (``store_original_file`` puts it there), so
    local mode needs no copy.
    """
    if STORAGE_PROVIDER != "s3":
        return f"file://{os.path.abspath(local_path)}"
    return upload_to_s3(local_path, dest_key)


def upload_to_s3(local_path: str, dest_key: str = None) -> str:
    session = boto3.session.Session()
    s3 = session.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
    )
    dest_key = dest_key or os.path.basename(local_path)
    s3.upload_file(local_path, S3_BUCKET, dest_key)
    return f"s3://{S3_BUCKET}/{dest_key}"
