"""Synthetic Stripe Payment Link shapes for hosted add-on and service purchases."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from bson import ObjectId

from app.services import order_service as orders


# A single Stripe product has two prices. The catalog uses a different code for each.
RECURRING = (
    ("extra_storage_10gb", "Extra Storage +10GB", 1500, 15000),
    ("vault_expansion_25gb", "Vault Expansion +25GB", 2900, 29000),
    ("vault_expansion_50gb", "Vault Expansion +50GB", 5900, 59000),
    ("extra_admin_seat", "Extra Admin Seat", 1900, 19000),
)
SERVICES = (
    ("on_site_photo_scanning", "On-Site Photo Scanning", 59900),
    ("white_glove_archive_support", "White-Glove Archive Support", 199900),
    ("rush_delivery_snapshot_portrait_intro", "Rush Delivery — Snapshot / Portrait Intro", 9900),
    ("rush_delivery_digital_legacy_portrait", "Rush Delivery — Digital Legacy Portrait", 19900),
    ("rush_delivery_household_foundation", "Rush Delivery — Household Foundation", 39900),
    ("rush_delivery_heirloom_legacy_tree", "Rush Delivery — Heirloom Legacy Tree", 75000),
    ("rush_delivery_legacy_plus", "Rush Delivery — Legacy Plus", 150000),
    ("rush_delivery_estate_command_minimum", "Rush Delivery — Estate / Command Minimum", 200000),
)


def _session(code, name, cents, interval=None):
    tags = (
        {"product_family": "add_on", "addon_code": code, "billing_type": "recurring"}
        if interval else {"product_family": "service", "service_code": code, "billing_type": "one_time"}
    )
    price = {
        "id": "price_sample", "currency": "usd", "unit_amount": cents,
        "type": tags["billing_type"], "billing_scheme": "per_unit", "tax_behavior": "exclusive",
        "recurring": {"interval": interval, "interval_count": 1, "usage_type": "licensed"} if interval else None,
        "product": {
            "id": "prod_sample", "name": ("Add-On — " if interval else "Service — ") + name,
            "metadata": tags,
        },
    }
    amounts = {"amount_subtotal": cents, "amount_total": cents + 50}
    return {
        "id": "cs_test_addon_example", "status": "complete", "payment_status": "paid",
        "mode": "subscription" if interval else "payment", "metadata": {},
        "subscription": "sub_example" if interval else None, "currency": "usd",
        "customer_details": {"email": "buyer@example.com"}, **amounts,
        "total_details": {"amount_tax": 50, "amount_discount": 0, "amount_shipping": 0},
        "line_items": {"data": [{
            "quantity": 1, "price": price, "amount_tax": 50, "amount_discount": 0, **amounts,
        }]},
    }


def _verify(session):
    return orders._extract_verified_catalog_purchase_from_session(session)


class PaymentLinkAddonTests(TestCase):
    def test_shared_products_select_all_eight_catalog_rates_without_browser_hints(self):
        for code, name, monthly, annual in RECURRING:
            for interval, plan, cents in (("month", "monthly", monthly), ("year", "yearly", annual)):
                with self.subTest(code=code, plan=plan):
                    item = _verify(_session(code, name, cents, interval))
                    self.assertEqual(item["addon_code"], f"{code}_{plan}")
                    self.assertEqual(item["billing_plan"], plan)
                    self.assertEqual(item["amount_cents"], cents)

    def test_services_require_their_matching_catalog_identity(self):
        for code, name, cents in SERVICES:
            with self.subTest(code=code):
                item = _verify(_session(code, name, cents))
                self.assertEqual(item["addon_code"], code)
                self.assertEqual(item["item_type"], "addon")
                self.assertEqual(item["billing_plan"], "one_time")
                self.assertEqual(item["amount_cents"], cents)

    def test_untrusted_reference_cannot_choose_a_different_rate(self):
        session = _session("extra_storage_10gb", "Extra Storage +10GB", 1500, "month")
        session["client_reference_id"] = "tol:v=1&k=vault_expansion_50gb_yearly&t=addon&b=yearly"
        self.assertEqual(_verify(session)["addon_code"], "extra_storage_10gb_monthly")

    def test_invalid_recurring_terms_and_mismatches_fail_closed(self):
        for label, change in (
            ("unpaid", lambda s, p: s.update(payment_status="unpaid")),
            ("missing subscription", lambda s, p: s.update(subscription=None)),
            ("wrong mode", lambda s, p: s.update(mode="payment")),
            ("wrong product", lambda s, p: p["product"].update(name="Add-On — Vault Expansion +50GB")),
            ("wrong code", lambda s, p: p["product"]["metadata"].update(addon_code="extra_admin_seat")),
            ("conflict", lambda s, p: s["metadata"].update(addon_code="extra_storage_10gb_yearly")),
            ("wrong interval", lambda s, p: p["recurring"].update(interval="year")),
            ("weekly", lambda s, p: p["recurring"].update(interval="week")),
            ("multi-month", lambda s, p: p["recurring"].update(interval_count=2)),
            ("metered", lambda s, p: p["recurring"].update(usage_type="metered")),
            ("transformed", lambda s, p: p.update(transform_quantity={"divide_by": 10})),
            ("tiered", lambda s, p: p.update(billing_scheme="tiered")),
            ("wrong amount", lambda s, p: p.update(unit_amount=1499)),
            ("wrong total", lambda s, p: s.update(amount_total=1500)),
            ("currency", lambda s, p: p.update(currency="eur")),
        ):
            session = _session("extra_storage_10gb", "Extra Storage +10GB", 1500, "month")
            change(session, session["line_items"]["data"][0]["price"])
            with self.subTest(label=label), self.assertRaises(ValueError):
                _verify(session)

    def test_services_reject_unknown_codes_wrong_names_and_recurring_charges(self):
        for update in ("unknown", "wrong_name", "subscription", "unrelated", "conflict"):
            session = _session(*SERVICES[0])
            price = session["line_items"]["data"][0]["price"]
            product = price["product"]
            if update == "unknown":
                product["metadata"]["service_code"] = "unknown"
            elif update == "wrong_name":
                product["name"] = "Service — White-Glove Archive Support"
            elif update == "subscription":
                price["recurring"] = {"interval": "month"}
            elif update == "unrelated":
                product["metadata"]["service_code"] = "extra_upload_pack"
                product["name"] = "Service — Extra Upload Pack"
            else:
                session["metadata"]["item_type"] = "maintenance"
            with self.subTest(update=update), self.assertRaises(ValueError):
                _verify(session)

    def test_project_hint_is_scoped_to_addons_and_rejects_malformed_values(self):
        buyer, project = str(ObjectId()), str(ObjectId())
        reference = f"tol2a_{buyer}_{project}"
        self.assertEqual(
            orders._extract_checkout_context({"client_reference_id": reference}),
            {"addon_user_id": buyer, "addon_project_id": project},
        )
        self.assertEqual(orders._extract_target_project_id({"client_reference_id": reference}), "")
        for invalid in (reference + "_more", reference[:-1], "tol2a_buyer_project", "tol2a_"):
            with self.subTest(reference=invalid):
                self.assertEqual(orders._extract_checkout_context({"client_reference_id": invalid}), {})

    def test_webhook_records_verified_and_unassigned_payments_once(self):
        user = {"_id": ObjectId(), "email": "buyer@example.com", "status": "active"}
        project = {"_id": ObjectId(), "package_code": "command_structure_network"}
        for case in ("legacy", "linked", "missing", "wrong_buyer", "forbidden"):
            linked = case in ("legacy", "linked")
            session = _session("extra_admin_seat", "Extra Admin Seat", 19000, "year")
            if case == "legacy":
                session["client_reference_id"] = f"tol:v=1&t=extra&p={project['_id']}"
            elif case != "missing":
                buyer = ObjectId() if case == "wrong_buyer" else user["_id"]
                session["client_reference_id"] = f"tol2a_{buyer}_{project['_id']}"
            event = {"type": "checkout.session.completed", "data": {"object": {"id": session["id"]}}}
            db = Mock()
            db.find_one.return_value = None
            db.insert_one.return_value = SimpleNamespace(inserted_id=ObjectId())
            with (
                self.subTest(case=case),
                patch.object(orders, "_retrieve_checkout_session", return_value=session),
                patch.object(orders, "_get_user_by_email", return_value=user),
                patch.object(orders, "_get_orders_collection", return_value=db),
                patch.object(orders, "validate_paid_addon_purchase_target", return_value=project) as authorize,
            ):
                if case == "forbidden":
                    authorize.side_effect = ValueError("Project belongs to another buyer.")
                first = orders.upsert_order_from_stripe_event(event)
                stored = db.insert_one.call_args.args[0]
                self.assertEqual(stored["billing_plan"], "yearly")
                self.assertEqual(stored["addon_code"], "extra_admin_seat_yearly")
                self.assertEqual(stored["amount_total_cents"], 19050)
                self.assertEqual(stored["catalog_amount_cents"], 19000)
                self.assertEqual(stored["stripe_subscription_id"], "sub_example")
                self.assertEqual(stored["paid_addon_verified"], linked)
                if linked:
                    authorize.assert_called_once_with(
                        user=user, project_id=str(project["_id"]), addon_code="extra_admin_seat_yearly"
                    )
                    self.assertEqual(stored["project_id"], project["_id"])
                else:
                    if case == "forbidden":
                        authorize.assert_called_once()
                    else:
                        authorize.assert_not_called()
                    self.assertNotIn("project_id", stored)
                    self.assertEqual(stored["fulfillment_status"], orders.FULFILLMENT_ESCALATED)
                db.find_one.return_value = {**stored, "_id": db.insert_one.return_value.inserted_id}
                second = orders.upsert_order_from_stripe_event(event)
                self.assertTrue(second["existing"])
                self.assertEqual(first["order_id"], second["order_id"])
                db.insert_one.assert_called_once()
