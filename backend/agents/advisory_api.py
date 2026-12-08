"""The store digest over the manager's dashboard selection. Read-only; nothing here dispatches or edits a roster."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Response

from .business.employee_activity import business_specialists
from .business.narration import build_digest
from .business.signal_policy import evaluate_zone
from .dashboard_api import access
from .graph import run_analytics
from .graph_contracts import AskRequest
from .tools.contextual import PostgresAnalyticsTools
from .tools.registry import ScopedToolRegistry

router = APIRouter(prefix="/agents", tags=["analytics agents"])
DIGEST_QUESTIONS = ("Summarise customers today", "Where are the staffing gaps?")  # the two A4 acceptance questions


def _registry(config, membership):
    tools = PostgresAnalyticsTools(synthetic=config.synthetic, contexts=config.contexts,
                                   verified_unattended_runs=config.verified_unattended_runs)
    return ScopedToolRegistry(tools, membership.scope())


@router.get("/digest")
def store_digest(response: Response, authorized=Depends(access)):
    """The store digest for the selected window: the two standard questions through the business agents, plus the
    signal policy's decisions per zone (evaluated only; nothing is dispatched)."""
    config, membership = authorized
    registry, selection = _registry(config, membership), membership.default_request
    runs = [run_analytics(AskRequest(question=question, window=selection.window, filters=selection.filters.event_filters()),
                          registry, specialists=business_specialists()) for question in DIGEST_QUESTIONS]
    now = datetime.now(timezone.utc)
    decisions = tuple(d for zone_id in membership.zone_ids for d in evaluate_zone(registry, zone_id, selection.window, now))
    digest = build_digest(runs, decisions=decisions)
    response.headers["Cache-Control"] = "no-store"
    return {**digest.model_dump(mode="json"), "text": digest.text()}
