import unittest
from unittest.mock import patch

from app.services import project_membership_service
from app.services import project_entitlement_service


class InternalAccountServiceSafetyTests(unittest.TestCase):
    def test_ensure_project_owner_membership_delegates_with_billing_owner(self):
        project = {
            "_id": "000000000000000000000101",
            "owner_user_id": "000000000000000000000102",
            "owner_email": "billing-owner@example.com",
        }
        with patch.object(
            project_membership_service,
            "ensure_project_member",
            return_value={"ok": True},
        ) as ensure_mock:
            result = project_membership_service.ensure_project_owner_membership(project)
        self.assertEqual(result, {"ok": True})
        ensure_mock.assert_called_once()
        kwargs = ensure_mock.call_args.kwargs
        self.assertEqual(kwargs["project_id"], "000000000000000000000101")
        self.assertEqual(kwargs["user_id"], "000000000000000000000102")
        self.assertEqual(kwargs["email"], "billing-owner@example.com")
        self.assertEqual(kwargs["member_role"], "billing_owner")
        self.assertEqual(kwargs["status"], "active")

    def test_project_entitlement_id_candidates_include_string_and_objectid_forms(self):
        candidates = project_entitlement_service._project_id_candidates("000000000000000000000101")
        self.assertIn("000000000000000000000101", candidates)
        self.assertTrue(any(type(item).__name__ == "ObjectId" for item in candidates))

    def test_user_id_candidates_include_string_and_objectid(self):
        candidates = project_entitlement_service._user_id_candidates("000000000000000000000102")
        self.assertIn("000000000000000000000102", candidates)
        self.assertTrue(any(type(item).__name__ == "ObjectId" for item in candidates))


if __name__ == "__main__":
    unittest.main()
