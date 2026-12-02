"""Unit tests for object storage service operations."""

from datetime import timedelta
from io import BytesIO
from unittest.mock import MagicMock

import pytest

from src.core.storage import StorageClient
from src.services.storage_service import StorageService, StorageServiceError


BUCKET_NAME = "challenge-attachments"
PART_SIZE_BYTES = 10 * 1024 * 1024


@pytest.fixture
def minio_client() -> MagicMock:
    """Provide a mocked MinIO SDK client."""
    return MagicMock()


@pytest.fixture
def storage_client(minio_client: MagicMock) -> MagicMock:
    """Provide the storage adapter expected by StorageService."""
    client = MagicMock(spec=StorageClient)
    client.client = minio_client
    client.bucket_name = BUCKET_NAME
    client.part_size_bytes = PART_SIZE_BYTES
    return client


@pytest.fixture
def storage_service(storage_client: MagicMock) -> StorageService:
    """Build the service with no real MinIO connection."""
    return StorageService(storage_client=storage_client)


async def test_upload_file_streams_binary_content(
    storage_service: StorageService,
    minio_client: MagicMock,
) -> None:
    """Pass the original binary stream to MinIO without loading it in memory."""
    content = b"challenge attachment content"
    file_obj = BytesIO(content)
    streamed_objects: list[BytesIO] = []

    def consume_stream(**kwargs) -> None:
        stream = kwargs["data"]
        streamed_objects.append(stream)
        assert stream.read() == content

    minio_client.put_object.side_effect = consume_stream

    result = await storage_service.upload_file(
        file_obj=file_obj,
        destination_path="challenges/123/attachments/proposal.pdf",
        content_type="application/pdf",
    )

    assert result == "challenges/123/attachments/proposal.pdf"
    assert streamed_objects == [file_obj]
    minio_client.put_object.assert_called_once_with(
        bucket_name=BUCKET_NAME,
        object_name="challenges/123/attachments/proposal.pdf",
        data=file_obj,
        length=-1,
        part_size=PART_SIZE_BYTES,
        content_type="application/pdf",
    )


async def test_generate_signed_url_uses_requested_expiration(
    storage_service: StorageService,
    minio_client: MagicMock,
) -> None:
    """Return the signed URL produced by MinIO with the requested lifetime."""
    expected_url = (
        "http://minio:9000/challenge-attachments/attachment.pdf?signature=test"
    )
    minio_client.presigned_get_object.return_value = expected_url

    result = await storage_service.generate_signed_url(
        storage_path="/challenges/123/attachment.pdf",
        expires_in_seconds=900,
    )

    assert result == expected_url
    minio_client.presigned_get_object.assert_called_once_with(
        bucket_name=BUCKET_NAME,
        object_name="challenges/123/attachment.pdf",
        expires=timedelta(seconds=900),
    )


async def test_delete_file_removes_object(
    storage_service: StorageService,
    minio_client: MagicMock,
) -> None:
    """Delete the normalized object path and report success."""
    result = await storage_service.delete_file("/challenges/123/attachment.pdf")

    assert result is True
    minio_client.remove_object.assert_called_once_with(
        bucket_name=BUCKET_NAME,
        object_name="challenges/123/attachment.pdf",
    )


async def test_upload_file_rejects_empty_content_type(
    storage_service: StorageService,
    minio_client: MagicMock,
) -> None:
    """Reject invalid metadata before invoking the storage provider."""
    with pytest.raises(ValueError, match="content_type cannot be empty"):
        await storage_service.upload_file(
            file_obj=BytesIO(b"content"),
            destination_path="challenges/123/attachment.bin",
            content_type="   ",
        )

    minio_client.put_object.assert_not_called()


@pytest.mark.parametrize("expires_in_seconds", [0, 604801])
async def test_generate_signed_url_rejects_invalid_expiration(
    storage_service: StorageService,
    minio_client: MagicMock,
    expires_in_seconds: int,
) -> None:
    """Reject expirations outside the MinIO-supported range."""
    with pytest.raises(
        ValueError,
        match="expires_in_seconds must be between 1 and 604800",
    ):
        await storage_service.generate_signed_url(
            storage_path="challenges/123/attachment.pdf",
            expires_in_seconds=expires_in_seconds,
        )

    minio_client.presigned_get_object.assert_not_called()


async def test_storage_path_rejects_parent_segments(
    storage_service: StorageService,
    minio_client: MagicMock,
) -> None:
    """Prevent object keys from containing directory traversal segments."""
    with pytest.raises(
        ValueError,
        match="storage_path cannot contain parent path segments",
    ):
        await storage_service.generate_signed_url("challenges/../secret.txt")

    minio_client.presigned_get_object.assert_not_called()


async def test_storage_provider_error_is_translated(
    storage_service: StorageService,
    minio_client: MagicMock,
) -> None:
    """Expose a service-level exception instead of a provider error."""
    minio_client.presigned_get_object.side_effect = OSError("connection failed")

    with pytest.raises(
        StorageServiceError,
        match="Unable to generate a signed URL",
    ):
        await storage_service.generate_signed_url(
            "challenges/123/attachment.pdf"
        )


