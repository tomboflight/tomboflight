import importlib
import json
import tempfile
from contextlib import redirect_stdout
from io import StringIO
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from bson import ObjectId

from scripts import complete_internal_validation_accounts as script


def _synthetic_inputs():
    def identity(index):
        return {
            "full_name": f"Fixture Person {index}",
            "email": f"person{index}@example.test",
            "user_id": f"{index * 10 + 1:024x}",
            "project_id": f"{index * 10 + 2:024x}",
            "family_id": f"{index * 10 + 3:024x}",
            "household_id": f"{index * 10 + 4:024x}",
            "intake_submission_id": f"{index * 10 + 5:024x}",
            "expected_project_name": f"Fixture Workspace {index}",
            "required_payment_link_id": "plink_" + f"fixture{index}",
        }
    return {
        "environment": "development",
        "database_name": "validation_fixture",
        "portrait_owner": identity(1),
        "upgraded_household": identity(2),
        "legacy_owner": identity(3),
        "prototype": {"project_id": f"{41:024x}", "owner_email": "prototype@example.test"},
        "canonical_mint": {
            "token_id": "7",
            "chain": "fixture-chain",
            "contract_address": "0x" + "1" * 40,
            "tx_hash": "0x" + "2" * 64,
            "wallet_address": "0x" + "3" * 40,
            "mint_record_id": f"{42:024x}",
            "version_number": 3,
        },
        "upgrade_authorization": {
            "source": "CEO operator confirmation",
            "authorized_by": "Fixture Operator",
            "authorization_date": "2020-01-01",
            "upgrade_reason": "Synthetic authorization for a test fixture",
        },
    }


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *_args, **_kwargs):
        return self

    def limit(self, n):
        return _FakeCursor(self._docs[:n])

    def __iter__(self):
        return iter(self._docs)


class _FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.writes = []

    def _matches(self, doc, query):
        if not query:
            return True
        if "$or" in query and not any(self._matches(doc, item) for item in query["$or"]):
            return False
        for key, expected in query.items():
            if key == "$or":
                continue
            value = doc.get(key)
            if isinstance(expected, dict) and "$in" in expected:
                if value not in expected["$in"]:
                    return False
            else:
                if value != expected:
                    return False
        return True

    def find_one(self, query=None, sort=None):
        del sort
        query = query or {}
        for doc in self.docs:
            if self._matches(doc, query):
                return dict(doc)
        return None

    def find(self, query=None, *_args, **_kwargs):
        query = query or {}
        filtered = [dict(doc) for doc in self.docs if self._matches(doc, query)]
        return _FakeCursor(filtered)

    def count_documents(self, query):
        return len([doc for doc in self.docs if self._matches(doc, query)])

    def _write(self, name):
        self.writes.append(name)
        raise AssertionError(f"Write attempted in audit mode via {name}")

    def insert_one(self, *_args, **_kwargs):
        self._write("insert_one")

    def insert_many(self, *_args, **_kwargs):
        self._write("insert_many")

    def update_one(self, *_args, **_kwargs):
        self._write("update_one")

    def update_many(self, *_args, **_kwargs):
        self._write("update_many")

    def replace_one(self, *_args, **_kwargs):
        self._write("replace_one")

    def delete_one(self, *_args, **_kwargs):
        self._write("delete_one")

    def delete_many(self, *_args, **_kwargs):
        self._write("delete_many")

    def find_one_and_update(self, *_args, **_kwargs):
        self._write("find_one_and_update")

    def bulk_write(self, *_args, **_kwargs):
        self._write("bulk_write")


