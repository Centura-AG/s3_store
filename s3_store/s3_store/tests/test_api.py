from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from s3_store.s3_store import api


class TestServe(FrappeTestCase):
    def test_missing_key_raises_permission_error(self):
        with self.assertRaises(frappe.PermissionError):
            api.serve("")

    def test_unknown_key_raises_does_not_exist(self):
        with (
            patch.object(frappe.db, "get_value", return_value=None),
            self.assertRaises(frappe.DoesNotExistError),
        ):
            api.serve("nokey")

    def test_valid_public_key_proxies_content(self):
        fake_doc = MagicMock()
        fake_doc.is_private = 0
        fake_doc.file_name = "x.png"

        body = MagicMock()
        body.read.return_value = b"filebytes"

        with (
            patch.object(frappe.db, "get_value", return_value="FILE-1"),
            patch.object(frappe, "get_doc", return_value=fake_doc),
            patch.object(frappe, "get_cached_doc") as gcd,
            patch(
                "s3_store.s3_store.s3_client.get_object",
                return_value={"Body": body, "ContentType": "image/png"},
            ),
        ):
            gcd.return_value = MagicMock(enabled=1)
            frappe.local.response = {}
            api.serve("somekey")
            self.assertEqual(frappe.local.response["type"], "download")
            self.assertEqual(frappe.local.response["filecontent"], b"filebytes")
            self.assertEqual(frappe.local.response["content_type"], "image/png")
            self.assertEqual(frappe.local.response["filename"], "x.png")
        body.close.assert_called_once()

    def test_lookup_uses_exact_match_with_encoded_key(self):
        # Exact match on the full encoded URL, not a LIKE '%key=KEY%' scan.
        fake_doc = MagicMock(is_private=0, file_name="x.png")
        body = MagicMock()
        body.read.return_value = b""
        with (
            patch.object(frappe.db, "get_value", return_value="FILE-1") as gv,
            patch.object(frappe, "get_doc", return_value=fake_doc),
            patch.object(frappe, "get_cached_doc") as gcd,
            patch(
                "s3_store.s3_store.s3_client.get_object",
                return_value={"Body": body, "ContentType": "text/plain"},
            ),
        ):
            gcd.return_value = MagicMock(enabled=1)
            frappe.local.response = {}
            api.serve("p/2026/k.txt")
        filt = gv.call_args.args[1]
        self.assertEqual(
            filt,
            {
                "file_url": "/api/method/s3_store.s3_store.api.serve?key=p%2F2026%2Fk.txt"
            },
        )

    def test_wildcard_key_uses_exact_match_and_raises_not_found(self):
        with (
            patch.object(frappe.db, "get_value", return_value=None) as gv,
            self.assertRaises(frappe.DoesNotExistError),
        ):
            api.serve("%")
        filt = gv.call_args.args[1]
        self.assertEqual(
            filt,
            {"file_url": "/api/method/s3_store.s3_store.api.serve?key=%25"},
        )

    def test_public_file_always_checks_permission(self):
        fake_doc = MagicMock()
        fake_doc.is_private = 0
        fake_doc.check_permission.side_effect = frappe.PermissionError("no access")

        with (
            patch.object(frappe.db, "get_value", return_value="FILE-1"),
            patch.object(frappe, "get_doc", return_value=fake_doc),
            self.assertRaises(frappe.PermissionError),
        ):
            api.serve("somekey")

        fake_doc.check_permission.assert_called_once_with("read")

    def test_active_content_is_downloaded_instead_of_opened(self):
        for file_name, content_type, disposition in (
            ("a.svg", "image/svg+xml", "attachment"),
            ("a.HTML", "application/octet-stream", "attachment"),
            ("a.txt", "text/html", "attachment"),
            ("a.png", "image/png", "inline"),
        ):
            with (
                self.subTest(file_name=file_name),
                patch.object(frappe.db, "get_value", return_value="FILE-1"),
                patch.object(
                    frappe, "get_doc", return_value=MagicMock(file_name=file_name)
                ),
                patch.object(
                    frappe, "get_cached_doc", return_value=MagicMock(enabled=1)
                ),
                patch(
                    "s3_store.s3_store.s3_client.get_object",
                    return_value={"Body": MagicMock(), "ContentType": content_type},
                ),
            ):
                frappe.local.response = {}
                api.serve("somekey")
                self.assertEqual(
                    frappe.local.response["display_content_as"], disposition
                )


class TestStartMigration(FrappeTestCase):
    def test_calls_only_for_with_admin_roles(self):
        # frappe.only_for is a no-op in tests, so check the guard's roles instead.
        with (
            patch.object(frappe, "only_for") as only_for,
            patch.object(frappe, "enqueue"),
        ):
            api.start_migration()
        only_for.assert_called_once_with(["System Manager", "Administrator"])

    def test_creates_log_and_enqueues(self):
        with patch.object(frappe, "enqueue") as eq:
            result = api.start_migration()
        self.assertTrue(result["log"])
        eq.assert_called_once()
        log = frappe.get_doc("S3 Migration Log", result["log"])
        self.assertEqual(log.status, "Queued")


class TestServeKeyValidation(FrappeTestCase):
    def test_traversal_key_is_rejected(self):
        with self.assertRaises(frappe.PermissionError):
            api.serve("p/../../site_config.json")

    def test_absolute_key_is_rejected(self):
        with self.assertRaises(frappe.PermissionError):
            api.serve("/etc/passwd")

    def test_encoded_traversal_key_is_rejected(self):
        with self.assertRaises(frappe.PermissionError):
            api.serve("p%2F..%2Fsite_config.json")

    def test_disabled_store_does_not_serve(self):
        fake_doc = MagicMock(is_private=0, file_name="x.png")
        with (
            patch.object(frappe.db, "get_value", return_value="FILE-1"),
            patch.object(frappe, "get_doc", return_value=fake_doc),
            patch.object(frappe, "get_cached_doc", return_value=MagicMock(enabled=0)),
            patch("s3_store.s3_store.s3_client.get_object") as get_object,
            self.assertRaises(frappe.ValidationError),
        ):
            api.serve("somekey")
        get_object.assert_not_called()
