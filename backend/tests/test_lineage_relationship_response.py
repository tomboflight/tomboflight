"""The certificate response must retain the two people on each relationship."""
from app.schemas.lineage_certificate import LineageCertificateRelationship
from app.services.lineage_certificate_service import LineageCertificateService


def test_relationship_summary_retains_both_people_without_exposing_notes():
    for edge in (
        {"source_member_id": "first", "target_member_id": "second"},
        {"person_1_id": "first", "person_2_id": "second"},
    ):
        summary = LineageCertificateService._relationship_summary(
            {"_id": "edge", "relationship_type": "step_parent_child", "notes": "private", **edge}
        )
        response = LineageCertificateRelationship.model_validate(summary).model_dump()
        assert response["person_1_id"] == "first"
        assert response["person_2_id"] == "second"
        assert response["relationship_type"] == "step_parent_child"
        assert "notes" not in response


def test_legacy_relationship_response_still_valid():
    response = LineageCertificateRelationship(
        id="edge", person_1_id="first", person_2_id="second"
    )
    assert response.person_1_id == "first"
    assert response.person_2_id == "second"
