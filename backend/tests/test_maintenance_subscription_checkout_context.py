import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId

from app.services import maintenance_subscription_service, paid_addon_service, project_entitlement_service

REPO_ROOT = Path(__file__).resolve().parents[2]


class _Collection:
    def __init__(self, documents):
        self.documents = documents
        self.lock = RLock()

    def _find(self, query):
        for document in self.documents:
            if all(
                document.get(key) in value["$in"] if isinstance(value, dict) and "$in" in value
                else document.get(key) == value
                for key, value in query.items()
            ):
                return document
        return None

    def find_one(self, query, projection=None):
        with self.lock:
            return deepcopy(self._find(query))

    def update_one(self, query, update):
        with self.lock:
            document = self._find(query)
            if document is None:
                return SimpleNamespace(matched_count=0)
            document.update(deepcopy(update.get("$set", {})))
            for key in update.get("$unset", {}):
                document.pop(key, None)
            return SimpleNamespace(matched_count=1)


class MaintenanceSubscriptionCheckoutContextTests(unittest.TestCase):
    def setUp(self):
        self.project_id = str(ObjectId())
        self.user_id = str(ObjectId())
        self.entitlement = {
            "_id": ObjectId(),
            "project_id": ObjectId(self.project_id),
            "user_id": ObjectId(self.user_id),
            "package_code": "legacy_plus",
            "purchased_at": datetime.now(UTC) - timedelta(days=60),
            "maintenance_checkout": {
                "session_id": "cs_owner", "user_id": self.user_id, "project_id": self.project_id,
                "customer_id": "cus_owner", "package_code": "legacy_plus",
                "price_id": "price_annual", "billing_interval": "yearly",
            },
        }
        self.project = {
            "_id": ObjectId(self.project_id),
            "owner_user_id": self.user_id,
            "owner_email": "owner@example.com",
            "package_code": "legacy_plus",
        }
        self.user = {
            "_id": ObjectId(self.user_id),
            "email": "owner@example.com",
            "stripe_customer_id": "cus_owner",
        }
        self.db = {
            "project_entitlements": _Collection([self.entitlement]),
            "projects": _Collection([self.project]),
            "users": _Collection([self.user]),
            "project_members": _Collection([]),
            "orders": _Collection([]),
        }
        self.subscription = {
            "id": "sub_owner",
            "customer": "cus_owner",
            "status": "active",
            "created": 1700000000,
            "items": {"data": [{
                "quantity": 1,
                "current_period_start": 1700000000,
                "current_period_end": 1731536000,
                "price": {
                    "id": "price_annual",
                    "currency": "usd",
                    "unit_amount": 149000,
                    "recurring": {"interval": "year", "interval_count": 1},
                    "product": {
                        "id": "prod_maintenance",
                        "name": "Legacy Plus Maintenance Yearly",
                        "metadata": {"item_type": "maintenance", "package_code": "legacy_plus"},
                    },
                },
            }]},
        }
        self.checkout = {
            "id": "cs_owner",
            "mode": "subscription",
            "payment_status": "paid",
            "subscription": "sub_owner",
            "customer": "cus_owner",
            "customer_details": {"email": "owner@example.com"},
            "client_reference_id": f"tol:v=1&u={self.user_id}&p={self.project_id}&k=legacy_plus&t=maintenance&b=yearly",
        }
        for module in (maintenance_subscription_service, paid_addon_service):
            database_patch = patch.object(module, "get_database", return_value=self.db)
            database_patch.start()
            self.addCleanup(database_patch.stop)
        retrieve_patch = patch.object(
            maintenance_subscription_service.stripe.Subscription, "retrieve",
            side_effect=lambda *args, **kwargs: deepcopy(self.subscription),
        )
        self.retrieve = retrieve_patch.start()
        self.addCleanup(retrieve_patch.stop)
        update_patch = patch.object(
            maintenance_subscription_service, "update_project_entitlement_maintenance",
            side_effect=self._update,
        )
        self.update = update_patch.start()
        self.addCleanup(update_patch.stop)

    def _update(self, **fields):
        self.entitlement.update({
            key: value for key, value in fields.items()
            if key not in {"project_id", "expected_maintenance_sync_revision"}
        })
        self.entitlement["maintenance_sync_revision"] = str(self.update.call_count)
        return deepcopy(self.entitlement)

    def _checkout_event(self):
        return {"type": "checkout.session.completed", "data": {"object": deepcopy(self.checkout)}}

    def test_metadata_project_id_reads_client_reference_context(self):
        payload = {
            "client_reference_id": "tol:v=1&u=user-1&p=project-ctx-1&k=legacy_plus&t=maintenance&b=monthly&c=LIGHT_NEVER_DIES"
        }
        self.assertEqual(
            maintenance_subscription_service._metadata_project_id(payload),
            "project-ctx-1",
        )

    def test_maintenance_subscription_service_keeps_single_checkout_context_parser(self):
        source = (
            REPO_ROOT / "backend" / "app" / "services" / "maintenance_subscription_service.py"
        ).read_text(encoding="utf-8")
        self.assertEqual(source.count("def _metadata_project_id("), 1)

    def test_annual_checkout_uses_retrieved_subscription_not_monthly_default(self):
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertTrue(result["updated"])
        self.assertEqual(self.entitlement["maintenance_plan"], "yearly")
        self.assertEqual(self.entitlement["maintenance_stripe_status"], "active")
        self.assertIsNotNone(self.entitlement["maintenance_current_period_end"])
        self.retrieve.assert_called_once_with("sub_owner", expand=["items.data.price.product"])

    def test_monthly_checkout_uses_verified_monthly_price(self):
        price = self.subscription["items"]["data"][0]["price"]
        price["recurring"]["interval"] = "month"
        price["unit_amount"] = 14900
        self.entitlement["maintenance_checkout"]["billing_interval"] = "monthly"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertTrue(result["updated"])
        self.assertEqual(self.entitlement["maintenance_plan"], "monthly")

    def test_missing_project_never_offers_unbound_activation(self):
        self.checkout.pop("client_reference_id")
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "missing_project_id")
        self.update.assert_not_called()
        self.retrieve.assert_not_called()

    def test_unpaid_checkout_cannot_activate_maintenance(self):
        self.checkout["payment_status"] = "unpaid"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_checkout_not_paid")
        self.update.assert_not_called()

    def test_payment_link_context_without_server_authorization_cannot_bind(self):
        del self.entitlement["maintenance_checkout"]
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_checkout_not_authorized")
        self.update.assert_not_called()

    def test_different_session_cannot_reuse_an_authorized_project(self):
        self.checkout["id"] = "cs_other"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_checkout_not_authorized")
        self.update.assert_not_called()

    def test_billing_email_can_differ_when_server_customer_and_session_match(self):
        self.checkout["customer_details"]["email"] = "billing-contact@example.com"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertTrue(result["updated"])

    def test_wrong_customer_is_rejected(self):
        self.checkout["customer"] = "cus_other"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_customer_association_mismatch")
        self.update.assert_not_called()

    def test_checkout_cannot_replace_the_users_known_stripe_customer(self):
        self.user["stripe_customer_id"] = "cus_original"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_customer_association_mismatch")
        self.update.assert_not_called()

    def test_wrong_owner_is_rejected(self):
        self.project.update(owner_user_id=str(ObjectId()), owner_email="other@example.com")
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_project_ownership_mismatch")
        self.update.assert_not_called()

    def test_authorized_billing_owner_can_start_maintenance(self):
        self.project.update(owner_user_id=str(ObjectId()), owner_email="other@example.com")
        self.db["project_members"].documents.append({
            "project_id": ObjectId(self.project_id), "user_id": ObjectId(self.user_id),
            "status": "active", "role": "billing_owner",
        })
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertTrue(result["updated"])

    def test_wrong_package_product_is_rejected_even_at_correct_price(self):
        self.subscription["items"]["data"][0]["price"]["product"]["metadata"]["package_code"] = "legacy_snapshot"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_product_price_mismatch")
        self.update.assert_not_called()

    def test_wrong_price_is_rejected(self):
        self.subscription["items"]["data"][0]["price"]["unit_amount"] = 1900
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_product_price_mismatch")
        self.update.assert_not_called()

    def test_name_only_legacy_catalog_product_can_bind(self):
        self.subscription["items"]["data"][0]["price"]["product"]["metadata"] = {}
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertTrue(result["updated"])

    def test_unbound_subscription_metadata_cannot_create_association(self):
        self.subscription["metadata"] = {"project_id": self.project_id}
        result = maintenance_subscription_service.sync_maintenance_subscription_event(
            {"type": "customer.subscription.created", "data": {"object": self.subscription}}
        )
        self.assertEqual(result["reason"], "maintenance_subscription_not_bound")
        self.update.assert_not_called()

    def test_late_event_uses_current_subscription_state_and_preserves_legacy_binding(self):
        self.entitlement.update(
            maintenance_stripe_subscription_id="sub_owner",
            maintenance_stripe_customer_id="cus_owner",
        )
        stale_payload = deepcopy(self.subscription)
        stale_payload["items"]["data"][0]["price"]["recurring"]["interval"] = "month"
        self.subscription["status"] = "canceled"
        self.subscription["items"]["data"][0]["price"]["unit_amount"] = 99900
        result = maintenance_subscription_service.sync_maintenance_subscription_event(
            {"type": "customer.subscription.created", "data": {"object": stale_payload}}
        )
        self.assertTrue(result["updated"])
        self.assertEqual(self.entitlement["maintenance_plan"], "yearly")
        self.assertEqual(self.entitlement["maintenance_status"], "canceled")

    def test_bound_subscription_cannot_be_reassigned_by_invoice_metadata(self):
        self.entitlement.update(
            maintenance_stripe_subscription_id="sub_owner", maintenance_stripe_customer_id="cus_owner"
        )
        result = maintenance_subscription_service.sync_maintenance_invoice_event({
            "type": "invoice.paid", "data": {"object": {
                "subscription": "sub_owner", "customer": "cus_owner",
                "metadata": {"project_id": str(ObjectId())},
            }},
        })
        self.assertEqual(result["reason"], "maintenance_project_association_mismatch")
        self.update.assert_not_called()

    def test_old_paid_invoice_cannot_reactivate_canceled_subscription(self):
        self.entitlement.update(
            maintenance_stripe_subscription_id="sub_owner", maintenance_stripe_customer_id="cus_owner"
        )
        self.subscription["status"] = "canceled"
        result = maintenance_subscription_service.sync_maintenance_invoice_event({
            "type": "invoice.paid", "data": {"object": {
                "subscription": "sub_owner", "customer": "cus_owner", "created": 1700000000,
            }},
        })
        self.assertTrue(result["updated"])
        self.assertEqual(self.entitlement["maintenance_status"], "canceled")
        self.assertEqual(self.entitlement["maintenance_plan"], "yearly")

    def test_old_failed_invoice_cannot_revoke_recovered_active_subscription(self):
        self.entitlement.update(
            maintenance_stripe_subscription_id="sub_owner", maintenance_stripe_customer_id="cus_owner",
            maintenance_status="past_due",
        )
        result = maintenance_subscription_service.sync_maintenance_invoice_event({
            "type": "invoice.payment_failed", "data": {"object": {
                "subscription": "sub_owner", "customer": "cus_owner", "created": 1700000000,
            }},
        })
        self.assertTrue(result["updated"])
        self.assertEqual(self.entitlement["maintenance_status"], "active")
        self.assertEqual(self.entitlement["maintenance_stripe_status"], "active")

    def _check_concurrent_cancellation(self, handler, old_event):
        self.entitlement.update(
            maintenance_stripe_subscription_id="sub_owner", maintenance_stripe_customer_id="cus_owner",
        )
        self.update.side_effect = project_entitlement_service.update_project_entitlement_maintenance
        first_started, release_first = Event(), Event()

        def retrieve(_subscription_id):
            snapshot = deepcopy(self.subscription)
            if not first_started.is_set():
                first_started.set()
                if not release_first.wait(timeout=5):
                    raise AssertionError("Concurrent test did not release the delayed response")
            return snapshot

        with patch.object(project_entitlement_service, "get_database", return_value=self.db), patch.object(
            maintenance_subscription_service, "_retrieve_subscription", side_effect=retrieve,
        ), ThreadPoolExecutor(max_workers=1) as pool:
            delayed = pool.submit(handler, old_event)
            try:
                self.assertTrue(first_started.wait(timeout=3))
                self.subscription["status"] = "canceled"
                result = maintenance_subscription_service.sync_maintenance_subscription_event({
                    "type": "customer.subscription.deleted", "data": {"object": deepcopy(self.subscription)},
                })
                self.assertTrue(result["updated"])
                self.assertEqual(self.entitlement["maintenance_status"], "canceled")
            finally:
                release_first.set()
            with self.assertRaisesRegex(RuntimeError, "maintenance_subscription_state_conflict"):
                delayed.result(timeout=3)
            self.assertEqual(self.entitlement["maintenance_status"], "canceled")
            self.assertEqual(self.entitlement["maintenance_stripe_status"], "canceled")
            # Stripe retries the conflicting event against the latest revision.
            self.assertTrue(handler(old_event)["updated"])
            self.assertEqual(self.entitlement["maintenance_status"], "canceled")

    def test_concurrent_old_subscription_response_cannot_overwrite_cancellation(self):
        self._check_concurrent_cancellation(
            maintenance_subscription_service.sync_maintenance_subscription_event,
            {"type": "customer.subscription.updated", "data": {"object": deepcopy(self.subscription)}},
        )

    def test_concurrent_old_invoice_response_cannot_overwrite_cancellation(self):
        self._check_concurrent_cancellation(
            maintenance_subscription_service.sync_maintenance_invoice_event,
            {"type": "invoice.paid", "data": {"object": {"subscription": "sub_owner", "customer": "cus_owner"}}},
        )

    def test_concurrent_old_checkout_response_cannot_overwrite_cancellation(self):
        self._check_concurrent_cancellation(
            maintenance_subscription_service.sync_maintenance_checkout_event, self._checkout_event(),
        )

    def test_administrative_maintenance_updates_also_advance_revision(self):
        with patch.object(project_entitlement_service, "get_database", return_value=self.db):
            project_entitlement_service.update_project_entitlement_maintenance(
                project_id=self.project_id, maintenance_status="past_due",
            )
            first_revision = self.entitlement["maintenance_sync_revision"]
            project_entitlement_service.update_project_entitlement_maintenance(
                project_id=self.project_id, maintenance_status="canceled",
            )
            self.assertTrue(first_revision)
            self.assertNotEqual(first_revision, self.entitlement["maintenance_sync_revision"])

    def test_entitlement_upsert_invalidates_a_pending_maintenance_response(self):
        with patch.object(project_entitlement_service, "get_database", return_value=self.db):
            old_revision = maintenance_subscription_service._maintenance_sync_revision(self.project_id)
            project_entitlement_service.upsert_project_entitlement(
                project_id=self.project_id, user_id=self.user_id, package_code="legacy_plus",
                purchased_at=self.entitlement["purchased_at"],
            )
            self.assertTrue(self.entitlement["maintenance_sync_revision"])
            with self.assertRaisesRegex(RuntimeError, "maintenance_subscription_state_conflict"):
                project_entitlement_service.update_project_entitlement_maintenance(
                    project_id=self.project_id, maintenance_status="active",
                    expected_maintenance_sync_revision=old_revision,
                )
            self.assertEqual(self.entitlement["maintenance_status"], "not_started")

    def test_duplicate_checkout_keeps_the_existing_binding(self):
        maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertTrue(result["updated"])
        self.assertEqual(self.entitlement["maintenance_stripe_subscription_id"], "sub_owner")
        self.assertEqual(self.entitlement["maintenance_plan"], "yearly")

    def test_new_subscription_does_not_overwrite_an_existing_binding(self):
        self.entitlement["maintenance_stripe_subscription_id"] = "sub_existing"
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertEqual(result["reason"], "maintenance_subscription_already_bound")
        self.update.assert_not_called()

    def test_trial_checkout_preserves_purchase_plus_thirty_day_schedule(self):
        self.checkout["payment_status"] = "no_payment_required"
        self.subscription["status"] = "trialing"
        purchased_at = datetime.now(UTC) - timedelta(days=2)
        self.entitlement["purchased_at"] = purchased_at
        result = maintenance_subscription_service.sync_maintenance_checkout_event(self._checkout_event())
        self.assertTrue(result["updated"])
        self.assertEqual(self.entitlement["maintenance_status"], "scheduled")
        self.assertEqual(self.entitlement["maintenance_scheduled_start_at"], purchased_at + timedelta(days=30))


if __name__ == "__main__":
    unittest.main()
