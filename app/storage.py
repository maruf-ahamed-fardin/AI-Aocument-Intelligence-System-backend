"""Storage abstraction supporting local filesystem and S3-compatible object storage."""
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from app.config import get_settings


class StorageBackend(Protocol):
    def save(self, filename_key: str, data: bytes) -> str: ...
    def exists(self, ref: str) -> bool: ...
    def read_bytes(self, ref: str) -> bytes: ...
    @contextmanager
    def local_path(self, ref: str) -> Iterator[Path]: ...


class LocalStorage:
    """Stores uploaded documents on disk under `settings.storage_dir`."""

    def __init__(self, base_dir: Path | None = None):
        self.base_dir = Path(base_dir) if base_dir is not None else get_settings().storage_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save(self, filename_key: str, data: bytes) -> str:
        safe_key = Path(filename_key).name
        path = self.base_dir / safe_key
        path.write_bytes(data)
        return str(path)

    def exists(self, ref: str) -> bool:
        return Path(ref).exists()

    def read_bytes(self, ref: str) -> bytes:
        return Path(ref).read_bytes()

    @contextmanager
    def local_path(self, ref: str) -> Iterator[Path]:
        yield Path(ref)


class S3Storage:
    """Stores uploaded documents in S3 or S3-compatible storage (MinIO, R2, etc.)."""

    def __init__(
        self,
        bucket: str,
        endpoint_url: str | None = None,
        region: str = "us-east-1",
        prefix: str = "documents",
    ):
        try:
            import boto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "STORAGE_BACKEND=s3 requires boto3 to be installed (`pip install boto3`)."
            ) from exc
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.client = boto3.client("s3", endpoint_url=endpoint_url, region_name=region)

    def _split_ref(self, ref: str) -> tuple[str, str]:
        if ref.startswith("s3://"):
            without_scheme = ref[len("s3://"):]
            bucket, _, key = without_scheme.partition("/")
            return bucket, key
        return self.bucket, ref

    def save(self, filename_key: str, data: bytes) -> str:
        safe_key = Path(filename_key).name
        key = f"{self.prefix}/{safe_key}" if self.prefix else safe_key
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data)
        return f"s3://{self.bucket}/{key}"

    def exists(self, ref: str) -> bool:
        bucket, key = self._split_ref(ref)
        try:
            self.client.head_object(Bucket=bucket, Key=key)
            return True
        except Exception:
            return False

    def read_bytes(self, ref: str) -> bytes:
        bucket, key = self._split_ref(ref)
        obj = self.client.get_object(Bucket=bucket, Key=key)
        return obj["Body"].read()

    @contextmanager
    def local_path(self, ref: str) -> Iterator[Path]:
        bucket, key = self._split_ref(ref)
        suffix = Path(key).suffix
        with NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            self.client.download_file(bucket, key, str(tmp_path))
            yield tmp_path
        finally:
            tmp_path.unlink(missing_ok=True)


def get_storage() -> StorageBackend:
    s = get_settings()
    if s.storage_backend.lower() == "s3":
        if not s.s3_bucket:
            raise RuntimeError("S3_BUCKET must be set when STORAGE_BACKEND=s3.")
        return S3Storage(
            bucket=s.s3_bucket,
            endpoint_url=s.s3_endpoint_url,
            region=s.s3_region,
            prefix=s.s3_prefix,
        )
    return LocalStorage(s.storage_dir)
