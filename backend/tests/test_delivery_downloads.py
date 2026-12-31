"""Exercise the delivery routes without a real workspace, wallet, or object store."""

import hashlib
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

    def configure_generated(self, style="abstract_cover", version=2):
        filename = f"{self.token}-{style.replace('_', '-')}.svg"
        url = f"{delivery.settings.poster_base_url_clean}/{filename}"
        delivery.settings.upload_max_image_bytes = 4096
        self.record.update(poster_image_uri_public=url, version_number=version)
        self.manifest.update(
            poster_image_uri_public=url, schema_version="tol-nft-1.0", version_number=version,
            payload={"image": url, "tol": {
                "schema_version": "tol-nft-1.0", "version_number": version, "poster_style": style,
            }},
        )
        return filename

    def test_generated_download_matches_published_bytes_without_storage_access(self):
        from app.services import poster_asset_service as posters

        self.s3.get_object.side_effect = OSError("read unavailable")
        expected = {
            "abstract_cover": "086f29a960a4ea0c79b07769a73dba2e849282aa83099ae237206000a20c8edc",
            "symbolic_cover": "fe9d55c5d545870b54ea1ce60ab5dd2b36b2d54df6e48558d2be6c4a2f9d759f",
        }
        for style, generate in (("abstract_cover", posters.generate_abstract_cover),
                                ("symbolic_cover", posters.generate_symbolic_cover)):
            with self.subTest(style=style):
                filename = self.configure_generated(style)
                with patch.object(posters, "upload_bytes", return_value={
                    "key": f"v1/{filename}", "storage_provider": "test",
                }) as write:
                    generate(self.project, 2, self.token)
                    published = write.call_args.kwargs["body"]
                    write.reset_mock()
                    r = self.poster()
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.content, published)
                    self.assertEqual(hashlib.sha256(r.content).hexdigest(), expected[style])
                    self.assertIn(self.token.encode(), r.content)
                    self.assertEqual(r.headers["content-type"], "image/svg+xml")
                    self.assertIn(filename, r.headers["content-disposition"])
                    self.assertIn("sandbox", r.headers["content-security-policy"])
                    self.assertIn("no-store", r.headers["cache-control"])
                    write.assert_not_called()
        self.s3.get_object.assert_not_called()

    def test_generated_cover_rejects_inconsistent_authority_and_inputs(self):
        self.configure_generated()
        payload = self.manifest["payload"]
        for target, key, value in (
            (self.manifest, "version_number", 1), (self.record, "version_number", 1),
            (self.manifest, "approval_status", "draft"), (self.status, "current_status", "failed"),
            (self.manifest, "mint_record_id", "older"), (self.manifest, "project_id", "other"),
            (payload, "image", "https://example.invalid/other.svg"), (payload, "tol", None),
            (payload["tol"], "schema_version", "future"), (payload["tol"], "version_number", 3),
            (payload["tol"], "version_number", True), (payload["tol"], "poster_style", "approved_poster"),
            (payload["tol"], "poster_style", "symbolic_cover"), (payload["tol"], "poster_style", []),
        ):
            with self.subTest(key=key, value=value), patch.dict(target, {key: value}):
                self.assertEqual(self.poster().status_code, 404)
        self.access.side_effect = HTTPException(status_code=403)
        self.assertEqual(self.poster().status_code, 403)
        self.s3.get_object.assert_not_called()

    def test_generated_cover_binds_token_version_filename_and_size(self):
        self.configure_generated()
        with patch.object(delivery.settings, "upload_max_image_bytes", 50):
            self.assertEqual(self.poster().status_code, 503)
        for suffix in ("V01", "V002", "V02/extra", 'V02"'):
            token = self.token[:-3] + suffix
            url = delivery.settings.poster_base_url_clean + "/" + token + "-abstract-cover.svg"
            for obj in (self.record, self.manifest):
                obj.update(public_token_id=token, poster_image_uri_public=url)
            self.manifest["payload"]["image"] = url
            self.assertEqual(self.poster().status_code, 404)
        self.s3.get_object.assert_not_called()

    def test_approved_photo_cannot_be_replaced_by_generated_art(self):
        self.configure_generated()
        url = delivery.settings.poster_base_url_clean + "/" + self.token + "-approved-poster.png"
        self.record["poster_image_uri_public"] = self.manifest["poster_image_uri_public"] = url
        self.manifest["payload"]["image"] = url
        self.manifest["payload"]["tol"]["poster_style"] = "approved_poster"
        self.s3.get_object.side_effect = OSError("private provider detail")
        response = self.poster()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private provider detail", response.text)
        self.s3.get_object.assert_called_once()
