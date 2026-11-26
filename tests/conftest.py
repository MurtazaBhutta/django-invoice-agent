import pytest
from django.conf import settings

from invoices.evaluation import load_cases, load_world
from invoices.extraction import FixtureExtractor
from invoices.models import InboundEmail

ON_POSTGRES = settings.DATABASES["default"]["ENGINE"].endswith("postgresql")


def pytest_collection_modifyitems(config, items):
    if ON_POSTGRES:
        return
    skip = pytest.mark.skip(reason="needs PostgreSQL: set DATABASE_URL (see README)")
    for item in items:
        if "postgres" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def world(db):
    """The synthetic tenant from evals/world.json. Returns (tenant, api_key)."""
    return load_world()


@pytest.fixture
def tenant(world):
    return world[0]


@pytest.fixture
def extractor():
    return FixtureExtractor()


@pytest.fixture(scope="session")
def cases():
    return {case["id"]: case for case in load_cases()}


@pytest.fixture
def make_email(tenant, cases):
    """Create the InboundEmail for a labelled case, optionally under a different message id."""

    def _make(case_id: str, message_id: str | None = None, for_tenant=None) -> InboundEmail:
        fields = dict(cases[case_id]["email"])
        if message_id:
            fields["message_id"] = message_id
        return InboundEmail.objects.create(tenant=for_tenant or tenant, **fields)

    return _make
