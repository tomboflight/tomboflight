import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId
from fastapi import HTTPException

from app.routes import billing
from app.services import maintenance_checkout_service as checkout
from app.services import paid_addon_service


def _field(document, path):
    for key in path.split("."):
        if not isinstance(document, dict):
            return None
        document = document.get(key)
    return document


class _Collection:
    def __init__(self, documents):
        self.documents = documents
        self.reject_claim = False

    def _find(self, query):
        for document in self.documents:
            if all(
                _field(document, key) in value["$in"] if isinstance(value, dict) and "$in" in value
                else _field(document, key) == value
                for key, value in query.items()
            ):
                return document
        return None

    def find_one(self, query, projection=None):
        return deepcopy(self._find(query))

    def update_one(self, query, update):
        document = self._find(query)
        if document is None:
            return SimpleNamespace(matched_count=0)
        for path, value in update.get("$set", {}).items():
            target = document
            parts = path.split(".")
            for key in parts[:-1]:
                target = target.setdefault(key, {})
            target[parts[-1]] = deepcopy(value)
        return SimpleNamespace(matched_count=1)

    def find_one_and_update(self, query, update, **kwargs):
        if self.reject_claim or not self.update_one(query, update).matched_count:
            return None
        return self.find_one({"_id": query["_id"]})


class MaintenanceCheckoutServiceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 9, 12, tzinfo=UTC)
        self.user_id = str(ObjectId())
        self.project_id = str(ObjectId())
        self.user = {
            "_id": ObjectId(self.user_id), "email": "owner@example.com",
            "stripe_customer_id": "cus_owner", "account_type": "customer",
        }
        self.project = {
            "_id": ObjectId(self.project_id), "owner_user_id": self.user_id,
            "owner_email": "owner@example.com",
        }
        self.entitlement = {
            "_id": ObjectId(), "project_id": ObjectId(self.project_id), "user_id": self.user_id,
            "status": "active", "package_code": "legacy_plus",
            "purchased_at": self.now - timedelta(days=60),
        }
        self.db = {
            "users": _Collection([self.user]), "projects": _Collection([self.project]),
            "project_entitlements": _Collection([self.entitlement]), "project_members": _Collection([]),
        }
        self.customer = {"id": "cus_owner", "metadata": {"user_id": self.user_id}}
        self.prices = [self._price("month", 14900), self._price("year", 149000)]
        self.sessions = {}
        self.patch(checkout, "get_database", return_value=self.db)
        self.patch(paid_addon_service, "get_database", return_value=self.db)
        self.patch(checkout, "_utcnow", side_effect=lambda: self.now)
        self.patch(checkout, "_require_stripe")
        self.patch(checkout, "_public_app_base", return_value="https://tomboflight.com")
        self.customer_retrieve = self.patch(checkout.stripe.Customer, "retrieve", side_effect=lambda *a, **k: deepcopy(self.customer))
        self.customer_create = self.patch(checkout.stripe.Customer, "create", side_effect=AssertionError("No customer creation"))
        self.price_create = self.patch(checkout.stripe.Price, "create", side_effect=AssertionError("No price creation"))
        self.product_create = self.patch(checkout.stripe.Product, "create", side_effect=AssertionError("No product creation"))
        self.price_list = self.patch(checkout.stripe.Price, "list", side_effect=lambda **k: {"data": deepcopy(self.prices)})
        self.subscription_list = self.patch(checkout.stripe.Subscription, "list", return_value={"data": []})
        self.session_create = self.patch(checkout.stripe.checkout.Session, "create", side_effect=self._create_session)
        self.session_retrieve = self.patch(checkout.stripe.checkout.Session, "retrieve", side_effect=lambda session_id: deepcopy(self.sessions[session_id]))

    def patch(self, target, name, **kwargs):
        patched = patch.object(target, name, **kwargs)
        result = patched.start()
        self.addCleanup(patched.stop)
        return result

    def _price(self, interval, amount):
        return {
            "id": f"price_{interval}", "active": True, "currency": "usd", "unit_amount": amount,
            "recurring": {"interval": interval, "interval_count": 1, "usage_type": "licensed"},
            "product": {
                "id": "prod_maintenance", "active": True, "name": "Legacy Plus Maintenance",
                "metadata": {"item_type": "maintenance", "package_code": "legacy_plus"},
            },
        }

    def _create_session(self, **params):
        session_id = f"cs_{len(self.sessions) + 1}"
        session = {
            "id": session_id, "url": f"https://checkout.stripe.com/c/pay/{session_id}",
            "mode": params["mode"], "customer": params["customer"], "metadata": deepcopy(params["metadata"]),
            "status": "open", "expires_at": params["expires_at"],
        }
        self.sessions[session_id] = deepcopy(session)
        return session

    def create(self, interval="monthly", **overrides):
        params = {"user": self.user, "project_id": self.project_id, "billing_interval": interval}
        params.update(overrides)
        return checkout.create_maintenance_checkout_session(**params)

    def assert_blocked(self, code, interval="monthly"):
        with self.assertRaises(checkout.MaintenanceCheckoutError) as raised:
            self.create(interval)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def test_owner_checkout_uses_existing_customer_exact_price_and_server_metadata(self):
        result = self.create()
        params = self.session_create.call_args.kwargs
        self.assertEqual(params["customer"], "cus_owner")
        self.assertNotIn("customer_email", params)
        self.assertEqual(params["line_items"], [{"price": "price_month", "quantity": 1}])
        self.assertEqual(params["metadata"], params["subscription_data"]["metadata"])
        self.assertEqual(params["metadata"]["project_id"], self.project_id)
        self.assertEqual(params["metadata"]["user_id"], self.user_id)
        self.assertEqual(params["metadata"]["item_type"], "maintenance")
        self.assertEqual(self.entitlement["maintenance_checkout"]["session_id"], result["session_id"])
        self.assertEqual(params["automatic_tax"], {"enabled": True})
        self.assertEqual(params["payment_method_collection"], "always")
        self.assertEqual(params["payment_method_types"], ["card"])
        self.assertEqual(params["billing_address_collection"], "required")
        self.assertFalse(params["allow_promotion_codes"])
        self.customer_create.assert_not_called()

    def test_unauthorized_owner_is_rejected_before_any_stripe_call(self):
        self.project.update(owner_user_id=str(ObjectId()), owner_email="other@example.com")
        self.assert_blocked("maintenance_project_forbidden")
        self.customer_retrieve.assert_not_called()
        self.session_create.assert_not_called()

    def test_authorized_billing_owner_can_checkout(self):
        self.project.update(owner_user_id=str(ObjectId()), owner_email="other@example.com")
        self.db["project_members"].documents.append({
            "project_id": ObjectId(self.project_id), "user_id": ObjectId(self.user_id),
            "status": "active", "role": "billing_owner",
        })
        self.assertEqual(self.create()["project_id"], self.project_id)

    def test_revoked_entitlement_is_rejected(self):
        self.entitlement["status"] = "refunded"
        self.assert_blocked("maintenance_billing_review_required")
        self.session_create.assert_not_called()

    def test_missing_purchase_date_never_invents_a_billing_start(self):
        del self.entitlement["purchased_at"]
        self.assert_blocked("maintenance_billing_review_required")
        self.session_create.assert_not_called()

    def test_canonical_customer_is_loaded_from_database_not_request(self):
        supplied_user = dict(self.user, stripe_customer_id="cus_wrong")
        self.create(user=supplied_user)
        self.customer_retrieve.assert_called_once_with("cus_owner")

    def test_paid_project_without_canonical_customer_requires_support(self):
        del self.user["stripe_customer_id"]
        self.assert_blocked("maintenance_billing_review_required")
        self.customer_retrieve.assert_not_called()
        self.customer_create.assert_not_called()
        self.session_create.assert_not_called()

    def test_transient_customer_error_never_creates_replacement_customer(self):
        self.customer_retrieve.side_effect = RuntimeError("simulated provider timeout")
        error = self.assert_blocked("maintenance_provider_unavailable")
        self.assertEqual(error.status_code, 503)
        self.customer_create.assert_not_called()
        self.session_create.assert_not_called()

    def test_deleted_or_mismatched_customer_requires_review(self):
        for changes in ({"deleted": True}, {"id": "cus_other"}, {"metadata": {"user_id": "other"}}):
            with self.subTest(changes=changes):
                self.customer = {"id": "cus_owner", **changes}
                self.assert_blocked("maintenance_billing_review_required")
        self.session_create.assert_not_called()

    def test_existing_entitlement_customer_cannot_be_replaced(self):
        self.entitlement["maintenance_stripe_customer_id"] = "cus_other"
        self.assert_blocked("maintenance_billing_review_required")
        self.session_create.assert_not_called()

    def test_missing_ambiguous_or_wrong_product_price_never_creates_checkout(self):
        for prices in ([], [self.prices[0], deepcopy(self.prices[0])], [self._price("month", 1900)]):
            with self.subTest(prices=prices):
                self.prices = prices
                self.assert_blocked("maintenance_price_unavailable")
        self.prices = [self._price("month", 14900)]
        self.prices[0]["product"]["metadata"]["package_code"] = "legacy_snapshot"
        self.assert_blocked("maintenance_price_unavailable")
        self.session_create.assert_not_called()
        self.price_create.assert_not_called()
        self.product_create.assert_not_called()

    def test_catalog_matching_rejects_wrong_interval_count_metering_and_transformation(self):
        for changes in (
            {"recurring": {"interval": "month", "interval_count": 2}},
            {"recurring": {"interval": "month", "usage_type": "metered"}},
            {"transform_quantity": {"divide_by": 10, "round": "up"}},
            {"active": False},
        ):
            with self.subTest(changes=changes):
                self.prices = [{**self._price("month", 14900), **changes}]
                self.assert_blocked("maintenance_price_unavailable")
        self.session_create.assert_not_called()

    def test_truncated_price_results_cannot_claim_uniqueness(self):
        self.price_list.side_effect = None
        self.price_list.return_value = {"data": [self.prices[0]], "has_more": True}
        self.assert_blocked("maintenance_provider_unavailable")
        self.session_create.assert_not_called()

    def test_monthly_future_start_is_exactly_purchase_plus_thirty_days(self):
        self.entitlement["purchased_at"] = self.now - timedelta(days=2)
        self.create()
        params = self.session_create.call_args.kwargs
        self.assertEqual(params["subscription_data"]["trial_end"], int((self.now + timedelta(days=28)).timestamp()))
        self.assertEqual(params["line_items"][0]["price"], "price_month")

    def test_annual_future_start_uses_annual_price_and_same_thirty_day_policy(self):
        self.entitlement["purchased_at"] = self.now - timedelta(days=7)
        self.create("yearly")
        params = self.session_create.call_args.kwargs
        self.assertEqual(params["subscription_data"]["trial_end"], int((self.now + timedelta(days=23)).timestamp()))
        self.assertEqual(params["line_items"][0]["price"], "price_year")
        self.assertEqual(params["metadata"]["billing_interval"], "yearly")

    def test_due_or_overdue_start_does_not_add_a_new_trial(self):
        self.create()
        self.assertNotIn("trial_end", self.session_create.call_args.kwargs["subscription_data"])

    def test_within_stripe_trial_minimum_waits_until_due_instead_of_charging_early(self):
        self.entitlement["purchased_at"] = self.now - timedelta(days=29)
        error = self.assert_blocked("maintenance_start_pending")
        self.assertIn((self.now + timedelta(days=1)).isoformat(), str(error))
        self.session_create.assert_not_called()
        self.assertNotIn("maintenance_checkout", self.entitlement)

    def test_already_bound_subscription_requires_portal_even_if_canceled(self):
        self.entitlement.update(maintenance_stripe_subscription_id="sub_old", maintenance_status="canceled")
        self.assert_blocked("maintenance_checkout_pending")
        self.session_create.assert_not_called()

    def test_active_or_unpaid_stripe_subscription_prevents_duplicate_checkout(self):
        for status in ("active", "trialing", "past_due", "incomplete", "unpaid", "paused"):
            with self.subTest(status=status):
                self.subscription_list.return_value = {"data": [{
                    "id": "sub_existing", "status": status,
                    "metadata": {"project_id": self.project_id, "item_type": "maintenance"},
                }]}
                self.assert_blocked("maintenance_checkout_pending")
        self.session_create.assert_not_called()

    def test_unassociated_legacy_subscription_requires_review(self):
        self.subscription_list.return_value = {"data": [{"id": "sub_legacy", "status": "active"}]}
        self.assert_blocked("maintenance_billing_review_required")
        self.session_create.assert_not_called()

    def test_other_projects_and_known_addons_do_not_block_checkout(self):
        self.subscription_list.return_value = {"data": [
            {"status": "active", "metadata": {"project_id": "other_project"}},
            {"status": "active", "metadata": {"item_type": "addon"}},
        ]}
        self.assertEqual(self.create()["session_id"], "cs_1")

    def test_double_click_reuses_verified_open_session(self):
        first = self.create()
        second = self.create()
        self.assertEqual(first, second)
        self.session_create.assert_called_once()
        self.session_retrieve.assert_called_once_with(first["session_id"])

    def test_new_interval_waits_for_existing_session_expiry(self):
        self.create()
        self.assert_blocked("maintenance_checkout_pending", "yearly")
        self.session_create.assert_called_once()

    def test_complete_checkout_waits_for_webhook_instead_of_charging_again(self):
        first = self.create()
        self.sessions[first["session_id"]]["status"] = "complete"
        self.assert_blocked("maintenance_checkout_pending")
        self.session_create.assert_called_once()

    def test_confirmed_expired_session_allows_new_attempt_and_interval(self):
        first = self.create()
        first_key = self.session_create.call_args.kwargs["idempotency_key"]
        self.sessions[first["session_id"]]["status"] = "expired"
        self.now += timedelta(hours=2)
        second = self.create("yearly")
        self.assertNotEqual(first["session_id"], second["session_id"])
        self.assertNotEqual(first_key, self.session_create.call_args.kwargs["idempotency_key"])
        self.assertEqual(self.session_create.call_count, 2)

    def test_provider_timeout_replays_identical_params_and_idempotency_key(self):
        self.session_create.side_effect = RuntimeError("simulated timeout after request")
        self.assert_blocked("maintenance_provider_unavailable")
        first_params = deepcopy(self.session_create.call_args.kwargs)
        self.now += timedelta(minutes=2)
        self.session_create.side_effect = self._create_session
        self.create()
        self.assertEqual(first_params, self.session_create.call_args.kwargs)

    def test_old_ambiguous_attempt_never_rolls_over_to_a_new_charge(self):
        self.session_create.side_effect = RuntimeError("simulated timeout")
        self.assert_blocked("maintenance_provider_unavailable")
        first_attempt = deepcopy(self.entitlement["maintenance_checkout"])
        self.now += timedelta(hours=2)
        self.assert_blocked("maintenance_billing_review_required")
        self.assertEqual(self.entitlement["maintenance_checkout"], first_attempt)
        self.session_create.assert_called_once()

    def test_claim_race_does_not_create_another_session(self):
        self.db["project_entitlements"].reject_claim = True
        self.assert_blocked("maintenance_checkout_pending")
        self.session_create.assert_not_called()

    def test_existing_session_wrong_customer_is_rejected(self):
        first = self.create()
        self.sessions[first["session_id"]]["customer"] = "cus_other"
        self.assert_blocked("maintenance_billing_review_required")
        self.session_create.assert_called_once()

    def test_redirect_is_only_to_verified_stripe_host(self):
        first = self.create()
        self.sessions[first["session_id"]]["url"] = "https://checkout.stripe.com.evil.example/pay"
        self.assert_blocked("maintenance_provider_unavailable")
        self.session_create.assert_called_once()

    def test_route_exposes_safe_actionable_error_and_hides_unexpected_details(self):
        payload = billing.MaintenanceCheckoutRequest(billing_interval="monthly")
        with patch.object(billing, "_require_customer_billing"), patch.object(
            billing, "create_maintenance_checkout_session",
            side_effect=checkout.MaintenanceCheckoutError("maintenance_checkout_pending", "Refresh Billing.", 409),
        ):
            with self.assertRaises(HTTPException) as raised:
                billing.create_maintenance_checkout_route(self.project_id, payload, self.user)
            self.assertEqual(raised.exception.status_code, 409)
            self.assertEqual(raised.exception.detail["message"], "Refresh Billing.")
        with patch.object(billing, "_require_customer_billing"), patch.object(
            billing, "create_maintenance_checkout_session", side_effect=RuntimeError("internal provider detail"),
        ):
            with self.assertRaises(HTTPException) as raised:
                billing.create_maintenance_checkout_route(self.project_id, payload, self.user)
            self.assertEqual(raised.exception.status_code, 503)
            self.assertNotIn("internal provider detail", str(raised.exception.detail))


if __name__ == "__main__":
    unittest.main()
