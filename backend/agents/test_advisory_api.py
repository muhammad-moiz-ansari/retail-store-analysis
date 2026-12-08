"""The store digest, through the same manager access as the dashboard."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from .advisory_api import router
from .test_dashboard import setup  # noqa: F401  (fixture)
from .test_read_tools import database, event, fingerprint, put  # noqa: F401  (fixtures and helpers)


@pytest.fixture
def advisory(setup):  # noqa: F811
    _, headers, _, dsn, *_ = setup
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), headers, dsn


def test_digest_is_built_from_grounded_runs_and_names_the_blind_interval(advisory):
    client, headers, dsn = advisory
    put(dsn, 'interactions', [event('i1', 10, 30, employee_track_id=1, customer_track_id=2, duration_s=20, verdict='interaction')])
    put(dsn, 'zone_dwell', [event('d1', 0, 300, role='employee', track_id=1, dwell_s=300)])
    put(dsn, 'pipeline_health', [event('dark', 120, 180, fps=10, id_churn=0, frozen_or_dark=1)])
    before = fingerprint(dsn, ('tasks', 'alerts', 'orchestration_events'))
    response = client.get('/agents/digest', headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert data['provenance'] == 'synthetic' and data['sections'] and data['citation_count'] > 0
    assert 'NOTE: built from synthetic data' in data['text']
    assert any('09:02-09:03 UTC' in caveat for caveat in data['caveats'])  # A9: the caveat says when the camera was blind
    assert fingerprint(dsn, ('tasks', 'alerts', 'orchestration_events')) == before  # evaluating the policy dispatches nothing
