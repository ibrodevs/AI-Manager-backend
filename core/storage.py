"""Private S3-compatible storage for call audio. Django signs short links; keys never leave the server.

`S3_ENDPOINT_URL` is the address inside the private network. A browser cannot reach it, so links for people
are signed for `S3_PUBLIC_ENDPOINT_URL`, where the reverse proxy exposes signed GET requests only."""

import hashlib

from django.conf import settings


class StorageUnavailable(Exception):
    """`code` is a stable reason without endpoints or credentials."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _client(endpoint):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=settings.S3_REGION,
        aws_access_key_id=settings.S3_ACCESS_KEY_ID,
        aws_secret_access_key=settings.S3_SECRET_ACCESS_KEY,
        config=Config(
            signature_version="s3v4",
            connect_timeout=3,
            read_timeout=10,
            retries={"max_attempts": 2},
            # Newer SDKs add checksum headers that a plain PUT to a signed link does not send.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            s3={"addressing_style": "path"},
        ),
    )


def _require():
    if not settings.AUDIO_STORAGE_ENABLED:
        raise StorageUnavailable("storage_disabled")


def _call(action):
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return action()
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        raise StorageUnavailable("object_missing" if code in {"404", "NoSuchKey", "NotFound"} else "storage_rejected") from exc
    except BotoCoreError as exc:
        raise StorageUnavailable("storage_unreachable") from exc


def presign_put(key, content_type):
    """For the voice worker, which lives in the private network."""
    _require()
    return _client(settings.S3_ENDPOINT_URL).generate_presigned_url(
        "put_object",
        Params={"Bucket": settings.S3_BUCKET, "Key": key, "ContentType": content_type},
        ExpiresIn=settings.S3_PRESIGN_TTL_SECONDS,
    )


def presign_get(key, content_type):
    _require()
    return _client(settings.S3_PUBLIC_ENDPOINT_URL or settings.S3_ENDPOINT_URL).generate_presigned_url(
        "get_object",
        Params={
            "Bucket": settings.S3_BUCKET, "Key": key,
            "ResponseContentType": content_type, "ResponseCacheControl": "private, no-store",
        },
        ExpiresIn=settings.S3_PRESIGN_TTL_SECONDS,
    )


def measure(key):
    """Size and SHA-256 of the stored bytes, read from the storage itself, not from the uploader's words."""
    _require()

    def read():
        body = _client(settings.S3_ENDPOINT_URL).get_object(Bucket=settings.S3_BUCKET, Key=key)["Body"]
        digest, size = hashlib.sha256(), 0
        for chunk in body.iter_chunks(1 << 16):
            digest.update(chunk)
            size += len(chunk)
        return size, digest.hexdigest()

    return _call(read)


def delete(key):
    _require()
    _call(lambda: _client(settings.S3_ENDPOINT_URL).delete_object(Bucket=settings.S3_BUCKET, Key=key))


def ensure_bucket():
    """Creates the private bucket when it is missing. Used by the deploy command, not by requests."""
    _require()
    client = _client(settings.S3_ENDPOINT_URL)
    try:
        _call(lambda: client.head_bucket(Bucket=settings.S3_BUCKET))
        return False
    except StorageUnavailable as exc:
        if exc.code != "object_missing":
            raise
    _call(lambda: client.create_bucket(Bucket=settings.S3_BUCKET))
    return True


def check():
    """Readiness of the bucket: `ok`, or a stable reason."""
    try:
        _require()
        _call(lambda: _client(settings.S3_ENDPOINT_URL).head_bucket(Bucket=settings.S3_BUCKET))
        return "ok"
    except StorageUnavailable as exc:
        return exc.code