class _FakeDB(dict):
    def __init__(self, config, *, mint_wallet_only: bool = False):
        self.name = config.database_name
        mint = config.canonical_mint.model_dump()
        specs = script.account_specs(config)
        users = []
        projects = []
        entitlements = []
        intakes = []
        orders = []
        families = []
        households = []
        project_members = []
        maintenance_sponsorships = []
        for spec in specs.values():
            users.append(
                {
                    "_id": ObjectId(spec.user_id),
                    "email": spec.email,
                    "full_name": spec.full_name,
                }
            )
            projects.append(
                {
                    "_id": ObjectId(spec.project_id),
                    "owner_user_id": spec.user_id,
                    "owner_email": spec.email,
                    "project_name": spec.expected_project_name,
                    "package_code": spec.expected_package_code,
                    "project_lane": spec.expected_lane,
                    "family_id": spec.family_id,
                    "household_id": spec.household_id,
                    "mint_wallet": (
                        mint["wallet_address"]
                        if spec.key == "legacy_owner"
                        else None
                    ),
                }
            )
            entitlements.append(
                {
                    "_id": ObjectId(),
                    "project_id": ObjectId(spec.project_id),
                    "user_id": ObjectId(spec.user_id),
                    "package_code": spec.expected_package_code,
                    "package_lane": spec.expected_lane,
                    "maintenance_plan": "none",
                    "maintenance_status": "not_started",
                }
            )
            intakes.append({"_id": ObjectId(spec.intake_submission_id), "project_id": ObjectId(spec.project_id), "email": spec.email})
            families.append({"_id": ObjectId(spec.family_id)})
            households.append({"_id": ObjectId(spec.household_id)})
            project_members.append(
                {
                    "_id": ObjectId(),
                    "project_id": ObjectId(spec.project_id),
                    "user_id": spec.user_id,
                    "email": spec.email,
                    "member_role": "billing_owner",
                    "status": "active",
                }
            )
            orders.append(
                {
                    "_id": ObjectId(),
                    "email": spec.email,
                    "project_id": ObjectId(spec.project_id),
                    "status": "paid",
                    "stripe_payment_link_id": spec.required_payment_link_id,
                    "promotion_code": "promo",
                    "package_code": spec.expected_package_code,
                }
            )
        finance_events = [
            {
                "_id": ObjectId(),
                "event_type": "package_upgrade",
                "project_id": ObjectId(specs["upgraded_household"].project_id),
                "customer_email": specs["upgraded_household"].email,
                "details": {"authorization_source": "stored_record"},
            }
        ]
        mint_records = [
            {
                "_id": ObjectId(mint["mint_record_id"]),
                "project_id": ObjectId(specs["legacy_owner"].project_id),
                "canonical": True,
                "token_id": mint["token_id"],
                "chain": mint["chain"],
                "contract_address": mint["contract_address"],
                "tx_hash": mint["tx_hash"],
                "wallet_address": "" if mint_wallet_only else mint["wallet_address"],
                "mint_wallet": mint["wallet_address"],
                "version_number": mint["version_number"],
            }
        ]

        super().__init__(
            {
                "users": _FakeCollection(users),
                "projects": _FakeCollection(projects),
                "project_entitlements": _FakeCollection(entitlements),
                "intake_submissions": _FakeCollection(intakes),
                "orders": _FakeCollection(orders),
                "finance_events": _FakeCollection(finance_events),
                "maintenance_sponsorships": _FakeCollection(maintenance_sponsorships),
                "mint_records": _FakeCollection(mint_records),
                "families": _FakeCollection(families),
                "households": _FakeCollection(households),
                "project_members": _FakeCollection(project_members),
                "uploaded_files": _FakeCollection([]),
                "vault_files": _FakeCollection([]),
                "issued_certificates": _FakeCollection([]),
            }
        )

    def __getitem__(self, item):
        return super().__getitem__(item)


class InternalValidationAccountCompletionScriptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_path = Path(directory.name) / "private.json"
        self.report_path = Path(directory.name) / "report.json"
        self.raw = _synthetic_inputs()
        self.config = script.ValidationInputs.model_validate(self.raw)
        self.specs = script.account_specs(self.config)
        self.mint = self.config.canonical_mint.model_dump()
        self.authorization = self.config.upgrade_authorization.model_dump(exclude={"upgrade_reason"})
        self._write_input(self.raw)

    def _write_input(self, data):
        self.config_path.write_text(json.dumps(data), encoding="utf-8")
        self.config_path.chmod(0o600)

    def _run(self, *flags, db=None):
        # None by default ensures a missing precondition cannot reach a real client.
        output = StringIO()
        with (
            patch.object(sys, "argv", ["validation", *map(str, flags)]),
            patch.object(script, "connect_to_mongo", return_value=db) as connect,
            patch.object(script, "close_mongo_connection"),
            redirect_stdout(output),
        ):
            code = script.main()
        return code, connect, output.getvalue()

    def _apply_flags(self):
        return [
            "--apply", "--confirm-apply", script.required_confirmation_phrase(),
            "--environment", "development", "--database-name", "validation_fixture",
            "--report-path", self.report_path,
        ]

    def test_apply_mode_requires_confirmation_phrase(self):
        flags = self._apply_flags()
        flags[2] = "WRONG"
        result, connect, _ = self._run("--private-config", self.config_path, *flags)
        self.assertEqual(result, script.EXIT_VALIDATION_ERROR)
        connect.assert_not_called()

    def test_no_implicit_targets_in_audit_or_apply(self):
        for flags in ([], self._apply_flags()):
            with self.subTest(apply=bool(flags)):
                result, connect, _ = self._run(*flags)
                self.assertEqual(result, script.EXIT_VALIDATION_ERROR)
                connect.assert_not_called()
                self.assertFalse(self.report_path.exists())

    def test_invalid_private_configuration_is_rejected_before_connecting(self):
        for damage in (
            lambda obj: obj.pop("legacy_owner"),
            lambda obj: obj["upgraded_household"].update(user_id="bad-id"),
            lambda obj: obj["portrait_owner"].update(required_payment_link_id=""),
            lambda obj: obj["portrait_owner"].update(email="invalid"),
            lambda obj: obj["portrait_owner"].update(expected_package_code="legacy_plus"),
            lambda obj: obj.update(extra_target=obj["legacy_owner"]),
            lambda obj: obj["prototype"].update(owner_email=obj["legacy_owner"]["email"]),
            lambda obj: obj["canonical_mint"].update(version_number=True),
            lambda obj: obj["canonical_mint"].update(tx_hash="invalid"),
            lambda obj: obj["upgrade_authorization"].update(authorization_date="2025-02-31"),
            lambda obj: obj["upgraded_household"].update(project_id=obj["legacy_owner"]["project_id"]),
        ):
            raw = _synthetic_inputs()
            damage(raw)
            self._write_input(raw)
            code, connect, output = self._run("--private-config", self.config_path)
            self.assertEqual(code, script.EXIT_VALIDATION_ERROR)
            self.assertNotIn("@example.test", output)
            self.assertNotIn(str(self.config_path), output)
            connect.assert_not_called()
        for malformed in ("{", '{"a": 1, "a": 2}'):
            self.config_path.write_text(malformed, encoding="utf-8")
            code, connect, _ = self._run("--private-config", self.config_path)
            self.assertEqual(code, script.EXIT_VALIDATION_ERROR)
            connect.assert_not_called()

    def test_unsafe_files_and_context_mismatches_are_rejected(self):
        alias = self.config_path.parent / "alias"
        alias.symlink_to(self.config_path)
        for path, args in (
            (alias, []),
            (self.config_path, ["--report-path", self.config_path]),
            (self.config_path, ["--report-path", f"{self.config_path} "]),
            (self.config_path, ["--report-path", self.config_path.parent]),
            (self.config_path, ["--environment", "production"]),
            (self.config_path, ["--database-name", "other"]),
            (self.config_path, ["--operator-authorized-by", "different operator"]),
        ):
            result, connect, _ = self._run("--private-config", path, *args)
            self.assertEqual(result, script.EXIT_VALIDATION_ERROR)
            connect.assert_not_called()
        self.config_path.chmod(0o644)
        result, connect, _ = self._run("--private-config", self.config_path)
        self.assertEqual(result, script.EXIT_VALIDATION_ERROR)
        connect.assert_not_called()

    def test_apply_without_private_authorization_rejected_even_with_cli_flags(self):
        self.raw.pop("upgrade_authorization")
        self._write_input(self.raw)
        for flags in ([], [
            "--operator-authorization-source", "CEO operator confirmation",
            "--operator-authorized-by", "Fixture Operator", "--operator-authorization-date", "2020-01-01",
        ]):
            result, connect, _ = self._run("--private-config", self.config_path, *self._apply_flags(), *flags)
            self.assertEqual(result, script.EXIT_VALIDATION_ERROR)
            connect.assert_not_called()

    def test_account_specs_use_configured_targets_and_fixed_package_lanes(self):
        expected = {
            "portrait_owner": ("digital_legacy_portrait", "portrait"),
            "upgraded_household": ("household_foundation", "household"),
            "legacy_owner": ("legacy_plus", "household"),
        }
        self.assertEqual(set(self.specs), set(expected))
        for role, (package, lane) in expected.items():
            spec = self.specs[role]
            for key, value in self.raw[role].items():
                self.assertEqual(getattr(spec, key), value)
            self.assertEqual(spec.expected_package_code, package)
            self.assertEqual(spec.expected_lane, lane)
            self.assertEqual(spec.requires_upgrade_evidence, role == "upgraded_household")
        self.assertEqual(self.specs["upgraded_household"].original_package_code, "digital_legacy_portrait")

    def test_audit_mode_main_performs_no_writes(self):
        fake_db = _FakeDB(self.config)
        code, connect, output = self._run("--private-config", self.config_path, "--report-path", self.report_path, db=fake_db)
        self.assertIn(code, {script.EXIT_OK, script.EXIT_CONTENT_ONLY_GAPS})
        connect.assert_called_once_with()
        self.assertNotIn("@example.test", output)
        self.assertNotIn("Fixture Operator", output)
        self.assertNotIn(self.mint["wallet_address"], output)
        self.assertEqual(self.report_path.stat().st_mode & 0o777, 0o600)
        report = json.loads(self.report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["write_log_count"], 0)
        self.assertEqual(report["operator_authorization"], self.authorization)
        self.assertEqual(len(report["accounts_current_state"]), 3)
        for collection in fake_db.values():
            self.assertEqual(collection.writes, [])

    def test_unauthorized_audit_preserves_business_decision(self):
        self.raw.pop("upgrade_authorization")
        self._write_input(self.raw)
        fake_db = _FakeDB(self.config)
        fake_db["finance_events"].docs.clear()
        code, _, output = self._run("--private-config", self.config_path, db=fake_db)
        self.assertIn(code, {script.EXIT_OK, script.EXIT_CONTENT_ONLY_GAPS})
        self.assertEqual(json.loads(output)["final_verdict"], script.AUDIT_VERDICT_AUTH_REQUIRED)

    def test_connected_database_name_must_match_the_private_configuration(self):
        fake_db = _FakeDB(self.config)
        fake_db.name = "unrelated_database"
        code, _, output = self._run("--private-config", self.config_path, db=fake_db)
        self.assertEqual(code, script.EXIT_VALIDATION_ERROR)
        self.assertNotIn(fake_db.name, output)

    def test_authorized_apply_passes_only_the_configured_scope_to_repair(self):
        fake_db = _FakeDB(self.config)
        with patch.object(script, "_apply_controlled_repairs", return_value=[]) as repair:
            code, _, _ = self._run("--private-config", self.config_path, *self._apply_flags(), db=fake_db)
        self.assertIn(code, {script.EXIT_OK, script.EXIT_CONTENT_ONLY_GAPS})
        repair.assert_called_once()
        self.assertEqual(repair.call_args.args[1], self.specs)
        self.assertEqual(repair.call_args.kwargs["authorization"], self.config.upgrade_authorization)

    def test_identity_conflict_blocks_apply_before_writes(self):
        fake_db = _FakeDB(self.config)
        fake_db["projects"].docs[0]["owner_email"] = "different@example.test"
        with patch.object(script, "_apply_controlled_repairs") as repair:
            with self.assertRaisesRegex(RuntimeError, "project_owner_conflict"):
                self._run("--private-config", self.config_path, *self._apply_flags(), db=fake_db)
        repair.assert_not_called()

    def test_module_import_does_not_connect_database(self):
        module_name = "scripts.complete_internal_validation_accounts"
        prior = sys.modules.pop(module_name, None)
        try:
            with patch("app.database.connect_to_mongo") as connect_mock:
                loaded = importlib.import_module(module_name)
            self.assertIsInstance(loaded, ModuleType)
            connect_mock.assert_not_called()
        finally:
            if prior is not None:
                sys.modules[module_name] = prior
            else:
                sys.modules.pop(module_name, None)

    def test_legacy_mint_wallet_alias_does_not_trigger_conflict(self):
        fake_db = _FakeDB(self.config, mint_wallet_only=True)
        audit = script._audit_account(fake_db, self.specs["legacy_owner"], self.config.canonical_mint)
        self.assertNotIn("unexpected_canonical_mint_conflict", audit.get("conflicts") or [])
        self.assertEqual(
            (audit.get("mint") or {}).get("wallet_address"),
            self.mint["wallet_address"],
        )

    def test_audit_completion_verdict_uses_updated_terms(self):
        verdict = script._audit_completion_verdict([], [])
        self.assertEqual(verdict, script.AUDIT_VERDICT_SAFE_REPAIRS)

    def test_household_verdict_is_authorized_upgrade_pending_apply(self):
        verdict = script._final_verdict_for_account(
            {
                "account_key": "upgraded_household",
                "conflicts": ["missing_upgrade_evidence"],
                "upgrade": {"authorization_satisfied": True},
                "actual_content_inventory": [],
            }
        )
        self.assertEqual(
            verdict,
            "SYSTEM READY — AUTHORIZED UPGRADE RECORD PENDING APPLY",
        )

    def test_business_authorizations_needed_empty_when_ceo_auth_applied(self):
        audits = [
            {
                "account_key": "upgraded_household",
                "conflicts": ["missing_upgrade_evidence"],
                "upgrade": {"event_id": None, "proposed_action_when_missing": "x"},
                "system_completion_matrix": {},
            }
        ]
        script._apply_operator_authorization(
            audits,
            self.authorization,
        )
        self.assertEqual(script._business_authorizations_needed(audits), [])

    def test_proposed_repairs_lists_legacy_no_write_when_not_required(self):
        audits = [
            {
                "account_key": "legacy_owner",
                "conflicts": [],
                "mint": {
                    "mint_record_id": self.mint["mint_record_id"],
                    "wallet_address": self.mint["wallet_address"],
                    "wallet_field_sources": {"project.mint_wallet": self.mint["wallet_address"]},
                },
            }
        ]
        repairs = script._build_proposed_repairs(
            audits,
            self.specs,
            self.authorization,
            self.config.canonical_mint,
        )
        legacy = [item for item in repairs if item.get("account_key") == "legacy_owner"][0]
        self.assertEqual(legacy.get("proposed_value"), "no_write_required")

    def test_intended_state_summary_lists_all_accounts(self):
        summary = script.build_intended_state_summary(self.specs)
        self.assertEqual(len(summary), 3)
        keys = {item["account_key"] for item in summary}
        self.assertEqual(keys, {"portrait_owner", "upgraded_household", "legacy_owner"})


if __name__ == "__main__":
    unittest.main()
