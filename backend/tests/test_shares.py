import io
import time
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.config import settings
from app.storage import save_upload_file_chunked

client = TestClient(app)


def test_create_text_share():
    response = client.post(
        "/api/shares",
        data={"text": "Hello QuickShare! This is a test message."}
    )
    assert response.status_code == 201
    data = response.json()
    assert "code" in data
    assert len(data["code"]) == 6
    assert data["code"].isdigit()
    assert data["has_text"] is True
    assert data["file_count"] == 0
    assert data["expires_in_seconds"] == 600


def test_create_and_retrieve_text_share():
    # 1. Create
    msg = "Confidential Wi-Fi Password: SuperSecret123"
    create_res = client.post(
        "/api/shares",
        data={"text": msg}
    )
    assert create_res.status_code == 201
    code = create_res.json()["code"]

    # 2. Retrieve
    get_res = client.get(f"/api/shares/{code}")
    assert get_res.status_code == 200
    share_data = get_res.json()
    assert share_data["code"] == code
    assert share_data["text_content"] == msg
    assert share_data["remaining_seconds"] > 0
    assert len(share_data["files"]) == 0


def test_create_and_retrieve_file_share():
    file_content = b"Binary or text test data inside uploaded file."
    files = [
        ("files", ("test_note.txt", io.BytesIO(file_content), "text/plain"))
    ]
    create_res = client.post(
        "/api/shares",
        data={"text": "Here is the file you requested"},
        files=files
    )
    assert create_res.status_code == 201
    code = create_res.json()["code"]
    assert create_res.json()["file_count"] == 1

    # Retrieve metadata
    get_res = client.get(f"/api/shares/{code}")
    assert get_res.status_code == 200
    data = get_res.json()
    assert len(data["files"]) == 1
    file_info = data["files"][0]
    assert file_info["original_filename"] == "test_note.txt"
    assert file_info["file_size"] == len(file_content)

    # Download file
    download_res = client.get(f"/api/shares/{code}/files/{file_info['id']}")
    assert download_res.status_code == 200
    assert download_res.content == file_content
    assert download_res.headers.get("x-content-type-options") == "nosniff"


def test_download_all_as_zip():
    files = [
        ("files", ("file1.txt", io.BytesIO(b"Content 1"), "text/plain")),
        ("files", ("file2.txt", io.BytesIO(b"Content 2"), "text/plain")),
    ]
    create_res = client.post("/api/shares", files=files)
    assert create_res.status_code == 201
    code = create_res.json()["code"]

    download_zip_res = client.get(f"/api/shares/{code}/download-all")
    assert download_zip_res.status_code == 200
    assert download_zip_res.headers.get("content-type") == "application/zip"
    assert len(download_zip_res.content) > 0


def test_invalid_code_returns_404():
    res = client.get("/api/shares/999999")
    assert res.status_code == 404

    # Non-digit or wrong length code
    res_bad = client.get("/api/shares/abc")
    assert res_bad.status_code == 404


def test_delete_share():
    create_res = client.post("/api/shares", data={"text": "Temporary secret"})
    code = create_res.json()["code"]

    del_res = client.delete(f"/api/shares/{code}")
    assert del_res.status_code == 204

    # Now retrieving should be 404
    get_res = client.get(f"/api/shares/{code}")
    assert get_res.status_code == 404


def test_filename_sanitization_and_traversal():
    # Attempt directory traversal in filename
    evil_filename = "../../../etc/passwd"
    files = [
        ("files", (evil_filename, io.BytesIO(b"innocent content"), "text/plain"))
    ]
    create_res = client.post("/api/shares", files=files)
    assert create_res.status_code == 201
    code = create_res.json()["code"]

    get_res = client.get(f"/api/shares/{code}")
    data = get_res.json()
    assert len(data["files"]) == 1
    # Check that ../ was stripped
    assert ".." not in data["files"][0]["original_filename"]
    assert "/" not in data["files"][0]["original_filename"]


