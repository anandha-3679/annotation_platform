"""services/storage_service.py — Persistent Supabase Storage wrapper with local cache.

Stores raw DICOMs, preview PNGs, and prediction/annotation masks in a public
Supabase Storage bucket so files survive ephemeral Render restarts/redeploys.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from core.config import settings

logger = logging.getLogger(__name__)

STORAGE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "storage"))
DEFAULT_BUCKET = os.environ.get("SUPABASE_STORAGE_BUCKET", "medora-storage")

_supabase_client = None
_bucket_ready = False


def _supabase_base_url() -> str:
    url = settings.supabase_url.rstrip("/")
    if url.endswith("/rest/v1"):
        url = url[: -len("/rest/v1")]
    return url


def _get_client():
    global _supabase_client
    if _supabase_client is None:
        from supabase import create_client

        _supabase_client = create_client(_supabase_base_url(), settings.supabase_service_key)
    return _supabase_client


def _ensure_bucket() -> str:
    global _bucket_ready
    if not _bucket_ready:
        client = _get_client()
        try:
            buckets = client.storage.list_buckets()
            names = {getattr(b, "name", None) or b.get("name") for b in buckets}
            if DEFAULT_BUCKET not in names:
                client.storage.create_bucket(DEFAULT_BUCKET, options={"public": True})
                logger.info("Created Supabase Storage bucket '%s'", DEFAULT_BUCKET)
        except Exception as exc:
            logger.warning("Bucket check/create for '%s' failed (may already exist): %s", DEFAULT_BUCKET, exc)
        _bucket_ready = True
    return DEFAULT_BUCKET


def _norm(rel_path: str) -> str:
    return rel_path.replace("\\", "/").lstrip("/")


def upload_bytes(rel_path: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Uploads bytes to Supabase Storage and caches locally. Returns normalized rel_path."""
    key = _norm(rel_path)

    # Local cache
    local_abs = os.path.join(STORAGE_DIR, key)
    os.makedirs(os.path.dirname(local_abs), exist_ok=True)
    with open(local_abs, "wb") as f:
        f.write(data)

    # Persistent Supabase Storage
    bucket = _ensure_bucket()
    client = _get_client()
    client.storage.from_(bucket).upload(
        path=key,
        file=data,
        file_options={"content-type": content_type, "upsert": "true"},
    )
    return key


def download_bytes(rel_path: str) -> Optional[bytes]:
    """Reads bytes from local cache or downloads from Supabase Storage."""
    key = _norm(rel_path)
    local_abs = os.path.join(STORAGE_DIR, key)
    if os.path.exists(local_abs):
        with open(local_abs, "rb") as f:
            return f.read()

    try:
        bucket = _ensure_bucket()
        client = _get_client()
        data = client.storage.from_(bucket).download(key)
        if data:
            os.makedirs(os.path.dirname(local_abs), exist_ok=True)
            with open(local_abs, "wb") as f:
                f.write(data)
            return data
    except Exception as exc:
        logger.warning("Supabase download failed for '%s': %s", key, exc)
    return None


def get_public_url(rel_path: str) -> str:
    """Returns the public Supabase Storage URL for a stored object."""
    key = _norm(rel_path)
    return f"{_supabase_base_url()}/storage/v1/object/public/{DEFAULT_BUCKET}/{key}"
