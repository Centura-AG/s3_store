from __future__ import annotations

import os

import frappe
from frappe import _

from . import s3_client

# Same list as Frappe: opened inline, these could run scripts on the site's origin.
FORCE_DOWNLOAD_EXTENSIONS = (".svg", ".html", ".htm", ".xml", ".xhtml")


@frappe.whitelist(allow_guest=True)  # nosemgrep: guest-whitelisted-method
def serve(key: str):
    if not key:
        frappe.throw(_("Missing file key"), frappe.PermissionError)

    # Exact-match lookup against the URL we wrote in `write_file`. This avoids
    # LIKE wildcard injection and lets MySQL use an index on file_url.
    from urllib.parse import unquote

    from .file_handler import get_serve_url

    raw_key = unquote(key)
    if ".." in raw_key or raw_key.startswith("/"):
        frappe.throw(_("Invalid file key"), frappe.PermissionError)
    expected_url = get_serve_url(raw_key)
    file_name = frappe.db.get_value("File", {"file_url": expected_url}, "name")

    if not file_name:
        frappe.throw(_("File not found"), frappe.DoesNotExistError)

    file_doc = frappe.get_doc("File", file_name)
    file_doc.check_permission("read")

    settings = frappe.get_cached_doc("S3 Store Settings", "S3 Store Settings")
    if not settings.enabled:
        frappe.throw(_("S3 Store is not enabled"))

    obj = s3_client.get_object(raw_key, settings)
    body = obj["Body"]
    try:
        filecontent = body.read()
    finally:
        body.close()
    filename = os.path.basename(file_doc.file_name or raw_key)
    content_type = obj.get("ContentType", "application/octet-stream")
    is_active_content = filename.lower().endswith(FORCE_DOWNLOAD_EXTENSIONS) or any(
        kind in content_type.lower() for kind in ("html", "xml")
    )
    frappe.local.response.update(
        {
            "type": "download",
            "filename": filename,
            "filecontent": filecontent,
            "content_type": content_type,
            "display_content_as": "attachment" if is_active_content else "inline",
        }
    )


@frappe.whitelist()
def start_migration():
    frappe.only_for(["System Manager", "Administrator"])
    log = frappe.get_doc({"doctype": "S3 Migration Log", "status": "Queued"})
    log.insert(ignore_permissions=True)
    frappe.db.commit()  # Commit before enqueue so the worker can load the log row  # nosemgrep: frappe-manual-commit

    frappe.enqueue(
        "s3_store.s3_store.migration.run",
        log_name=log.name,
        queue="default",
        timeout=3600,
    )
    return {"log": log.name}
