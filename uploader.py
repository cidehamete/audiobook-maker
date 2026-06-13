"""Cloudflare R2 uploader using boto3 S3-compatible API."""

import logging
import mimetypes
import os
import queue
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Content-type mapping
# ---------------------------------------------------------------------------

CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".json": "application/json; charset=utf-8",
    ".wav": "audio/wav",
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
}

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
MANIFEST_CACHE_CONTROL = "public, max-age=300"


def _get_content_type(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return CONTENT_TYPES.get(suffix, "application/octet-stream")


def _get_cache_control(path: str) -> str:
    path_obj = Path(path)
    if path_obj.name == "manifest.json":
        return MANIFEST_CACHE_CONTROL
    if path_obj.suffix.lower() in {".mp3", ".json", ".wav", ".html", ".css", ".js"}:
        return IMMUTABLE_CACHE_CONTROL
    return "public, max-age=3600"


def _require_env(name: str) -> str:
    value = os.environ.get(name, "")
    value = value.strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


# ---------------------------------------------------------------------------
# R2 client factory
# ---------------------------------------------------------------------------

def _make_r2_client():
    account_id = _require_env("R2_ACCOUNT_ID")
    access_key = _require_env("R2_ACCESS_KEY_ID")
    secret_key = _require_env("R2_SECRET_ACCESS_KEY")

    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------

def get_r2_public_url() -> str:
    """Return the R2_PUBLIC_URL from environment."""
    url = os.environ.get("R2_PUBLIC_URL", "").strip()
    return url.rstrip("/")


# ---------------------------------------------------------------------------
# Main upload function
# ---------------------------------------------------------------------------

def upload_audiobook(
    local_dir: str,
    slug: str,
    log_queue: queue.Queue,
    cloudflare_pages_domain: str,
) -> str:
    """Upload all files under local_dir to R2, preserving folder structure.

    Files are uploaded under the prefix ``slug/`` in the R2 bucket.

    Returns the player URL.
    """

    def log(msg: str) -> None:
        logger.info(msg)
        try:
            log_queue.put_nowait(msg)
        except Exception:
            pass

    bucket_name = _require_env("R2_BUCKET_NAME")
    r2_public_url = get_r2_public_url()
    client = _make_r2_client()

    local_path = Path(local_dir)
    all_files = list(local_path.rglob("*"))
    files_to_upload = [f for f in all_files if f.is_file()]

    log(f"Uploading {len(files_to_upload)} files to R2 bucket '{bucket_name}'...")

    for i, file_path in enumerate(files_to_upload, start=1):
        # Build the R2 key: slug/relative/path/to/file
        relative = file_path.relative_to(local_path)
        r2_key = f"{slug}/{relative}".replace("\\", "/")

        content_type = _get_content_type(str(file_path))
        cache_control = _get_cache_control(str(relative))
        file_size = file_path.stat().st_size

        log(f"  [{i}/{len(files_to_upload)}] Uploading {r2_key} ({file_size:,} bytes)")

        try:
            with open(file_path, "rb") as f:
                client.put_object(
                    Bucket=bucket_name,
                    Key=r2_key,
                    Body=f,
                    ContentType=content_type,
                    CacheControl=cache_control,
                )
        except ClientError as e:
            log(f"  ERROR uploading {r2_key}: {e}")
            raise

    log("Upload complete.")

    manifest_url = f"{r2_public_url}/{slug}/manifest.json"
    pages_domain = cloudflare_pages_domain.rstrip("/")
    if not pages_domain.startswith("http"):
        pages_domain = f"https://{pages_domain}"

    player_url = f"{pages_domain}/?manifest={manifest_url}"
    log(f"Player URL: {player_url}")
    return player_url
