"""write_file hook, called by File.save_file; returns the dict shape of save_file_on_filesystem."""

from __future__ import annotations

import mimetypes
from io import BytesIO
from urllib.parse import quote, urlparse, parse_qs

import frappe
from frappe import _

from . import s3_client
from .doctype.s3_store_settings.s3_store_settings import S3StoreSettings


SERVE_PATH = "/api/method/s3_store.s3_store.api.serve"


def get_serve_url(key: str) -> str:
    return f"{SERVE_PATH}?key={quote(key, safe='')}"


def _safe_content_type(ct: str | None) -> str:
    return ct or "application/octet-stream"


def _get_settings() -> S3StoreSettings | None:
    try:
        settings = frappe.get_cached_doc("S3 Store Settings", "S3 Store Settings")
    except frappe.DoesNotExistError:
        return None
    return settings if settings.enabled else None


def _should_ignore(doc, settings: S3StoreSettings) -> bool:
    ignored = settings.get_ignored_doctypes()
    return bool(doc.attached_to_doctype and doc.attached_to_doctype in ignored)


def write_file(doc):
    settings = _get_settings()
    if not settings or _should_ignore(doc, settings):
        return doc.save_file_on_filesystem()

    if isinstance(doc._content, str):
        doc._content = doc._content.encode()

    content_type = _safe_content_type(
        doc.content_type or (doc.file_name and mimetypes.guess_type(doc.file_name)[0])
    )
    key = s3_client.make_key(
        settings.key_prefix, doc.attached_to_doctype or "Misc", doc.file_name
    )
    is_private = bool(doc.is_private)

    try:
        s3_client.upload(key, BytesIO(doc._content), content_type, is_private, settings)
    except Exception:
        frappe.log_error(frappe.get_traceback(), f"S3 Store upload {key}")
        raise

    doc.file_url = get_serve_url(key)
    doc.flags.s3_store_key = key

    return {"file_name": doc.file_name, "file_url": doc.file_url}


def delete_file_data_content(doc, only_thumbnail: bool = False):
    settings = _get_settings()
    if not settings or not settings.delete_from_s3:
        return

    key = extract_key_from_url(doc.file_url)
    if not key or _get_files_with_key(key, settings, exclude=doc.name):
        return

    try:
        s3_client.delete(key, settings)
    except Exception:
        frappe.log_error(frappe.get_traceback(), f"S3 Store delete {key}")


def _get_files_with_key(key: str, settings, exclude: str | None = None) -> list[str]:
    # Frappe unquotes the URL of copied files.
    urls = [
        get_serve_url(key),
        f"{SERVE_PATH}?key={key}",
        s3_client.public_url(key, settings),
    ]
    return frappe.get_all(
        "File",
        filters={"file_url": ("in", urls), "name": ("!=", exclude or "")},
        pluck="name",
    )


def validate_file_url(doc, method=None):
    """A File pointing at an S3 object grants access to it, so the user must already have that access."""
    key = extract_key_from_url(doc.file_url)
    if key and doc.file_url.startswith(SERVE_PATH):
        doc.file_url = get_serve_url(key)
    if (
        not key
        or doc.flags.s3_store_key == key
        or frappe.session.user == "Administrator"
        or not (doc.is_new() or doc.has_value_changed("file_url"))
    ):
        return

    settings = _get_settings()
    files = _get_files_with_key(key, settings, exclude=doc.name) if settings else []
    if not any(frappe.has_permission("File", "read", doc=name) for name in files):
        frappe.throw(
            _("You do not have access to the file at this URL."), frappe.PermissionError
        )


def extract_key_from_url(file_url: str | None) -> str | None:
    """Only URLs we could have written; foreign HTTPS URLs (e.g. Google Drive thumbnails) return None."""
    if not file_url:
        return None

    parsed = urlparse(file_url)

    if SERVE_PATH in parsed.path:
        qs = parse_qs(parsed.query)
        keys = qs.get("key", [])
        return keys[0] if keys else None

    if parsed.scheme not in ("http", "https"):
        return None

    settings = _get_settings()
    if not settings or not settings.bucket:
        return None

    bucket = settings.bucket

    if settings.endpoint_url:
        # Path-style: {endpoint_url}/{bucket}/{key}
        endpoint = urlparse(settings.endpoint_url)
        if parsed.hostname != endpoint.hostname:
            return None
        path = parsed.path.lstrip("/")
        prefix = f"{bucket}/"
        if not path.startswith(prefix):
            return None
        return path[len(prefix) :] or None

    # Virtual-host AWS: https://{bucket}.s3[.region].amazonaws.com/{key}
    if (
        parsed.hostname
        and parsed.hostname.startswith(f"{bucket}.s3")
        and parsed.hostname.endswith(".amazonaws.com")
    ):
        return parsed.path.lstrip("/") or None

    return None
