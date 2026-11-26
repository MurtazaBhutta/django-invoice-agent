"""HTTP surface: auth, webhook idempotency, tenant isolation and the review endpoints."""

import pytest
from rest_framework.test import APIClient

from invoices.evaluation import load_world
from invoices.models import CostLine, Tenant


@pytest.fixture
def api(world):
    _, key = world
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Api-Key {key}")
    return client


@pytest.fixture
def submit(api, cases, django_capture_on_commit_callbacks):
    def _submit(case_id: str, client=None):
        with django_capture_on_commit_callbacks(execute=True):
            response = (client or api).post(
                "/api/v1/inbound-emails/", cases[case_id]["email"], format="json"
            )
        return response

    return _submit


def test_requests_without_a_key_are_rejected(db):
    assert APIClient().get("/api/v1/escalations/").status_code == 401


def test_a_wrong_key_is_rejected(world):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Api-Key not-a-real-key")
    assert client.get("/api/v1/escalations/").status_code == 401


def test_webhook_accepts_processes_and_reports(api, submit):
    response = submit("01-po-match")
    assert response.status_code == 202
    assert response.json()["created"] is True

    detail = api.get(f"/api/v1/inbound-emails/{response.json()['id']}/").json()
    assert detail["status"] == "posted"
    assert detail["invoice"]["job"] == "J-1001"
    assert [e["step"] for e in detail["events"]] == ["claim", "extract", "decide", "post"]


def test_webhook_retry_is_idempotent(submit):
    submit("01-po-match")
    retry = submit("01-po-match")

    assert retry.status_code == 200
    assert retry.json()["created"] is False
    assert retry.json()["status"] == "posted"
    assert CostLine.objects.count() == 1


def test_escalation_queue_and_resolve(api, submit):
    submit("05-no-reference")
    queue = api.get("/api/v1/escalations/?status=open").json()["results"]
    assert len(queue) == 1
    item = queue[0]
    assert item["reason"] == "no_strong_reference"
    assert item["candidate_jobs"] == ["J-1003"]

    resolved = api.post(
        f"/api/v1/escalations/{item['id']}/resolve/",
        {"job_reference": "J-1003", "reviewer": "sam"},
        format="json",
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["invoice"]["job"] == "J-1003"


def test_unsafe_resolution_is_a_409_with_the_reason(api, submit):
    submit("05-no-reference")
    item = api.get("/api/v1/escalations/").json()["results"][0]

    response = api.post(
        f"/api/v1/escalations/{item['id']}/resolve/",
        {"job_reference": "J-1002", "reviewer": "sam"},
        format="json",
    )
    assert response.status_code == 409
    assert "assigned to Apex" in response.json()["detail"]


def test_tenants_cannot_see_each_other(api, submit, world):
    submit("05-no-reference")
    Tenant.objects.filter(slug="northfield").update(slug="northfield-a")
    _, other_key = load_world()  # a second, identical tenant
    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION=f"Api-Key {other_key}")

    assert other.get("/api/v1/escalations/").json()["results"] == []
    assert other.get("/api/v1/inbound-emails/").json()["results"] == []
    escalation_id = api.get("/api/v1/escalations/").json()["results"][0]["id"]
    assert other.get(f"/api/v1/escalations/{escalation_id}/").status_code == 404
    assert (
        other.post(
            f"/api/v1/escalations/{escalation_id}/resolve/",
            {"job_reference": "J-1003", "reviewer": "mallory"},
            format="json",
        ).status_code
        == 404
    )


def test_same_message_id_in_two_tenants_is_two_emails(api, submit, world):
    submit("01-po-match")
    Tenant.objects.filter(slug="northfield").update(slug="northfield-a")
    _, other_key = load_world()
    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION=f"Api-Key {other_key}")

    response = submit("01-po-match", client=other)
    assert response.status_code == 202
    detail = other.get(f"/api/v1/inbound-emails/{response.json()['id']}/").json()
    assert detail["status"] == "posted"
    assert CostLine.objects.count() == 2


def test_openapi_schema_is_served(db):
    response = APIClient().get("/api/schema/")
    assert response.status_code == 200
    assert b"/api/v1/escalations/{id}/resolve/" in response.content
