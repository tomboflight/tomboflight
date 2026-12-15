"""Regression tests for retired payment isolation; synthetic identifiers only."""
import hashlib
import unittest
from unittest.mock import Mock, patch

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.core import checkout_replay_policy as policy
from app.routes import stripe_webhooks
from app.services import order_service, maintenance_subscription_service, manual_fulfillment_service


RETIRED_SESSION = "cs_test_retired_synthetic"
RETIRED_INTENT = "pi_retired_synthetic"
FRESH_SESSION = "cs_test_fresh_synthetic"
OWNER_ID = "507f1f77bcf86cd799439012"
OTHER_OWNER_ID = "507f1f77bcf86cd799439013"


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def event(kind="checkout.session.completed", session_id=RETIRED_SESSION):
    return {
        "id": "evt_synthetic_new_delivery",
        "type": kind,
        "data": {"object": {"id": session_id}},
    }


class CheckoutReplayPolicyTests(unittest.TestCase):
    def setUp(self):
        self.registry = ",".join([digest(RETIRED_SESSION), digest(RETIRED_INTENT)])
        self.config = patch.object(
            settings, "stripe_retired_payment_ids_sha256", self.registry
        )
        self.config.start()
        self.addCleanup(self.config.stop)
        self.user = {"_id": OWNER_ID, "email": "owner@example.com", "status": "active"}

    def test_exact_identity_not_email_or_prefix(self):
        self.assertTrue(policy.is_retired_payment_id(RETIRED_SESSION))
        self.assertTrue(policy.is_retired_payment_id(RETIRED_INTENT))
        self.assertTrue(policy.is_retired_payment_id({"id": RETIRED_INTENT}))
        self.assertFalse(policy.is_retired_payment_id(RETIRED_SESSION + "_different"))
        self.assertFalse(policy.is_retired_payment_id(FRESH_SESSION))
        self.assertFalse(policy.is_retired_payment_id(None))

    def test_configuration_is_strict(self):
        self.assertEqual(policy.parse_retired_payment_digests(""), frozenset())
        self.assertEqual(len(policy.parse_retired_payment_digests(self.registry)), 2)
        for malformed in ["not-a-digest", digest(RETIRED_SESSION) + ",",
                          digest(RETIRED_SESSION) + "," + digest(RETIRED_SESSION)]:
            with self.subTest(malformed=malformed):
                with self.assertRaises(RuntimeError):
                    policy.parse_retired_payment_digests(malformed)

    def test_invalid_runtime_configuration_does_not_allow_checkout(self):
        with patch.object(settings, "stripe_retired_payment_ids_sha256", "invalid"):
            with self.assertRaises(RuntimeError):
                policy.require_checkout_not_retired(FRESH_SESSION)

    def test_missing_production_registry_blocks_payment_but_not_empty_identifier(self):
        with (
            patch.object(settings, "environment", "production"),
            patch.object(settings, "stripe_retired_payment_ids_sha256", ""),
        ):
            self.assertFalse(policy.is_retired_payment_id(None))
            with self.assertRaises(RuntimeError):
                policy.require_checkout_not_retired(FRESH_SESSION)
        with patch.object(settings, "environment", "production"):
            self.assertFalse(policy.is_retired_payment_id(FRESH_SESSION))

    def test_retired_webhook_never_claims_or_writes_event(self):
        for kind, identifier in [
            ("checkout.session.completed", RETIRED_SESSION),
            ("checkout.session.async_payment_succeeded", RETIRED_SESSION),
            ("checkout.session.async_payment_failed", RETIRED_SESSION),
            ("payment_intent.succeeded", RETIRED_INTENT),
        ]:
            with (
                self.subTest(kind=kind),
                patch.object(stripe_webhooks, "get_database") as db,
                patch.object(stripe_webhooks, "upsert_order_from_stripe_event") as order,
                patch.object(stripe_webhooks, "sync_maintenance_checkout_event") as maintenance,
            ):
                result = stripe_webhooks._process_verified_event(event(kind, identifier))
                self.assertTrue(result["received"])
                self.assertTrue(result["ignored"])
                self.assertEqual(result["reason"], "retired_payment")
                db.assert_not_called()
                order.assert_not_called()
                maintenance.assert_not_called()

    def test_retired_intent_blocks_different_session_in_webhook(self):
        payload = event(session_id=FRESH_SESSION)
        payload["data"]["object"]["payment_intent"] = RETIRED_INTENT
        with patch.object(stripe_webhooks, "get_database") as db:
            self.assertEqual(
                stripe_webhooks._process_verified_event(payload)["reason"], "retired_payment"
            )
            db.assert_not_called()

    def test_direct_checkout_stops_before_database_and_stripe(self):
        with (
            patch.object(order_service, "_get_orders_collection") as orders,
            patch.object(order_service, "_retrieve_checkout_session") as stripe_read,
        ):
            with self.assertRaises(policy.RetiredPaymentError):
                order_service._create_verified_paid_package_order(
                    user=self.user, session_id=RETIRED_SESSION
                )
            orders.assert_not_called()
            stripe_read.assert_not_called()

    def test_independent_webhook_order_handler_cannot_recreate_identity(self):
        with (
            patch.object(order_service, "_retrieve_checkout_session") as stripe_read,
            patch.object(order_service, "create_pending_checkout_user") as create,
            patch.object(order_service, "_get_orders_collection") as orders,
        ):
            result = order_service.upsert_order_from_stripe_event(event())
            self.assertEqual(result["reason"], "retired_payment")
            stripe_read.assert_not_called()
            create.assert_not_called()
            orders.assert_not_called()

    def test_authoritative_retrieval_of_retired_intent_blocks_fulfillment(self):
        with (
            patch.object(order_service.stripe.checkout.Session, "retrieve",
                         return_value={"id": FRESH_SESSION, "payment_intent": RETIRED_INTENT}),
            patch.object(order_service, "create_pending_checkout_user") as create,
            patch.object(order_service, "_get_orders_collection") as orders,
        ):
            result = order_service.upsert_order_from_stripe_event(event(session_id=FRESH_SESSION))
            self.assertEqual(result["reason"], "retired_payment")
            self.assertTrue(result["ignored"])
            create.assert_not_called()
            orders.assert_not_called()

    def test_retired_maintenance_checkout_cannot_update_entitlement(self):
        payload = event()
        payload["data"]["object"].update({"mode": "subscription", "metadata": {"project_id": OWNER_ID}})
        with patch.object(maintenance_subscription_service, "update_project_entitlement_maintenance") as update:
            result = maintenance_subscription_service.sync_maintenance_checkout_event(payload)
            self.assertEqual(result["reason"], "retired_payment")
            update.assert_not_called()

    def test_retired_manual_fulfillment_order_is_rejected(self):
        orders = Mock()
        orders.find_one.return_value = {
            "status": "paid", "source": "stripe_verified", "stripe_session_id": RETIRED_SESSION
        }
        with patch.object(manual_fulfillment_service, "_orders", return_value=orders):
            with self.assertRaisesRegex(ValueError, "no longer eligible"):
                manual_fulfillment_service._require_open_order(OWNER_ID)
        orders.update_one.assert_not_called()

    def test_repair_cannot_rebind_explicit_missing_owner(self):
        users = Mock()
        users.find_one.return_value = None
        with (
            patch.object(order_service, "_get_users_collection", return_value=users),
            patch.object(order_service, "_get_user_by_email") as by_email,
            patch.object(order_service, "create_pending_checkout_user") as create,
        ):
            self.assertIsNone(order_service._user_for_order({
                "user_id": ObjectId(OTHER_OWNER_ID), "email": self.user["email"],
                "stripe_session_id": FRESH_SESSION,
            }))
            by_email.assert_not_called()
            create.assert_not_called()

    def test_repair_does_not_reactivate_deleted_owner(self):
        users = Mock()
        users.find_one.return_value = {**self.user, "status": "permanently_deleted"}
        with patch.object(order_service, "_get_users_collection", return_value=users):
            self.assertIsNone(order_service._user_for_order({
                "user_id": ObjectId(OWNER_ID), "stripe_session_id": FRESH_SESSION,
            }))

    def test_repair_preserves_legitimate_existing_owner(self):
        users = Mock()
        users.find_one.return_value = self.user
        with patch.object(order_service, "_get_users_collection", return_value=users):
            self.assertEqual(order_service._user_for_order({
                "user_id": ObjectId(OWNER_ID), "stripe_session_id": FRESH_SESSION,
            }), self.user)

    def test_repair_never_creates_identity_from_email_only_order(self):
        with (
            patch.object(order_service, "_get_users_collection"),
            patch.object(order_service, "_get_user_by_email", return_value=None),
            patch.object(order_service, "create_pending_checkout_user") as create,
        ):
            self.assertIsNone(order_service._user_for_order({
                "email": self.user["email"], "stripe_session_id": FRESH_SESSION,
            }))
            create.assert_not_called()

    def test_webhook_existing_order_cannot_create_replacement_owner(self):
        orders = Mock()
        orders.find_one.return_value = {"user_id": ObjectId(OTHER_OWNER_ID)}
        with (
            patch.object(order_service, "_get_orders_collection", return_value=orders),
            patch.object(order_service, "_retrieve_checkout_session", return_value={
                "id": FRESH_SESSION, "customer_details": {"email": self.user["email"]},
            }),
            patch.object(order_service, "_extract_verified_catalog_purchase_from_session",
                         return_value={"item_type": "package"}),
            patch.object(order_service, "_get_user_by_email", return_value=None),
            patch.object(order_service, "create_pending_checkout_user") as create,
        ):
            result = order_service.upsert_order_from_stripe_event(event(session_id=FRESH_SESSION))
            self.assertEqual(result["reason"], "historical_checkout_owner_unavailable")
            create.assert_not_called()
            orders.insert_one.assert_not_called()
            orders.update_one.assert_not_called()

    def test_valid_retained_order_is_returned_without_new_provisioning(self):
        existing = {"_id": ObjectId(OWNER_ID), "user_id": self.user["_id"],
                    "stripe_session_id": FRESH_SESSION, "email": self.user["email"]}
        orders = Mock()
        orders.find_one.return_value = existing
        with (
            patch.object(order_service, "_get_orders_collection", return_value=orders),
            patch.object(order_service, "_serialize_order", return_value={"id": OWNER_ID}) as serialize,
            patch.object(order_service, "_retrieve_checkout_session") as stripe_read,
            patch.object(order_service, "_attach_project_to_paid_package_order") as provision,
        ):
            self.assertEqual(order_service._create_verified_paid_package_order(
                user=self.user, session_id=FRESH_SESSION
            ), {"id": OWNER_ID})
            serialize.assert_called_once_with(existing)
            stripe_read.assert_not_called()
            provision.assert_not_called()
            orders.insert_one.assert_not_called()

    def test_new_checkout_concurrent_insert_returns_winning_order(self):
        existing = {"_id": ObjectId(OWNER_ID), "user_id": OWNER_ID,
                    "email": self.user["email"], "stripe_session_id": FRESH_SESSION}
        # Use a paid, taxed session so the real catalog and total checks run
        # before the simulated race between checkout recording and the webhook.
        session = {
            "id": FRESH_SESSION, "mode": "payment", "status": "complete",
            "payment_status": "paid", "customer_details": {"email": self.user["email"]},
            "currency": "usd", "amount_subtotal": 320_000, "amount_total": 336_000,
            "total_details": {"amount_discount": 0, "amount_tax": 16_000, "amount_shipping": 0},
            "line_items": {"has_more": False, "data": [{
                "quantity": 1, "amount_subtotal": 320_000, "amount_discount": 0,
                "amount_tax": 16_000, "amount_total": 336_000, "currency": "usd",
                "price": {
                    "id": "price_test_legacy_plus", "unit_amount": 320_000,
                    "currency": "usd", "tax_behavior": "exclusive",
                    "product": {"id": "prod_test_legacy_plus", "name": "Legacy Plus",
                                "metadata": {"package_code": "legacy_plus"}},
                },
            }]},
        }
        orders = Mock()
        orders.find_one.side_effect = [None, existing]
        orders.insert_one.side_effect = DuplicateKeyError("synthetic race")
        with (
            patch.object(order_service, "_get_orders_collection", return_value=orders),
            patch.object(order_service, "_retrieve_checkout_session", return_value=session),
            patch.object(order_service, "manual_fulfillment_mode_enabled", return_value=False),
            patch.object(order_service, "_serialize_order", return_value={"id": OWNER_ID}) as serialize,
            patch.object(order_service, "_attach_project_to_paid_package_order") as provision,
            patch.object(order_service, "_trigger_package_provisioning") as reconcile,
        ):
            self.assertEqual(order_service._create_verified_paid_package_order(
                user=self.user, session_id=FRESH_SESSION
            ), {"id": OWNER_ID})
            orders.insert_one.assert_called_once()
            attempted = orders.insert_one.call_args.args[0]
            self.assertEqual(attempted["amount_total_cents"], 336_000)
            self.assertEqual(attempted["catalog_amount_cents"], 320_000)
            self.assertEqual(attempted["currency"], "usd")
            serialize.assert_called_once_with(existing)
            provision.assert_not_called()
            reconcile.assert_not_called()


if __name__ == "__main__":
    unittest.main()