def test_empty_share_rejected():
    res = client.post("/api/shares", data={})
    assert res.status_code == 400
    assert "At least one piece of text or one file" in res.json()["detail"]


def test_oversized_text_rejected():
    oversized_text = "x" * (settings.MAX_TEXT_LENGTH + 10)
    res = client.post("/api/shares", data={"text": oversized_text})
    assert res.status_code == 400
    assert "Text content exceeds maximum limit" in res.json()["detail"]


class _ConstantStreamUpload:
    """Minimal async UploadFile stand-in that streams fixed-size chunks without allocating large RAM buffers."""

    def __init__(self, filename: str, total_bytes: int, content_type: str = "application/octet-stream"):
        self.filename = filename
        self.content_type = content_type
        self._remaining = total_bytes
        self._block = b"\x00" * (64 * 1024)

    async def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        to_read = self._remaining if size is None or size < 0 else min(size, self._remaining)
        self._remaining -= to_read
        return self._block[:to_read] if to_read <= len(self._block) else b"\x00" * to_read


class _CountingNullWriter:
    def __init__(self):
        self.bytes_written = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def write(self, data: bytes) -> int:
        self.bytes_written += len(data)
        return len(data)


def test_default_file_size_limit_is_100mb():
    assert settings.MAX_FILE_SIZE_MB == 100
    assert settings.max_file_size_bytes == 100 * 1024 * 1024
    assert settings.max_total_share_size_bytes >= settings.max_file_size_bytes


@pytest.mark.asyncio
async def test_save_upload_file_accepts_exact_100mb_without_large_alloc(tmp_path: Path):
    limit_bytes = 100 * 1024 * 1024
    fake_upload = _ConstantStreamUpload("exact_100mb.bin", limit_bytes)
    writer = _CountingNullWriter()

    with patch("builtins.open", return_value=writer):
        original_name, stored_name, bytes_written, mime = await save_upload_file_chunked(
            upload_file=fake_upload,
            max_bytes=settings.max_file_size_bytes,
            upload_dir=tmp_path,
        )

    assert original_name == "exact_100mb.bin"
    assert stored_name.endswith(".bin")
    assert bytes_written == limit_bytes
    assert writer.bytes_written == limit_bytes
    assert mime == "application/octet-stream"


@pytest.mark.asyncio
async def test_save_upload_file_rejects_above_100mb_and_cleans_partial(tmp_path: Path):
    over_limit_bytes = 100 * 1024 * 1024 + 1
    fake_upload = _ConstantStreamUpload("too_big.bin", over_limit_bytes)
    created_paths = []

    def fake_open(path, mode="r", *args, **kwargs):
        p = Path(path)
        p.touch()
        created_paths.append(p)
        return _CountingNullWriter()

    with patch("builtins.open", side_effect=fake_open):
        with pytest.raises(HTTPException) as exc_info:
            await save_upload_file_chunked(
                upload_file=fake_upload,
                max_bytes=settings.max_file_size_bytes,
                upload_dir=tmp_path,
            )

    assert exc_info.value.status_code == 413
    assert "exceeds maximum allowed size of 100 MB" in exc_info.value.detail
    assert len(created_paths) == 1
    assert not created_paths[0].exists()


def test_upload_endpoint_rejects_oversized_file_and_cleans_up(monkeypatch):
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 1)
    monkeypatch.setattr(settings, "MAX_TOTAL_SHARE_SIZE_MB", 2)

    oversized = b"a" * (1024 * 1024 + 1)
    res = client.post(
        "/api/shares",
        files=[("files", ("over_limit.bin", io.BytesIO(oversized), "application/octet-stream"))],
    )
    assert res.status_code == 413
    assert "exceeds maximum allowed size of 1 MB" in res.json()["detail"]
    assert list(settings.UPLOAD_DIR.iterdir()) == []
