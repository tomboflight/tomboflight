"""Exercise the delivery routes without a real workspace, wallet, or object store."""

import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.routes import asset_delivery as delivery
from app.services import r2_storage_service as storage


class DeliveryDownloadTests(unittest.TestCase):
    def setUp(self):
        self.project = "000000000000000000000101"
        self.base = f"/projects/{self.project}/delivery/"
        self.token = "TOL-2026-000101-V02"
        self.filename = f"{self.token}-abstract-cover.svg"
        settings = SimpleNamespace(
            poster_base_url_clean="https://posters.example.invalid/v1",
            r2_poster_bucket="posters", r2_private_bucket="private", upload_max_image_bytes=512,
        )
        self.record = {
            "id": "record", "project_id": self.project, "public_token_id": self.token,
            "poster_image_uri_public": f"{settings.poster_base_url_clean}/{self.filename}",
            "metadata_uri": f"https://metadata.example.invalid/v1/tokens/{self.token}.json",
        }
        self.status = {"current_status": "minted", "latest": self.record}
        self.manifest = {**self.record, "mint_record_id": "record", "approval_status": "approved"}
        self.enterContext(patch.object(delivery, "settings", settings))
        self.enterContext(patch.object(storage, "settings", settings))
        self.access = self.enterContext(patch.object(
            delivery, "resolve_workspace_context", return_value={"project": {"_id": self.project}},
        ))
        self.enterContext(patch.object(delivery, "build_mint_status", return_value=self.status))
        self.enterContext(patch.object(
            delivery, "get_public_manifest_for_mint_record", return_value=self.manifest,
        ))
        self.s3 = self.enterContext(patch.object(storage, "_lazy_s3_client")).return_value
        self.app = FastAPI()
        self.app.include_router(delivery.router)
        self.app.dependency_overrides[delivery.get_current_user] = lambda: {"id": "customer"}
        self.client = self.enterContext(TestClient(self.app, follow_redirects=False))

    def poster(self):
        return self.client.get(self.base + "poster?attachment=true")

    def test_existing_redirect_and_metadata_attachment(self):
        preview = self.client.get(self.base + "poster")
        self.assertEqual(preview.status_code, 302)
        self.assertEqual(preview.headers["location"], self.record["poster_image_uri_public"])
        metadata = self.client.get(self.base + "metadata")
        self.assertIn("attachment;", metadata.headers["content-disposition"])
        self.assertEqual(metadata.json(), {
            key: self.record[key] for key in ("project_id", "public_token_id", "metadata_uri")
        })
        self.s3.get_object.assert_not_called()

    def test_attachment_preserves_bytes_and_never_redirects(self):
        for filename, mime, data in (
            (self.filename, "image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
            (f"{self.token}-approved-poster.png", "image/png", b"\x89PNG\r\n\x1a\n\x00\xff"),
        ):
            with self.subTest(mime=mime):
                url = f"{delivery.settings.poster_base_url_clean}/{filename}"
                self.record["poster_image_uri_public"] = self.manifest["poster_image_uri_public"] = url
                stream = BytesIO(data)
                self.s3.get_object.return_value = {"ContentType": mime, "Body": stream}
                response = self.poster()
                self.s3.get_object.assert_called_with(Bucket="posters", Key=f"v1/{filename}")
                self.assertTrue(stream.closed)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, data)
                self.assertEqual(response.headers["content-type"], mime)
                self.assertEqual(response.headers["content-disposition"], f'attachment; filename="{filename}"')
                self.assertIn("sandbox", response.headers["content-security-policy"])
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertIn("no-store", response.headers["cache-control"])

    def test_login_and_workspace_access_are_required_for_both_files(self):
        def deny():
            raise HTTPException(status_code=401)

        for path in ("poster?attachment=true", "metadata"):
            self.access.side_effect = HTTPException(status_code=403)
            self.assertEqual(self.client.get(self.base + path).status_code, 403)
            with patch.dict(self.app.dependency_overrides, {delivery.get_current_user: deny}):
                self.assertEqual(self.client.get(self.base + path).status_code, 401)
        self.s3.get_object.assert_not_called()

    def test_only_the_current_approved_project_manifest_can_be_served(self):
        with patch.dict(self.status, current_status="processing"):
            self.assertEqual(self.poster().status_code, 404)
        for key in ("project_id", "mint_record_id", "public_token_id", "poster_image_uri_public", "approval_status"):
            with self.subTest(key=key), patch.dict(self.manifest, {key: "mismatch"}):
                self.assertEqual(self.poster().status_code, 404)
        self.s3.get_object.assert_not_called()

    def test_rejects_other_filenames_and_never_falls_back_to_private_storage(self):
        for suffix in ("other.svg", "../other.svg", self.filename + "?redirect=1"):
            url = f"{delivery.settings.poster_base_url_clean}/{suffix}"
            with patch.dict(self.record, poster_image_uri_public=url), patch.dict(self.manifest, poster_image_uri_public=url):
                self.assertIn(self.poster().status_code, (404, 503))
        for bucket in ("", "private"):
            with patch.object(storage.settings, "r2_poster_bucket", bucket):
                self.assertEqual(self.poster().status_code, 503)
        self.s3.get_object.assert_not_called()

    def test_corrupt_or_oversize_storage_responses_fail_closed(self):
        for mime, data in (("text/html", b"error"), ("image/svg+xml", b""), ("image/svg+xml", b"x" * 513)):
            stream = BytesIO(data)
            self.s3.get_object.return_value = {"ContentType": mime, "Body": stream}
            self.assertEqual(self.poster().status_code, 503)
            self.assertTrue(stream.closed)
