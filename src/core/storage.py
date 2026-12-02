"""Object storage client initialization and lifecycle management (S3/MinIO or native GCS)."""

import asyncio
from datetime import timedelta
from functools import lru_cache
import logging
from typing import BinaryIO, Literal

from google.auth.credentials import Signing as SigningCredentials
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.cloud import storage as gcs_storage
from google.cloud.exceptions import NotFound
import urllib3
from minio import Minio
from urllib3.util import Retry, Timeout

from src.core.config import Settings, settings

logger = logging.getLogger(__name__)
_GCS_SIGNING_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)


class StorageClient:
    """Own a reusable object storage client (MinIO/Silo S3 or native Google Cloud Storage)."""

    def __init__(self, app_settings: Settings) -> None:
        self._settings = app_settings
        self._provider: Literal["s3", "gcs"] = app_settings.storage_provider
        self._http_client: urllib3.PoolManager | None = None
        self._client: Minio | None = None
        self._gcs_client: gcs_storage.Client | None = None
        self._gcs_signing_credentials = None

        if self._provider == "gcs":
            self._gcs_client = gcs_storage.Client()
        else:
            self._http_client = urllib3.PoolManager(
                maxsize=app_settings.storage_pool_max_size,
                block=True,
                timeout=Timeout(connect=5.0, read=60.0),
                retries=Retry(
                    total=3,
                    connect=3,
                    read=2,
                    backoff_factor=0.2,
                    status_forcelist=(500, 502, 503, 504),
                ),
            )
            self._client = Minio(
                endpoint=app_settings.storage_endpoint,
                access_key=app_settings.storage_access_key,
                secret_key=app_settings.storage_secret_key,
                secure=app_settings.storage_secure,
                region=app_settings.storage_region,
                http_client=self._http_client,
            )

    @property
    def provider(self) -> Literal["s3", "gcs"]:
        """Return the active storage provider ('s3' or 'gcs')."""
        return self._provider

    @property
    def client(self) -> Minio:
        if self._client is None:
            raise RuntimeError("MinIO client is unavailable when STORAGE_PROVIDER='gcs'")
        return self._client

    @property
    def gcs_client(self) -> gcs_storage.Client:
        if self._gcs_client is None:
            raise RuntimeError("GCS client is unavailable when STORAGE_PROVIDER='s3'")
        return self._gcs_client

    @property
    def bucket_name(self) -> str:
        return self._settings.storage_bucket

    @property
    def part_size_bytes(self) -> int:
        return self._settings.storage_part_size_bytes

    def ensure_bucket(self) -> None:
        """Create the configured bucket when it does not already exist."""
        if self._provider == "gcs":
            bucket = self.gcs_client.bucket(self.bucket_name)
            if not bucket.exists():
                self.gcs_client.create_bucket(
                    bucket_or_name=self.bucket_name,
                    location=self._settings.storage_region,
                )
            return

        if not self.client.bucket_exists(self.bucket_name):
            self.client.make_bucket(
                bucket_name=self.bucket_name,
                location=self._settings.storage_region,
            )

    def upload_gcs_object(
        self,
        file_obj: BinaryIO,
        object_name: str,
        content_type: str,
    ) -> None:
        """Stream a binary file object to a Google Cloud Storage blob."""
        blob = self.gcs_client.bucket(self.bucket_name).blob(object_name)
        blob.chunk_size = self.part_size_bytes
        blob.upload_from_file(file_obj, content_type=content_type)

    def generate_gcs_signed_url(
        self,
        object_name: str,
        expires_in_seconds: int,
    ) -> str:
        """Generate a V4 signed GET URL, using IAM signBlob when running keylessly on GCP."""
        blob = self.gcs_client.bucket(self.bucket_name).blob(object_name)
        kwargs: dict[str, object] = {
            "version": "v4",
            "expiration": timedelta(seconds=expires_in_seconds),
            "method": "GET",
        }
        credentials = getattr(self.gcs_client, "_credentials", None)
        if credentials is not None and not isinstance(credentials, SigningCredentials):
            # Storage client ADC defaults to devstorage.* scopes, which Cloud Run's
            # metadata server honors; IAM signBlob requires cloud-platform or iam scope.
            signing_creds = self._gcs_signing_credentials
            if signing_creds is None:
                signing_creds = (
                    credentials.with_scopes(_GCS_SIGNING_SCOPES)
                    if hasattr(credentials, "with_scopes")
                    else credentials
                )
                self._gcs_signing_credentials = signing_creds
            if not getattr(signing_creds, "valid", False) or not getattr(signing_creds, "token", None):
                signing_creds.refresh(GoogleAuthRequest())
            signer_email = self._settings.gcs_signing_service_account or getattr(
                signing_creds, "service_account_email", None
            )
            if signer_email:
                kwargs["service_account_email"] = signer_email
                kwargs["access_token"] = signing_creds.token
        try:
            return blob.generate_signed_url(**kwargs)
        except Exception:
            logger.exception("Failed to generate GCS signed URL for %s", object_name)
            raise

    def delete_gcs_object(self, object_name: str) -> None:
        """Delete a GCS object idempotently."""
        blob = self.gcs_client.bucket(self.bucket_name).blob(object_name)
        try:
            blob.delete()
        except NotFound:
            return

    def close(self) -> None:
        """Release pooled HTTP connections."""
        if self._http_client is not None:
            self._http_client.clear()
        if self._gcs_client is not None:
            self._gcs_client.close()


@lru_cache(maxsize=1)
def get_storage_client() -> StorageClient:
    """Return the process-wide storage client."""
    return StorageClient(settings)


async def initialize_storage() -> None:
    """Initialize storage and create the local bucket when enabled."""
    if settings.storage_auto_create_bucket:
        await asyncio.to_thread(get_storage_client().ensure_bucket)


def shutdown_storage() -> None:
    """Close pooled connections created by the process-wide client."""
    get_storage_client().close()
    get_storage_client.cache_clear()
