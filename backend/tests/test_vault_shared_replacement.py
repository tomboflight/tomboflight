"""Household Vault privacy and release metadata across physical versions."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException

from app.routes import uploads
from app.schemas.vault import VaultItemUpdate
from app.services import vault_service as vault

if __package__:
    from .test_upload_lifecycle_security import FakeDatabase, private_upload_record, workspace_context
else:
    from test_upload_lifecycle_security import FakeDatabase, private_upload_record, workspace_context


class VaultSharedReplacementTests(unittest.TestCase):
    roles = {"buyer": "billing_owner", "partner": "co_owner", "manager": "family_manager"}
    shared = "private_to_owner_and_co_owner"

    def setUp(self):
        self.db = FakeDatabase({"families": [{"_id": "family-1", "project_id": "project-1"}]})
        self.enterContext(patch.object(uploads, "get_database", return_value=self.db))
        self.enterContext(patch.object(vault, "get_database", return_value=self.db))
        self.enterContext(patch.object(uploads, "resolve_workspace_context", side_effect=self.context))
        self.enterContext(patch.object(uploads, "require_workspace_capability", side_effect=self.context))
        self.enterContext(patch.object(uploads, "write_audit_log"))
        self.enterContext(patch.object(uploads, "create_audit_log"))
        self.now = datetime(2032, 4, 5, 12, tzinfo=timezone.utc)
        self.clock = self.enterContext(patch.object(vault, "_now_dt", return_value=self.now))

    def context(self, user, **kwargs):
        context = workspace_context(role=self.roles[user["id"]], user_id="buyer")
        context["link_status"] = "accepted"
        return context

    def create(self, creator, scope, *, scheduled=False):
        self.original = private_upload_record(
            uploaded_by_user_id=creator, member_id=None, customer_visible=True,
            visibility_scope=scope, privacy_scope=scope, privacy_classification=scope,
            release_state="scheduled" if scheduled else "released",
            reveal_at=(self.now + timedelta(seconds=1)).isoformat() if scheduled else None,
        )
        self.db["uploaded_files"].insert_one(self.original)
        self.item = vault.ensure_vault_item_for_upload(
            self.original["id"], creator, authorized_project_id="project-1",
            workspace_member_role=self.roles[creator],
        )

    def replace(self, actor):
        uploads._require_upload_management_access(
            self.original["id"], self.db, {"id": actor}, action="replace",
        )
        self.current = private_upload_record(
            uploaded_by_user_id=actor, member_id=None, customer_visible=True,
            visibility_scope=self.original["privacy_scope"],
            privacy_scope=self.original["privacy_scope"],
            privacy_classification=self.original["privacy_scope"],
            release_state=self.original["release_state"], reveal_at=self.original["reveal_at"],
            vault_item_id=self.item["id"], replaces_upload_id=self.original["id"], version=2,
        )
        self.db["uploaded_files"].insert_one(self.current)
        self.item = vault.ensure_vault_item_for_upload(
            self.current["id"], actor, authorized_project_id="project-1",
            workspace_member_role=self.roles[actor],
        )

    def change(self, actor, upload, privacy="private_to_owner"):
        return uploads.update_upload_privacy(
            upload["id"], uploads.UploadPrivacyUpdatePayload(
                visibility_scope=privacy, privacy_classification=privacy,
            ), current_user={"id": actor},
        )["upload"]

    def listed(self, actor, *, project=False):
        if project:
            return uploads.list_project_vault_items(
                "project-1", member_id="", category="private_media", vault_scope="household",
                current_user={"id": actor},
            )["items"]
        return uploads.list_family_vault_items(
            "family-1", include_linked_families=False, vault_scope="household",
            visibility_scope=None, current_user={"id": actor},
        )["items"]

    def test_creator_can_make_replacement_private_and_share_again(self):
        for creator, replacer, scope in (
            ("buyer", "partner", self.shared), ("partner", "buyer", self.shared),
            ("buyer", "manager", "household_private"), ("partner", "partner", self.shared),
        ):
            with self.subTest(creator=creator, replacer=replacer):
                self.create(creator, scope)
                self.replace(replacer)
                if creator != replacer:
                    with self.assertRaises(HTTPException) as denied:
                        self.change(replacer, self.current)
                    self.assertEqual(denied.exception.status_code, 403)
                    self.assertFalse(self.listed(replacer)[-1]["permissions"]["can_change_privacy"])
                updated = self.change(creator, self.current)
                self.assertEqual(updated["privacy_scope"], "private_to_owner")
                self.assertEqual(self.current["uploaded_by_user_id"], replacer)
                self.assertNotIn("vault_owner_user_id", updated)
                self.assertTrue(updated["permissions"]["can_change_privacy"])
                for project in (False, True):
                    rows = {row["id"]: row for row in self.listed(creator, project=project)}
                    self.assertTrue(rows[self.current["id"]]["permissions"]["can_download"])
                    if creator != replacer:
                        self.assertNotIn(self.current["id"], {
                            row["id"] for row in self.listed(replacer, project=project)
                        })
                if creator != replacer:
                    with self.assertRaises(HTTPException) as denied:
                        uploads._require_upload_access(
                            self.current["id"], self.db, {"id": replacer}, detail="test",
                        )
                    self.assertEqual(denied.exception.status_code, 403)
                self.change(creator, self.current, scope)
                self.assertIn(self.current["id"], {row["id"] for row in self.listed(replacer)})

    def test_stale_card_or_closed_item_cannot_change_current_privacy(self):
        self.create("buyer", self.shared)
        self.replace("partner")
        with self.assertRaises(HTTPException):
            self.change("buyer", self.original)
        with self.assertRaises(ValueError):
            vault.update_vault_item(
                self.item["id"], VaultItemUpdate(privacy="private_owner"), "buyer",
                authorized_project_id="project-1", expected_current_upload_id=self.original["id"],
            )
        item = self.db["vault_items"].documents[0]
        self.assertEqual(item["privacy"], "owner_and_co_owner")
        item["status"] = "closed"
        self.assertEqual(self.listed("buyer"), [])
        with self.assertRaises(HTTPException):
            self.change("buyer", self.current)
        self.assertEqual(item["privacy"], "owner_and_co_owner")

    def test_item_only_correction_is_reflected_without_changing_uploader(self):
        self.create("partner", self.shared)
        self.replace("buyer")
        vault.update_vault_item(
            self.item["id"], VaultItemUpdate(privacy="private_owner"), "partner",
            authorized_project_id="project-1",
        )
        self.assertEqual(self.listed("buyer"), [])
        card, = self.listed("partner")
        for field in ("privacy_classification", "visibility_scope", "privacy_scope"):
            self.assertEqual(card[field], "private_to_owner")
        self.assertTrue(card["permissions"]["can_change_privacy"])
        self.assertEqual(self.current["uploaded_by_user_id"], "buyer")

    def test_due_date_is_inclusive_and_privacy_is_independent(self):
        self.create("buyer", self.shared, scheduled=True)
        self.assertEqual(self.listed("buyer")[0]["effective_release_state"], "scheduled")
        self.assertEqual(self.listed("partner"), [])
        self.clock.return_value = self.now + timedelta(seconds=1)
        row, = self.listed("partner")
        self.assertEqual(row["effective_release_state"], "released")
        self.assertEqual(row["release_state"], "scheduled")
        self.assertEqual(row["reveal_at"], self.original["reveal_at"])
        self.assertFalse(row["permissions"]["can_change_privacy"])
        self.replace("partner")
        self.assertEqual(self.listed("buyer")[0]["effective_release_state"], "released")
        self.change("buyer", self.current)
        self.assertEqual(self.listed("partner"), [])

    def test_unsatisfied_rule_still_blocks_a_due_file(self):
        self.create("buyer", self.shared, scheduled=True)
        self.db["vault_release_rules"].insert_one({
            "vault_item_id": self.item["id"], "status": "active",
            "trigger_type": "on_date", "release_to": "household",
            "trigger_value": (self.now + timedelta(days=1)).isoformat(),
        })
        self.clock.return_value = self.now + timedelta(seconds=2)
        self.assertEqual(self.listed("buyer")[0]["effective_release_state"], "scheduled")
        self.assertEqual(self.listed("partner"), [])

    def test_private_projection_cannot_override_canonical_ownership(self):
        self.create("partner", self.shared)
        self.replace("buyer")
        self.change("partner", self.current)
        self.current["vault_owner_user_id"] = "buyer"
        self.assertEqual(self.listed("buyer"), [])
        with self.assertRaises(HTTPException) as denied:
            self.change("buyer", self.current, self.shared)
        self.assertEqual(denied.exception.status_code, 403)
        self.assertEqual(self.db["vault_items"].documents[0]["privacy"], "private_owner")

    def test_replacement_in_progress_or_read_only_never_offers_privacy_edit(self):
        self.create("buyer", self.shared)
        self.replace("partner")
        self.current["pending_replacement_upload_id"] = "next-version"
        self.assertFalse(self.listed("buyer")[0]["permissions"]["can_change_privacy"])
        with self.assertRaises(HTTPException):
            self.change("buyer", self.current)
        del self.current["pending_replacement_upload_id"]
        read_only = self.context({"id": "buyer"})
        read_only["maintenance_access"] = {"write_allowed": False}
        with (
            patch.object(uploads, "require_workspace_capability", return_value=read_only),
            patch.object(uploads, "resolve_workspace_context", return_value=read_only),
        ):
            row, = self.listed("buyer")
            self.assertTrue(row["permissions"]["can_download"])
            self.assertFalse(row["permissions"]["can_change_privacy"])
            with self.assertRaises(HTTPException) as denied:
                self.change("buyer", self.current)
            self.assertEqual(denied.exception.status_code, 402)

    def test_rollback_preserves_stricter_item_policy_after_failed_upload_write(self):
        self.create("buyer", self.shared)
        self.replace("partner")
        vault.update_vault_item(
            self.item["id"], VaultItemUpdate(privacy="private_owner"), "buyer",
            authorized_project_id="project-1",
        )
        with patch.object(self.db["uploaded_files"], "update_one", side_effect=RuntimeError):
            with self.assertRaises(HTTPException) as failed:
                self.change("buyer", self.current, self.shared)
            self.assertEqual(failed.exception.status_code, 503)
            self.assertIn("rolled back", failed.exception.detail)
        self.assertEqual(self.db["vault_items"].documents[0]["privacy"], "private_owner")
        self.assertEqual(self.listed("partner"), [])
        self.assertEqual(self.listed("buyer")[0]["privacy_scope"], "private_to_owner")
