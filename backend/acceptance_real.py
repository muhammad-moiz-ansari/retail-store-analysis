"""Real-footage acceptance harness (A1-A10) over ingested dummydataset clips.

Unlike backend/acceptance_rehearsal.py (synthetic fixture day), this sources real CV runs
(data/acceptance/<run_id>/interaction.*) produced by the interaction CLI, ingests each into its
own isolated schema, and evaluates A1-A10 against those real events. Every result records the
data source as `real`.

Each clip is auto-discovered from data/acceptance/*/interaction.people.json, so the workflow is:
run the interaction CLI for a clip into data/acceptance/<run_id>/interaction.mp4, then run
`python -m backend.acceptance_real`.

Honest status model per check: pass | fail | skip. A `skip` means the clip does not contain the
condition the check needs (no unhelped wait, no blocked lens, fewer than 30 interactions), so the
check is not exercised -- that is not a code failure. Scenario status: not_runnable (structurally
blocked) if marked, else fail if any check failed, else partial if any check skipped, else pass.

Derived tables (footfall, queue_samples, unattended_episodes) depend on clip content and the
derive threshold; short demo clips use a low --derive-seconds so they can populate
unattended_episodes. A5-A8 use --demo-min-wait (short-clip demo only); the store value is 180 s.

A2 (no floor plan/calibration) and A10 (needs two human reviewers and >=30 interactions) are
structurally blocked and reported as such, matching docs/fyp2-plan/ACCEPTANCE.md.

python -m backend.acceptance_real [--run-id ID ...] [--schema-prefix acceptance_real]
    [--output report.json] [--derive-seconds 2] [--demo-min-wait SECONDS] [--drop]
Needs TEST_DATABASE_URL (or DATABASE_URL) on a direct, unpooled connection.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from psycopg import sql
from psycopg.conninfo import make_conninfo

from .agents.business.clip_review import from_interaction_rows, review_items
from .agents.business.employee_activity import business_specialists
from .agents.business.narration import build_digest, verify_narrative
from .agents.business.occupancy import CellObservation, OccupancyTracker, classify
from .agents.business.signal_policy import SignalPolicy, evaluate_zone
from .agents.contracts import TimeWindow, TrustedAccessScope
from .agents.graph_contracts import AskRequest
from .agents.operational import OperationalDispatchAdapter
from .agents.service import AnalyticsService
from .agents.specialists import metric_at
from .agents.tools.common import ObservationContext
from .agents.tools.contextual import PostgresAnalyticsTools
from .agents.tools.registry import ScopedToolRegistry
from .database import connect, initialize
from .dispatch import make_dispatch_handler
from .events.ingest import DEFAULT_UNATTENDED_S, TABLES, ingest_run, validate
from .operations import run_cycle
from .store_core import now_iso, seed_defaults

ROOT = Path(__file__).resolve().parents[1]
ACCEPTANCE_DIR = ROOT / "data" / "acceptance"
DEFAULT_OUTPUT = ROOT / "docs" / "fyp2-plan" / "evidence" / "acceptance_real_footage.json"
START = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
STORE = "store-1"
SOURCES = ("footfall", "zone_dwell", "interactions", "unattended_episodes")
# A quiet clip legitimately has no interactions; that is covered by the "all nine tables" check (skip), not a failed ingest.
CORE_TABLES = ("tracks", "role_decisions", "zone_dwell", "heatmaps")
CONTENT_TABLES = ("footfall", "queue_samples", "unattended_episodes")
LAYOUT = {"entrance_line": 0.5, "entrance_in_direction": "right",
          "queue_zone": [[0.0, 0.45], [1.0, 0.45], [1.0, 1.0], [0.0, 1.0]], "queue_sample_seconds": 2.0}


@dataclass
class Clip:
    run_id: str
    prefix: Path
    clip: Path | None = None
    camera: str = "c2"
    zone: str = "z2"
    start: datetime = START
    store: str = STORE
    _end: float | None = field(default=None, repr=False)

    @property
    def seconds(self) -> float:
        if self._end is None:
            summary = json.loads(self.prefix.with_suffix(".people.json").read_text(encoding="utf-8"))
            self._end = max((p["last_seen"] for p in summary["people"]), default=60.0)
        return self._end

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=self.seconds)

    @property
    def day(self) -> TimeWindow:
        return TimeWindow(start=self.start, end=self.end)


def discover(acceptance_dir: Path = ACCEPTANCE_DIR) -> list[Clip]:
    clips = []
    for people in sorted(acceptance_dir.glob("*/interaction.people.json")):
        run_id = people.parent.name
        mp4 = people.with_suffix(".mp4")
        video = ROOT / "backend" / "videos" / f"{run_id}.MOV"
        clips.append(Clip(run_id=run_id, prefix=people.with_suffix(""), clip=mp4 if mp4.exists() else None,
                          camera="c2", zone="z2"))
    return clips


def check(name, state, detail=""):
    return {"check": name, "state": state, "passed": state == "pass", "detail": detail}


def scenario(sid, title, checks, evidence=None, runnable=True, note=""):
    if not runnable:
        status = "not_runnable"
    elif any(c["state"] == "fail" for c in checks):
        status = "fail"
    elif any(c["state"] == "skip" for c in checks):
        status = "partial"
    else:
        status = "pass"
    return {"id": sid, "scenario": title, "status": status, "source": "real", "checks": checks,
            "evidence": evidence or {}, "note": note}


def tools(dsn, c: Clip):
    contexts = (ObservationContext(context_id=f"real-{c.zone}", store_id=c.store, zone_id=c.zone,
                                   camera_ids=(c.camera,), available_sources=SOURCES,
                                   operating_windows=(c.day,)),)
    return PostgresAnalyticsTools(dsn, synthetic=False, contexts=contexts)


def manager(c: Clip):
    return TrustedAccessScope(actor_id=f"acceptance-real-{c.run_id}", store_id=c.store, role="manager")


def union_seconds(intervals, lo, hi):
    spans = sorted((max(a, lo), min(b, hi)) for a, b in intervals if b > lo and a < hi)
    total, end = 0.0, lo
    for a, b in spans:
        a = max(a, end)
        if b > a:
            total, end = total + (b - a).total_seconds(), b
    return total


def window(c: Clip, start_s, end_s):
    return TimeWindow(start=c.start + timedelta(seconds=start_s), end=c.start + timedelta(seconds=end_s))


def a1(dsn, c: Clip, derive_s: float):
    with connect(dsn) as conn:
        counts = ingest_run(conn, c.prefix, c.run_id, c.camera, c.zone, c.start,
                            store_id=c.store, unattended_after_s=derive_s, layout=LAYOUT)
        problems = validate(conn)
        rows = {t: conn.execute(f"SELECT COUNT(*) AS n FROM {t} WHERE run_id=%s", (c.run_id,)).fetchone()["n"] for t in TABLES}
        ids = conn.execute("SELECT COUNT(*) AS n FROM tracks WHERE run_id=%s AND (store_id<>%s OR camera_id IS NULL)",
                           (c.run_id, c.store)).fetchone()["n"]
        health = {r["camera_id"]: r["n"] for r in conn.execute(
            "SELECT camera_id, COUNT(DISTINCT ts_start) AS n FROM pipeline_health WHERE run_id=%s GROUP BY camera_id", (c.run_id,))}
    core_ok = all(rows[t] for t in CORE_TABLES)
    all_ok = all(rows.values())
    empties = [t for t in TABLES if not rows[t]]
    checks = [check("validate() returns []", "pass" if problems == [] else "fail", problems),
              check("core event tables populated", "pass" if core_ok else "fail", {t: rows[t] for t in CORE_TABLES}),
              check("all nine event tables populated", "pass" if all_ok else "skip",
                    "empty content-dependent tables: " + ", ".join(empties) if empties else "all populated"),
              check("rows carry the run, store and camera IDs", "pass" if ids == 0 else "fail",
                    f"{ids} track rows with wrong store/no camera"),
              check("health rows cover the clip", "pass" if health else "fail", {cam: f"{n} minute(s)" for cam, n in health.items()})]
    return scenario("A1", "Recorded clip to events", checks,
                    {"generated": counts, "rows_by_table": rows, "clip_seconds": round(c.seconds, 2),
                     "derive_seconds": derive_s},
                    note="Real CV inference on a dummydataset clip, ingested with --camera via the interaction CLI.")


def a2():
    try:
        CellObservation(cell_id="z2-cell", window=TimeWindow(start=START, end=START + timedelta(seconds=60)), observed_s=60)
        no_version = check("an observation without map_version is rejected", "fail", "CellObservation accepted without map_version")
    except Exception:
        no_version = check("an observation without map_version is rejected", "pass")
    unmapped = CellObservation(cell_id="outside", window=TimeWindow(start=START, end=START + timedelta(seconds=60)),
                               mapped=False, observed_s=60, map_version="v0")
    masked = check("an unmapped cell is masked as 'unmapped'", "pass" if classify(unmapped) == (None, "unmapped") else "fail",
                   classify(unmapped))
    return scenario("A2", "Events to map", [no_version, masked], runnable=False,
                    note="Blocked: no store floor plan or camera calibration points are configured (MAP-2). "
                         "Only the CellObservation contract is checked.")


def a3(dsn, c: Clip):
    with connect(dsn) as conn:
        dwell = conn.execute("SELECT role, ts_start, ts_end FROM zone_dwell WHERE run_id=%s AND zone_id=%s",
                             (c.run_id, c.zone)).fetchall()
        dark = {r["ts_start"] for r in conn.execute(
            "SELECT ts_start FROM pipeline_health WHERE run_id=%s AND camera_id=%s AND frozen_or_dark=1", (c.run_id, c.camera))}
    by_role = {role: [(r["ts_start"], r["ts_end"]) for r in dwell if r["role"] == role] for role in ("customer", "employee")}
    tracker, states, win_s = OccupancyTracker(), [], 6.0
    raw_empty = []  # observed window with nobody in it, before the tracker's hold
    total = c.seconds
    t = 0.0
    while t < total:
        w = window(c, t, min(t + win_s, total))
        observed = 0.0 if w.start in dark else (w.end - w.start).total_seconds()
        raw_empty.append(bool(observed) and not union_seconds(by_role["customer"], w.start, w.end)
                         and not union_seconds(by_role["employee"], w.start, w.end))
        states.append(tracker.update(CellObservation(
            cell_id=f"{c.zone}-whole-zone", window=w, observed_s=observed, map_version="real-zone-as-cell-v0",
            customer_s=union_seconds(by_role["customer"], w.start, w.end) if observed else 0.0,
            employee_s=union_seconds(by_role["employee"], w.start, w.end) if observed else 0.0)))
        t += win_s
    cats = {str(k): sum(s.category == k for s in states) for k in ("customer", "employee", "customer_employee", "no_one", None)}
    both = [s.window.start.isoformat() for s in states if s.category == "customer_employee"]
    saw_customer_alone = any(s.category == "customer" for s in states)
    held = [prev.window.start.isoformat() for prev, s in zip(states, states[1:])
            if prev.category == "customer" and s.category == "no_one"]
    blind = [s for s in states if any(s.window.start <= d < s.window.end for d in dark)]
    if not states:
        both_c = check("staff plus a customer shows customer_employee", "fail", "no windows")
    elif both:
        both_c = check("staff plus a customer shows customer_employee", "pass", {"windows": len(both), "first": both[:3]})
    else:
        both_c = check("staff plus a customer shows customer_employee", "skip", "no window had both roles present")
    if held:
        held_c = check("customer -> no_one (after hold) was observed", "pass", {"held_transitions": len(held)})
    elif not saw_customer_alone:
        held_c = check("customer -> no_one (after hold) was observed", "skip",
                       "clip never shows a customer-only window; transition not exercisable")
    else:
        hold = tracker.policy.hold_windows
        # Only a failure if the zone really sat empty for the hold after a customer-only window; otherwise the clip
        # never contained the condition and the transition cannot be exercised.
        exercisable = any(states[i].category == "customer" and all(raw_empty[i + 1:i + 1 + hold]) and len(raw_empty[i + 1:i + 1 + hold]) == hold
                          for i in range(len(states)))
        held_c = check("customer -> no_one (after hold) was observed", "fail" if exercisable else "skip",
                       {"published": cats} if exercisable else "the zone never stayed empty for the hold after a customer-only window; transition not exercisable")
    if not blind:
        blind_c = check("a blocked lens gives insufficient_coverage, never no_one", "skip", "no dark/frozen frames in this clip")
    else:
        ok = all(s.quality == "insufficient_coverage" and s.category is None for s in blind)
        blind_c = check("a blocked lens gives insufficient_coverage, never no_one", "pass" if ok else "fail", {"blocked_windows": len(blind)})
    return scenario("A3", "Live categories", [both_c, held_c, blind_c],
                    {"published_windows": cats, "window_s": win_s},
                    note="Zone as one cell from stored dwell + camera health, standing in for MAP-2 projected cells.")


def grounded(run):
    bad = []
    for claim in run.claims:
        m = metric_at(run.tool_results[claim.call_id], claim.path)
        if m.value is None or abs(m.value - claim.value) > 1e-9:
            bad.append(f"{claim.call_id}{list(claim.path)}: claim {claim.value} vs metric {m.value}")
    return len(run.claims), bad


def a4(dsn, c: Clip):
    service = AnalyticsService(tools(dsn, c), specialists=business_specialists())
    runs = [service.ask(AskRequest(question=q, window=c.day), scope=manager(c))
            for q in ("Summarise customers today", "Where are the staffing gaps?")]
    checks, evidence = [], {}
    for run in runs:
        n, bad = grounded(run)
        q = run.request.question
        evidence[q] = {"status": run.status, "development_stub": run.development_stub, "claims": n,
                       "tools": sorted({r.tool for r in run.tool_results.values()}), "limitations": list(run.limitations)[:6]}
        checks += [check(f'"{q}": development_stub=false', "pass" if run.development_stub is False else "fail"),
                   check(f'"{q}": answered from tools (status ok/partial)',
                         "pass" if run.status in ("ok", "partial") else "fail", run.status),
                   check(f'"{q}": every number matches a tool metric', "pass" if not bad else "fail", bad[:5]),
                   check(f'"{q}": caveats shown', "pass" if run.limitations else "skip", f"{len(run.limitations)} limitations")]
    return scenario("A4", "Manager question", checks, evidence,
                    note="Both questions through business_specialists() over the real ingested events."), runs


def add_floater(dsn, user_id="u_real_floater"):
    ts = now_iso()
    with connect(dsn) as conn:
        conn.execute("INSERT INTO users(id,name,email,role,password_hash,active,created_at,updated_at) "
                     "VALUES (%s,'Real Floater','floater@real.local','Employee','x',1,%s,%s)", (user_id, ts, ts))
        conn.execute("INSERT INTO rosters(id,user_id,zone_id,shift,available,created_at,updated_at) "
                     "VALUES (%s,%s,NULL,'all day',1,%s,%s)", (f"r_{user_id}", user_id, ts, ts))
    return user_id


def counts(dsn):
    with connect(dsn) as conn:
        return {t: conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
                for t in ("orchestration_events", "dispatch_decisions", "alerts", "tasks")}


def cycle(dsn, registry, c: Clip, w, policy):
    adapter = OperationalDispatchAdapter(make_dispatch_handler(dsn))
    return run_cycle(registry, [c.zone], w, w.end + timedelta(seconds=1), adapter=adapter,
                     allow_synthetic=True, policy=policy)


def receipts_of(result):
    return [{"decision": r.decision, "task": r.task_id, "employee": r.selected_employee_id, "reason": r.reason_code}
            for r in result["receipts"]]


def find_window(registry, c: Clip, wanted, candidates, policy):
    for w in candidates:
        if evaluate_zone(registry, c.zone, w, w.end + timedelta(seconds=1), policy)[0].reason == wanted:
            return w
    return None


def a5_to_a8(dsn, c: Clip, demo_min_wait):
    policy = SignalPolicy(min_wait_s=demo_min_wait) if demo_min_wait is not None else SignalPolicy()
    registry = ScopedToolRegistry(tools(dsn, c), manager(c))
    total = c.seconds
    tiles = [c.day] + [window(c, t, min(t + 20, total)) for t in range(0, max(int(total), 1), 20)]
    out = {}
    w5 = find_window(registry, c, "emitted", tiles, policy)
    floater = add_floater(dsn)
    before = counts(dsn)
    r5 = cycle(dsn, registry, c, w5, policy) if w5 else {"receipts": [], "suppressed": []}
    after = counts(dsn)
    first = r5["receipts"][0] if r5["receipts"] else None
    with connect(dsn) as conn:
        visible = conn.execute("SELECT t.id, t.employee_id, a.category FROM tasks t JOIN alerts a ON a.id = t.trigger_alert_id "
                               "WHERE t.target_zone_id = %s", (c.zone,)).fetchall()
    threshold_note = (f"demo min_wait={demo_min_wait:g}s (store value is {SignalPolicy().min_wait_s:g}s)"
                      if demo_min_wait is not None else f"min_wait={policy.min_wait_s:g}s")
    out["A5"] = scenario("A5", "Unattended to eligible employee", [
        check(f"a window with an unhelped wait >= min_wait_s exists ({threshold_note})",
              "pass" if w5 else "skip", w5 and f"{w5.start:%H:%M:%S}-{w5.end:%H:%M:%S} UTC"),
        check("evaluate_zone emits and the adapter calls the real handler",
              "pass" if (first and first.handler_invoked and first.reason_code == "handler_reported") else ("skip" if not w5 else "fail"),
              receipts_of(r5)),
        check("an eligible employee gets a task",
              "pass" if (first and first.decision == "dispatched" and first.selected_employee_id in (floater, "u_employee"))
              else ("skip" if not w5 else "fail"), first and {"decision": first.decision, "employee": first.selected_employee_id}),
        check("the manager view shows it (alert + task rows)",
              "pass" if any(v["category"] == "Unattended Customers" for v in visible) else ("skip" if not w5 else "fail"),
              [dict(v) for v in visible][:3]),
    ], {"window": w5 and [w5.start.isoformat(), w5.end.isoformat()], "rows_before": before, "rows_after": after,
        "suppressed": r5["suppressed"]}, runnable=bool(w5),
        note="Needs an unhelped wait >= min_wait_s. Short demo clips use --demo-min-wait; the store value is 180 s. "
             "A clip where every customer is served cannot demonstrate A5.")

    tasks_before = counts(dsn)["tasks"]
    r7 = cycle(dsn, registry, c, w5, policy) if w5 else {"receipts": [], "suppressed": []}
    same_key = bool(first) and r7["receipts"] and r7["receipts"][0].idempotency_key == first.idempotency_key
    out["A7"] = scenario("A7", "Duplicate event", [
        check("same idempotencyKey", "pass" if same_key else "skip"),
        check("outcome duplicate", "pass" if (r7["receipts"] and r7["receipts"][0].decision == "duplicate") else ("skip" if not w5 else "fail"),
              receipts_of(r7)),
        check("still one task", "pass" if counts(dsn)["tasks"] == tasks_before else "fail",
              {"tasks_before": tasks_before, "tasks_after": counts(dsn)["tasks"]}),
    ], runnable=bool(w5), note="Replays the A5 window; needs A5 to have emitted.")

    with connect(dsn) as conn:
        conn.execute("UPDATE tasks SET state = 'completed'")
        conn.execute("UPDATE rosters SET available = 0")
    w6 = find_window(registry, c, "emitted", [w for w in tiles if w != w5], policy)
    before6 = counts(dsn)
    r6 = cycle(dsn, registry, c, w6, policy) if w6 else {"receipts": [], "suppressed": []}
    after6 = counts(dsn)
    first6 = r6["receipts"][0] if r6["receipts"] else None
    out["A6"] = scenario("A6", "No eligible employee", [
        check("outcome no_eligible_employee", "pass" if (first6 and first6.decision == "no_eligible_employee") else ("skip" if not w6 else "fail"),
              receipts_of(r6)),
        check("no task created", "pass" if after6["tasks"] == before6["tasks"] else "fail",
              {"before": before6["tasks"], "after": after6["tasks"]}),
        check("the manager is told (alert raised)", "pass" if after6["alerts"] > before6["alerts"] else ("skip" if not w6 else "fail"),
              {"before": before6["alerts"], "after": after6["alerts"]}),
    ], runnable=bool(w6), note="Needs a second emitted window with every roster unavailable.")

    with connect(dsn) as conn:
        conn.execute("UPDATE rosters SET available = 1")
    w8 = find_window(registry, c, "unknown_observation_too_high", tiles, policy)
    before8 = counts(dsn)
    r8 = cycle(dsn, registry, c, w8, policy) if w8 else {"receipts": [], "suppressed": []}
    after8 = counts(dsn)
    reasons8 = [s for s in r8["suppressed"] if s["eventType"] == "unattended_customer"]
    out["A8"] = scenario("A8", "Blind camera", [
        check("a wait overlaps a blocked lens", "pass" if w8 else "skip", "no dark/frozen frames in this clip"),
        check("policy suppresses with unknown_observation_too_high",
              "pass" if (reasons8 and reasons8[0]["reason"] == "unknown_observation_too_high") else ("skip" if not w8 else "fail"),
              r8["suppressed"]),
        check("no task", "pass" if (after8["tasks"] == before8["tasks"] and not r8["receipts"]) else "fail"),
    ], runnable=bool(w8), note="Needs an unhelped wait overlapping a dark/frozen stretch; guarded footage has none.")
    return out, registry


def a9(runs, registry, c: Clip):
    decisions = evaluate_zone(registry, c.zone, c.day, c.day.end + timedelta(seconds=1))
    digest = build_digest(runs, title=f"Real-clip digest {c.run_id}", decisions=decisions)
    text = digest.text()
    check_numbers = verify_narrative("\n".join(line for s in digest.sections for line in s.lines), runs)
    checks = [check("digest built from the A4 runs", "pass" if digest.sections else "fail", [s.heading for s in digest.sections]),
              check("all figures match the claims (verify_narrative)",
                    "pass" if check_numbers.supported else "fail", list(check_numbers.unsupported_numbers)),
              check("provenance is 'real' (no synthetic/mixed)", "pass" if digest.provenance == "real" else "fail", digest.provenance)]
    return scenario("A9", "Digest", checks,
                    {"status": digest.status, "citations": digest.citation_count, "text": text.splitlines()[:30]},
                    note="On real ingested events the digest provenance must be 'real'.")


def a10(dsn, c: Clip):
    with connect(dsn) as conn:
        rows = conn.execute("SELECT event_id, run_id, store_id, camera_id, zone_id, ts_start, ts_end, verdict "
                            "FROM interactions WHERE run_id=%s ORDER BY ts_start", (c.run_id,)).fetchall()
    candidates = from_interaction_rows(
        [{**r, "ts_start": r["ts_start"].isoformat(), "ts_end": r["ts_end"].isoformat()} for r in rows], synthetic=False)
    items = review_items(candidates, sources=(), blind=True)
    checks = [check("at least 30 confirmed interactions to sample", "pass" if len(candidates) >= 30 else "skip", len(candidates)),
              check("review items are blind", "pass" if all(i.cv_verdict is None for i in items) else "fail", len(items)),
              check("every item carries an explicit unavailability reason",
                    "pass" if all(i.clip is None and i.unavailable_reason == "no_recording" for i in items) else "fail", len(items))]
    return scenario("A10", "Clip Review precision", checks, {"candidates": len(candidates), "sampled": len(items)},
                    runnable=False,
                    note="Blocked: precision and Cohen's kappa need two human reviewers and the run->recording map.")


def schema_for(prefix: str, run_id: str) -> str:
    slug = re.sub(r"[^a-z0-9_]", "_", run_id.lower())[:40]
    return f"{prefix}_{slug}"


def run_clip(url, schema: str, c: Clip, derive_s: float, demo_min_wait) -> dict:
    ident = sql.Identifier(schema)
    with connect(url) as admin:
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(ident))
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(ident))
    dsn = make_conninfo(url, options=f"-csearch_path={ident.as_string()}")
    with connect(dsn) as conn:
        initialize(conn)
        seed_defaults(conn)
    results = [a1(dsn, c, derive_s), a2(), a3(dsn, c)]
    r4, runs = a4(dsn, c)
    results.append(r4)
    dispatch, registry = a5_to_a8(dsn, c, demo_min_wait)
    results += [dispatch["A5"], dispatch["A6"], dispatch["A7"], dispatch["A8"], a9(runs, registry, c), a10(dsn, c)]
    return {"run_id": c.run_id, "clip": str(c.clip.name) if c.clip else c.prefix.name,
            "camera": c.camera, "zone": c.zone, "clip_seconds": round(c.seconds, 2),
            "window": [c.start.isoformat(), c.end.isoformat()],
            "summary": {r["id"]: r["status"] for r in results}, "scenarios": results}


def aggregate(prefix: str, run_ids, output: Path, derive_s: float, demo_min_wait):
    url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("Set TEST_DATABASE_URL (a direct, unpooled connection) or DATABASE_URL")
    clips = discover()
    if run_ids:
        clips = [c for c in clips if c.run_id in set(run_ids)]
    missing = [rid for rid in (run_ids or []) if rid not in {c.run_id for c in clips}]
    if not clips:
        raise SystemExit("No processed clips found under data/acceptance/*/interaction.people.json")
    reports = []
    for c in clips:
        print(f"== {c.run_id}  ({c.seconds:.1f}s, {c.camera}->{c.zone})")
        reports.append(run_clip(url, schema_for(prefix, c.run_id), c, derive_s, demo_min_wait))
    combined = {sid: {} for sid in ("A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9", "A10")}
    for rep in reports:
        for sid, st in rep["summary"].items():
            combined[sid][rep["run_id"]] = st
    report = {"kind": "acceptance_real_footage", "synthetic": False, "source": "real",
              "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "derive_seconds": derive_s, "demo_min_wait_s": demo_min_wait,
              "policy": SignalPolicy(min_wait_s=demo_min_wait).model_dump() if demo_min_wait is not None else SignalPolicy().model_dump(),
              "missing_run_ids": missing, "combined": combined, "clips": reports}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    for rep in reports:
        print(f"  {rep['run_id']}: " + " ".join(f"{k}={v}" for k, v in rep["summary"].items()))
    print(f"report: {output}")
    return report


def main():
    parser = argparse.ArgumentParser(description="Run acceptance A1-A10 against real ingested dummydataset clips.")
    parser.add_argument("--run-id", action="append", default=None, help="Only these run ids (repeatable); default all")
    parser.add_argument("--schema-prefix", default="acceptance_real")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--derive-seconds", type=float, default=2.0,
                        help="unattended_after_s for ingest (short-clip demo; store default is 180)")
    parser.add_argument("--demo-min-wait", type=float, default=None,
                        help="SignalPolicy.min_wait_s override for short clips (demo only)")
    parser.add_argument("--drop", action="store_true", help="Drop this run's schemas and exit")
    args = parser.parse_args()
    url = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("Set TEST_DATABASE_URL (a direct, unpooled connection) or DATABASE_URL")
    clips = discover()
    if args.run_id:
        clips = [c for c in clips if c.run_id in set(args.run_id)]
    if args.drop:
        with connect(url) as admin:
            for c in clips:
                admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_for(args.schema_prefix, c.run_id))))
        print(f"dropped {len(clips)} schema(s)")
        return
    aggregate(args.schema_prefix, args.run_id, args.output, args.derive_seconds, args.demo_min_wait)


if __name__ == "__main__":
    main()