async def test_gcs_backend_upload_sign_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise native GCS StorageClient + StorageService including IAM keyless signing."""
    from types import SimpleNamespace

    from google.cloud.exceptions import GoogleCloudError, NotFound

    from src.core.config import Settings

    fake_blob = MagicMock()
    fake_blob.generate_signed_url.return_value = "https://storage.googleapis.com/signed-v4"
    fake_bucket = MagicMock()
    fake_bucket.exists.return_value = False
    fake_bucket.blob.return_value = fake_blob

    class KeylessCreds:
        service_account_email = "sa-conecta-runner@project.iam.gserviceaccount.com"
        valid = False
        token = None

        def refresh(self, _request) -> None:
            self.valid = True
            self.token = "ya29.fake-access-token"

    fake_gcs_client = MagicMock()
    fake_gcs_client.bucket.return_value = fake_bucket
    fake_gcs_client._credentials = KeylessCreds()

    monkeypatch.setattr("src.core.storage.gcs_storage.Client", lambda: fake_gcs_client)

    cfg = Settings(
        storage_provider="gcs",
        storage_bucket="conecta-nexus-dev-challenge-attachments",
        storage_region="us-central1",
        storage_auto_create_bucket=False,
    )
    client = StorageClient(cfg)
    assert client.provider == "gcs"

    client.ensure_bucket()
    fake_gcs_client.create_bucket.assert_called_once_with(
        bucket_or_name="conecta-nexus-dev-challenge-attachments",
        location="us-central1",
    )

    service = StorageService(storage_client=client)
    payload = BytesIO(b"pdf-bytes")
    key = await service.upload_file(payload, "/challenges/abc/file.pdf", "application/pdf")
    assert key == "challenges/abc/file.pdf"
    assert fake_blob.chunk_size == cfg.storage_part_size_bytes
    fake_blob.upload_from_file.assert_called_once_with(
        payload, content_type="application/pdf"
    )

    signed = await service.generate_signed_url("challenges/abc/file.pdf", 600)
    assert signed == "https://storage.googleapis.com/signed-v4"
    fake_blob.generate_signed_url.assert_called_once_with(
        version="v4",
        expiration=timedelta(seconds=600),
        method="GET",
        service_account_email="sa-conecta-runner@project.iam.gserviceaccount.com",
        access_token="ya29.fake-access-token",
    )

    fake_blob.delete.side_effect = NotFound("already removed")
    assert await service.delete_file("challenges/abc/file.pdf") is True

    fake_blob.upload_from_file.side_effect = GoogleCloudError("gcs outage")
    with pytest.raises(StorageServiceError, match="Unable to upload object"):
        await service.upload_file(BytesIO(b"x"), "challenges/abc/file.pdf", "application/pdf")

    client.close()
    fake_gcs_client.close.assert_called_once()


async def test_gcs_cloud_run_credentials_rescoped_for_iam_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure Compute Engine ADC (devstorage-only token) is rescoped to cloud-platform."""
    from google.auth.compute_engine.credentials import Credentials as ComputeCredentials

    from src.core.config import Settings

    base_creds = ComputeCredentials(
        scopes=("https://www.googleapis.com/auth/devstorage.full_control",)
    )
    base_creds.token = "ya29.devstorage-only-token"

    rescoped_refresh_calls = 0

    def fake_with_scopes(scopes):
        assert scopes == ("https://www.googleapis.com/auth/cloud-platform",)
        scoped = ComputeCredentials(scopes=scopes)

        def fake_refresh(_request) -> None:
            nonlocal rescoped_refresh_calls
            rescoped_refresh_calls += 1
            scoped.token = "ya29.cloud-platform-token"
            scoped._service_account_email = (
                "sa-conecta-runner@project.iam.gserviceaccount.com"
            )

        scoped.refresh = fake_refresh  # type: ignore[method-assign]
        return scoped

    monkeypatch.setattr(base_creds, "with_scopes", fake_with_scopes)

    fake_blob = MagicMock()
    fake_blob.generate_signed_url.return_value = "https://storage.googleapis.com/signed-v4"
    fake_bucket = MagicMock()
    fake_bucket.blob.return_value = fake_blob
    fake_gcs_client = MagicMock()
    fake_gcs_client.bucket.return_value = fake_bucket
    fake_gcs_client._credentials = base_creds

    monkeypatch.setattr("src.core.storage.gcs_storage.Client", lambda: fake_gcs_client)

    cfg = Settings(
        storage_provider="gcs",
        storage_bucket="conecta-nexus-dev-challenge-attachments",
        storage_region="us-central1",
        storage_auto_create_bucket=False,
    )
    service = StorageService(storage_client=StorageClient(cfg))

    url = await service.generate_signed_url("challenges/abc/spec.pdf", 600)
    assert url == "https://storage.googleapis.com/signed-v4"
    assert rescoped_refresh_calls == 1
    fake_blob.generate_signed_url.assert_called_once_with(
        version="v4",
        expiration=timedelta(seconds=600),
        method="GET",
        service_account_email="sa-conecta-runner@project.iam.gserviceaccount.com",
        access_token="ya29.cloud-platform-token",
    )

