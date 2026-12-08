"""Unified local backend entry point for camera and store operations."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import psycopg
from psycopg import IntegrityError
import subprocess
import sys
import time
import uuid
from datetime import datetime
from fractions import Fraction
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from .agents.ask_api import router as ask_router
from .agents.advisory_api import router as advisory_router
from .agents.dashboard_api import router as dashboard_router

from .aisle_relay import build_router
from .camera_service import REPO_ROOT, resolve_video
from .camera_service import app as camera_app
from .database import DatabaseNotConfigured
from .dispatch import create_task_for_employee, handle_event, select_dispatch_employee
from .interaction.uniform_colour import normalise_hex, uniform_config
from .job_limits import MAX_KEPT_JOBS, MAX_RUNNING_JOBS, admit_job  # noqa: F401 (constants re-exported for tests)
from .runtime_secrets import internal_secret, matches
from .store_core import (
    accept_invitation,
    authenticate,
    connect,
    create_invitation,
    get_setting,
    now_iso,
    row_to_dict,
    set_setting,
    settings_snapshot,
)
from .voice_agent import generate_voice_script, integration_status, synthesize_voice

app = FastAPI(title="RetailPulse Backend", version="0.1.0")
app.mount("/camera", camera_app)

# Read-only analytics remain unavailable until explicit server membership/source configuration.
app.include_router(dashboard_router)
app.include_router(ask_router)
app.include_router(advisory_router)

INTERNAL_SECRET = internal_secret("RETAILPULSE_INTERNAL_SECRET", "POS_INTERNAL_SECRET")


def require_internal(x_retailpulse_internal_secret: Annotated[str | None, Header()] = None) -> None:
    if not matches(x_retailpulse_internal_secret, INTERNAL_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized service request")


def actor(
    _: Annotated[None, Depends(require_internal)],
    x_retailpulse_role: Annotated[str | None, Header()] = None,
    x_retailpulse_user_id: Annotated[str | None, Header()] = None,
    x_retailpulse_email: Annotated[str | None, Header()] = None,
) -> dict[str, str | None]:
    return {"role": x_retailpulse_role, "user_id": x_retailpulse_user_id, "email": x_retailpulse_email}


def require_manager(current: Annotated[dict[str, str | None], Depends(actor)]) -> dict[str, str | None]:
    if current.get("role") != "Manager":
        raise HTTPException(status_code=403, detail="Manager role required")
    return current


def require_employee_or_manager(current: Annotated[dict[str, str | None], Depends(actor)]) -> dict[str, str | None]:
    if current.get("role") not in {"Manager", "Employee"}:
        raise HTTPException(status_code=403, detail="Authenticated role required")
    return current


def parse_json(value: str | None) -> Any:
    if not value:
        return {}
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return {}


def store_context(conn) -> dict[str, Any]:
    active_alerts = conn.execute("SELECT count(*) AS total FROM alerts WHERE status = 'active'").fetchone()["total"]
    active_tasks = conn.execute(
        "SELECT count(*) AS total FROM tasks WHERE state IN ('pending', 'delivered', 'acknowledged', 'in_progress')"
    ).fetchone()["total"]
    zones = [row_to_dict(row) for row in conn.execute("SELECT id, name, type, capacity FROM zones ORDER BY name")]
    return {"activeAlerts": active_alerts, "activeTasks": active_tasks, "zones": zones}


OUTPUT_DIR = REPO_ROOT / "backend" / "output"
_jobs: dict[str, dict[str, Any]] = {}

# Aisle relay (two aisle cameras in one split-screen video -> one YOLO pass -> real dispatch); manager-only routes
# under /aisle-relay. A live run takes a CV job slot while it analyses.
app.include_router(build_router(require_manager, connect, _jobs, OUTPUT_DIR))


def run_script(job_id: str, args: list[str], read_result) -> None:
    """Run one CV script to completion, streaming its output into the job log (polled by the page)."""
    job = _jobs[job_id]
    job["status"] = "running"
    try:
        process = subprocess.Popen(
            [sys.executable, "-u", *args],
            cwd=REPO_ROOT,
            env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONPATH": str(REPO_ROOT)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        for line in process.stdout:
            job["logs"].append(line.rstrip())
        if process.wait() != 0:
            raise RuntimeError(job["logs"][-1] if job["logs"] else f"Exited with code {process.returncode}")
        job.update(status="completed", result=read_result())
    except Exception as exc:  # surfaced through the job API, never leaked as a traceback
        job.update(status="failed", error=str(exc))


def start_job(args: list[str], read_result) -> dict[str, str]:
    admit_job(_jobs)  # S8
    job_id = uuid.uuid4().hex
    _jobs[job_id] = {"id": job_id, "status": "queued", "logs": [], "result": None}
    asyncio.get_running_loop().run_in_executor(None, run_script, job_id, args, read_result)
    return {"id": job_id, "status": "queued"}


def int_field(body: dict, key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(body.get(key, default))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{key} must be an integer") from exc
    if not low <= value <= high:
        raise HTTPException(status_code=400, detail=f"{key} must be between {low} and {high}")
    return value


@app.post("/compare-people", dependencies=[Depends(require_manager)])
async def compare_people(body: dict) -> dict[str, str]:
    video1 = resolve_video(body.get("video1"), "video1")
    video2 = resolve_video(body.get("video2"), "video2")
    interval = int_field(body, "frame_interval", 30, 1, 10_000)
    # shortcut: the script always writes one fixed file, so concurrent comparisons overwrite each other; pass an output path if that matters.
    output = OUTPUT_DIR / "people_comparison.json"
    script = str(REPO_ROOT / "backend" / "compare_people.py")
    return start_job([script, str(video1), str(video2), str(interval)], lambda: json.loads(output.read_text(encoding="utf-8")))


@app.post("/interaction/runs", dependencies=[Depends(require_manager)])
async def start_interaction_run(body: dict) -> dict[str, str]:
    video = resolve_video(body.get("video"), "video")
    judge = body.get("judge", "pose")
    if judge not in {"pose", "off"}:
        raise HTTPException(status_code=400, detail="judge must be 'pose' or 'off'")
    every = int_field(body, "every", 1, 1, 100)
    track_every = int_field(body, "track_every", 1, 1, 100)
    output = OUTPUT_DIR / "interaction-runs" / uuid.uuid4().hex / f"{video.stem}.mp4"
    output.parent.mkdir(parents=True, exist_ok=True)
    args = ["-m", "backend.interaction.cli", str(video), "--output", str(output), "--judge", judge,
            "--every", str(every), "--track-every", str(track_every), "--preview"] + event_args(body) + uniform_args(output)
    started = start_job(args, lambda: interaction_result(output, str(video.relative_to(REPO_ROOT))))
    _live_runs[started["id"]] = output  # so the page can watch it being processed and play it back afterwards
    return started


_footfall_runs: dict[str, Any] = {}  # job id -> output video, for playback


@app.post("/footfall/runs", dependencies=[Depends(require_manager)])
async def start_footfall_run(body: dict) -> dict[str, str]:
    """Count directional crossings of a vertical line in a recording and render the annotated clip."""
    video = resolve_video(body.get("video"), "video")
    try:
        line = float(body.get("line", 0.5))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="line must be a number") from exc
    if not 0.05 <= line <= 0.95:
        raise HTTPException(status_code=400, detail="line must be between 0.05 and 0.95 of the frame width")
    direction = body.get("in_direction", "right")
    if direction not in {"left", "right"}:
        raise HTTPException(status_code=400, detail="in_direction must be 'left' or 'right'")
    output = OUTPUT_DIR / "footfall-runs" / uuid.uuid4().hex / "footfall.mp4"
    args = [str(REPO_ROOT / "scripts" / "footfall_overlay.py"), "--video", str(video), "--line", str(line),
            "--in-direction", direction, "--out", str(output),
            "--note", "ILLUSTRATION: line placed by hand. Counts are NOT validated store footfall."]
    started = start_job(args, lambda: {"video": str(video.relative_to(REPO_ROOT)), **json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))})
    _footfall_runs[started["id"]] = output
    return started


@app.get("/footfall/runs/{job_id}/video", dependencies=[Depends(require_manager)])
def footfall_video(job_id: str) -> FileResponse:
    output = _footfall_runs.get(job_id)
    if output is None or not output.exists():
        raise HTTPException(status_code=404, detail="No footfall video for this run")
    return FileResponse(output, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})


@app.get("/footfall/frame", dependencies=[Depends(require_manager)], response_class=FileResponse)
def footfall_frame(video: str, line: float = 0.5):
    """First frame of a project video with the counting line drawn, so the manager can place it."""
    import cv2
    from fastapi.responses import Response

    path = resolve_video(video, "video")
    cap = cv2.VideoCapture(str(path))
    ok, frame = cap.read()
    cap.release()
    if not ok:
        raise HTTPException(status_code=400, detail="Could not read a frame from that video")
    x = int(min(max(line, 0.0), 1.0) * frame.shape[1])
    cv2.line(frame, (x, 0), (x, frame.shape[0]), (255, 255, 255), 3)
    return Response(cv2.imencode(".jpg", frame)[1].tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


def uniform_args(output) -> list[str]:
    """--config for the CLI carrying the manager's uniform colour, if one is set; otherwise CV keeps its default colour."""
    with connect() as conn:
        color = (get_setting(conn, "uniform") or {}).get("color")
    if not color:
        return []
    path = output.parent / "uniform_config.json"
    path.write_text(json.dumps(uniform_config(color)), encoding="utf-8")
    return ["--config", str(path)]


def event_args(body: dict) -> list[str]:
    """--camera for the CLI when the request names a configured camera, so the run lands in the event store."""
    camera = body.get("camera")
    if not camera:
        return []
    with connect() as conn:
        known = conn.execute("SELECT 1 FROM cameras WHERE id = %s AND zone_id IS NOT NULL", (str(camera),)).fetchone()
    if not known:
        raise HTTPException(status_code=400, detail="camera must be a configured camera with a zone")
    return ["--camera", str(camera)]


def interaction_result(output, source: str) -> dict[str, Any]:
    people = json.loads(output.with_suffix(".people.json").read_text(encoding="utf-8"))
    return {
        "playback": web_video(output) is not None,
        "video": source,
        "output": str(output.relative_to(REPO_ROOT)),
        "interactions": json.loads(output.with_suffix(".interactions.json").read_text(encoding="utf-8")),
        "people": people["people"],
    }


def web_video(output):
    """An H.264 copy of the annotated video (<output>.web.mp4) for the page's player, or None when it cannot be made.
    OpenCV writes MPEG-4 Part 2, which browsers do not play."""
    target = output.with_suffix(".web.mp4")
    try:
        import av  # lazy: part of the CV requirements, absent from the API-only image

        with av.open(str(output)) as source, av.open(str(target), "w", options={"movflags": "faststart"}) as copy:
            video = source.streams.video[0]
            rate = Fraction(video.average_rate).limit_denominator(1000)
            stream = copy.add_stream("libx264", rate=rate)
            stream.width, stream.height, stream.pix_fmt = video.width // 2 * 2, video.height // 2 * 2, "yuv420p"
            stream.options = {"crf": "23", "preset": "veryfast"}
            stream.codec_context.time_base = 1 / rate
            for index, frame in enumerate(source.decode(video)):
                frame = frame.reformat(width=stream.width, height=stream.height, format="yuv420p")
                frame.pts, frame.time_base = index, 1 / rate  # one frame per tick, whatever the source container said
                copy.mux(stream.encode(frame))
            copy.mux(stream.encode())
    except Exception:  # playback is a convenience; the run's results must not fail with it
        target.unlink(missing_ok=True)
        return None
    return target


_live_runs: dict[str, Any] = {}  # job id -> output path of a run the page can watch: live DroidCam or a recording


@app.post("/interaction/live", dependencies=[Depends(require_manager)])
async def start_live_run(body: dict) -> dict[str, str]:
    """Live DroidCam feed over Wi-Fi (WSL has no webcams, but reaches the phone's stream)."""
    host = str(body.get("host") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        raise HTTPException(status_code=400, detail="host must be the phone IP or hostname shown in DroidCam")
    port = int_field(body, "port", 4747, 1, 65535)
    judge = body.get("judge", "pose")
    if judge not in {"pose", "off"}:
        raise HTTPException(status_code=400, detail="judge must be 'pose' or 'off'")
    every = int_field(body, "every", 3, 1, 100)
    resolution = body.get("resolution") or ""
    # DroidCam serves the requested size itself (/video?640x480), cutting Wi-Fi traffic and decode time.
    # It has no square sizes, so a square is the centre crop of the 4:3 size with the same height.
    streams = {"": "", "1280x720": "1280x720", "640x480": "640x480", "320x240": "320x240",
               "480x480": "640x480", "240x240": "320x240"}
    if resolution not in streams:
        raise HTTPException(status_code=400, detail=f"resolution must be one of {', '.join(sorted(r for r in streams if r))}")
    square, resolution = resolution in {"480x480", "240x240"}, streams[resolution]
    output = OUTPUT_DIR / "interaction-runs" / f"live-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}" / "live.mp4"
    output.parent.mkdir(parents=True, exist_ok=True)
    source = f"http://{host}:{port}/video" + (f"?{resolution}" if resolution else "")
    args = ["-m", "backend.interaction.cli", "--live", "phone", "--phone-cam", source, "--output", str(output),
            "--judge", judge, "--every", str(every), "--track-every", "1", "--stop-file", str(output.with_suffix(".stop"))] + (["--square"] if square else []) + event_args(body) + uniform_args(output)
    started = start_job(args, lambda: interaction_result(output, source))
    _live_runs[started["id"]] = output
    return started


def live_output(job_id: str):
    if job_id not in _live_runs:
        raise HTTPException(status_code=404, detail="Live run not found")
    return _live_runs[job_id]


@app.post("/interaction/live/{job_id}/stop", dependencies=[Depends(require_manager)])
def stop_live_run(job_id: str) -> dict[str, str]:
    live_output(job_id).with_suffix(".stop").touch()
    return {"id": job_id, "status": "stopping"}


@app.get("/interaction/runs/{job_id}/video", dependencies=[Depends(require_manager)])
def run_video(job_id: str) -> FileResponse:
    """The finished run's annotated video in a browser-playable encoding (supports seeking by range)."""
    video = live_output(job_id).with_suffix(".web.mp4")
    if not video.exists():
        raise HTTPException(status_code=404, detail="No playable video for this run")
    return FileResponse(video, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})


@app.get("/interaction/live/{job_id}/stream", dependencies=[Depends(require_manager)])
async def live_stream(job_id: str) -> StreamingResponse:
    """MJPEG of the run's preview frames; an <img> plays it directly and it ends when the run does."""
    preview = live_output(job_id).with_suffix(".preview.jpg")

    async def frames():
        sent = None
        while _jobs[job_id]["status"] in {"queued", "running"}:
            try:
                stamp = preview.stat().st_mtime_ns
                if stamp != sent:
                    jpeg = preview.read_bytes()
                    sent = stamp
                    yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"
            except FileNotFoundError:  # no frame yet, or replaced mid-read
                pass
            await asyncio.sleep(1 / 30)

    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@app.post("/analyze-frame", dependencies=[Depends(require_manager)])
def analyze_frame(body: dict) -> dict[str, Any]:
    frame = body.get("image_base64")
    if not isinstance(frame, str) or not frame or len(frame) > 20_000_000:
        raise HTTPException(status_code=400, detail="image_base64 is required (max ~15 MB image)")
    from .analyze_frame import analyze  # lazy: ultralytics is heavy; the model then stays loaded in this process

    try:
        return analyze(frame, str(body.get("aisle") or "aisle")[:64])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/jobs/{job_id}", dependencies=[Depends(require_manager)])
def job_status(job_id: str) -> dict[str, Any]:
    if job_id not in _jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    return _jobs[job_id]


@app.get("/health")
def health() -> JSONResponse:
    """Liveness plus a database round trip; the error text stays in the server log, not the response."""
    try:
        with connect() as conn:
            conn.execute("SELECT 1").fetchone()
    except (psycopg.Error, DatabaseNotConfigured):
        logging.getLogger(__name__).exception("health check: database unreachable")
        return JSONResponse({"ok": False, "database": False}, status_code=503)
    return JSONResponse({"ok": True, "database": True})


MIN_PASSWORD_LENGTH = 8  # S6
LOGIN_MAX_FAILURES, LOGIN_WINDOW_S = 5, 15 * 60  # S3, per account
# shortcut: in-memory and per process; move to the database if the backend ever runs more than one worker.
_failed_logins: dict[str, list[float]] = {}


@app.post("/auth/login", dependencies=[Depends(require_internal)])
def login(body: dict) -> dict:
    email = str(body.get("email") or "").strip()
    password = str(body.get("password") or "")
    key = email.lower()
    now = time.monotonic()
    recent = [t for t in _failed_logins.get(key, []) if now - t < LOGIN_WINDOW_S]
    if len(recent) >= LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=429, detail="Too many failed sign-ins for this account; try again in 15 minutes")
    with connect() as conn:
        try:
            user = authenticate(conn, email, password)
        except ValueError as exc:
            _failed_logins[key] = recent + [now]
            raise HTTPException(status_code=401, detail=str(exc)) from None
    _failed_logins.pop(key, None)
    return {"authenticated": True, "user": user}


@app.post("/auth/invitations/accept", dependencies=[Depends(require_internal)])
def signup(body: dict) -> dict:
    token = str(body.get("token") or "").strip()
    name = str(body.get("name") or "").strip()
    password = str(body.get("password") or "")
    if not token or not name or len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail=f"Invite token, name and a {MIN_PASSWORD_LENGTH}+ character password are required")
    with connect() as conn:
        try:
            return {"authenticated": True, "user": accept_invitation(conn, token, name, password)}
        except (IntegrityError, ValueError) as exc:  # type: ignore[name-defined]
            raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get("/settings", dependencies=[Depends(require_manager)])
def get_settings() -> dict:
    with connect() as conn:
        return settings_snapshot(conn)


@app.post("/settings/zones", dependencies=[Depends(require_manager)])
def add_zone(body: dict) -> dict:
    zone_id = uuid.uuid4().hex
    timestamp = now_iso()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO zones(id, name, type, capacity, min_staff, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                zone_id,
                str(body.get("name") or "").strip(),
                str(body.get("type") or "Aisle"),
                int(body.get("capacity") or 10),
                int(body.get("minStaff") or 0),
                timestamp,
                timestamp,
            ),
        )
        conn.commit()
        return settings_snapshot(conn)


@app.patch("/settings/zones/{zone_id}", dependencies=[Depends(require_manager)])
def update_zone(zone_id: str, body: dict) -> dict:
    fields: dict[str, Any] = {}
    for incoming, column in {"name": "name", "type": "type", "capacity": "capacity", "minStaff": "min_staff"}.items():
        if incoming in body:
            fields[column] = body[incoming]
    if not fields:
        raise HTTPException(status_code=400, detail="No zone fields supplied")
    assignments = ", ".join(f"{field} = %s" for field in fields)
    with connect() as conn:
        conn.execute(f"UPDATE zones SET {assignments}, updated_at = %s WHERE id = %s", (*fields.values(), now_iso(), zone_id))
        conn.commit()
        return settings_snapshot(conn)


@app.post("/settings/cameras", dependencies=[Depends(require_manager)])
def add_camera(body: dict) -> dict:
    camera_id = uuid.uuid4().hex
    timestamp = now_iso()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO cameras(id, name, zone_id, role, source_type, source_url, online, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s)
            """,
            (
                camera_id,
                str(body.get("name") or "").strip(),
                body.get("zoneId") or None,
                str(body.get("role") or "floor"),
                str(body.get("sourceType") or "recording"),
                body.get("sourceUrl") or None,
                timestamp,
                timestamp,
            ),
        )
        conn.commit()
        return settings_snapshot(conn)


@app.delete("/settings/cameras/{camera_id}", dependencies=[Depends(require_manager)])
def delete_camera(camera_id: str) -> dict:
    with connect() as conn:
        conn.execute("DELETE FROM cameras WHERE id = %s", (camera_id,))
        conn.commit()
        return settings_snapshot(conn)


@app.patch("/settings/rosters/{roster_id}", dependencies=[Depends(require_manager)])
def update_roster(roster_id: str, body: dict) -> dict:
    fields: dict[str, Any] = {}
    if "zoneId" in body:
        fields["zone_id"] = body["zoneId"] or None
    if "shift" in body:
        fields["shift"] = body["shift"]
    if "available" in body:
        fields["available"] = 1 if body["available"] else 0
    if not fields:
        raise HTTPException(status_code=400, detail="No roster fields supplied")
    assignments = ", ".join(f"{field} = %s" for field in fields)
    with connect() as conn:
        conn.execute(f"UPDATE rosters SET {assignments}, updated_at = %s WHERE id = %s", (*fields.values(), now_iso(), roster_id))
        conn.commit()
        return settings_snapshot(conn)


@app.post("/settings/rosters", dependencies=[Depends(require_manager)])
def add_roster(body: dict) -> dict:
    roster_id = uuid.uuid4().hex
    timestamp = now_iso()
    with connect() as conn:
        employee = conn.execute("SELECT id FROM users WHERE role = 'Employee' AND active = 1 ORDER BY name LIMIT 1").fetchone()
        if not employee:
            raise HTTPException(status_code=400, detail="Create an active employee account first")
        conn.execute(
            """
            INSERT INTO rosters(id, user_id, zone_id, shift, available, created_at, updated_at)
            VALUES (%s, %s, %s, %s, 1, %s, %s)
            """,
            (roster_id, employee["id"], body.get("zoneId") or None, str(body.get("shift") or ""), timestamp, timestamp),
        )
        conn.commit()
        return settings_snapshot(conn)


@app.put("/settings/thresholds", dependencies=[Depends(require_manager)])
def update_thresholds(body: dict) -> dict:
    with connect() as conn:
        current = get_setting(conn, "thresholds") or {}
        current.update(body)
        set_setting(conn, "thresholds", current)
        return settings_snapshot(conn)


@app.put("/settings/uniform", dependencies=[Depends(require_manager)])
def update_uniform(body: dict) -> dict:
    """The employee uniform colour, picked on the settings page as hex. An empty colour clears it (CV falls back to its default)."""
    color = body.get("color")
    with connect() as conn:
        if color in (None, ""):
            set_setting(conn, "uniform", {})
        else:
            try:
                set_setting(conn, "uniform", {"color": normalise_hex(color)})
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        return settings_snapshot(conn)


@app.put("/settings/privacy", dependencies=[Depends(require_manager)])
def update_privacy(body: dict) -> dict:
    with connect() as conn:
        current = get_setting(conn, "privacy") or {}
        current.update(body)
        set_setting(conn, "privacy", current)
        return settings_snapshot(conn)


@app.post("/accounts/invitations", dependencies=[Depends(require_manager)])
def invite_user(body: dict, current: Annotated[dict[str, str | None], Depends(actor)]) -> dict:
    email = str(body.get("email") or "").strip()
    role = str(body.get("role") or "Employee")
    if role not in {"Manager", "Employee"} or not email:
        raise HTTPException(status_code=400, detail="Valid email and role are required")
    with connect() as conn:
        invitation = create_invitation(conn, email, role, current.get("user_id"))
        snapshot = settings_snapshot(conn)
        return {"invitation": invitation, **snapshot}


@app.patch("/accounts/{user_id}", dependencies=[Depends(require_manager)])
def update_account(user_id: str, body: dict) -> dict:
    with connect() as conn:
        if "active" not in body:
            raise HTTPException(status_code=400, detail="Only active status can be updated here")
        conn.execute("UPDATE users SET active = %s, updated_at = %s WHERE id = %s", (1 if body["active"] else 0, now_iso(), user_id))
        conn.commit()
        return settings_snapshot(conn)


@app.get("/alerts", dependencies=[Depends(require_manager)])
def list_alerts(status: str = Query(default="all")) -> dict:
    where = "" if status == "all" else "WHERE status = %s"
    params = () if status == "all" else (status,)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT alerts.*, users.name AS "resolvedBy"
            FROM alerts
            LEFT JOIN users ON users.id = alerts.resolved_by
            {where}
            ORDER BY created_at DESC
            """,
            params,
        ).fetchall()
        alerts = []
        for index, row in enumerate(rows):
            item = row_to_dict(row)
            item["evidence"] = parse_json(item.pop("evidence_json"))
            item["order"] = len(rows) - index
            alerts.append(item)
        return {"alerts": alerts}


@app.post("/alerts/{alert_id}/resolve", dependencies=[Depends(require_manager)])
def resolve_alert(alert_id: str, current: Annotated[dict[str, str | None], Depends(actor)]) -> dict:
    with connect() as conn:
        conn.execute(
            "UPDATE alerts SET status = 'resolved', resolved_at = %s, resolved_by = %s WHERE id = %s",
            (now_iso(), current.get("user_id"), alert_id),
        )
        conn.commit()
        return list_alerts("all")


@app.get("/tasks/me", dependencies=[Depends(require_employee_or_manager)])
def my_tasks(current: Annotated[dict[str, str | None], Depends(actor)]) -> dict:
    with connect() as conn:
        user_id = current.get("user_id")
        if current.get("role") == "Manager":
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 100").fetchall()
        else:
            rows = conn.execute("SELECT * FROM tasks WHERE employee_id = %s ORDER BY created_at DESC LIMIT 50", (user_id,)).fetchall()
        tasks = []
        for row in rows:
            item = row_to_dict(row)
            item["evidence"] = parse_json(item.pop("evidence_json"))
            tasks.append(item)
        return {"tasks": tasks}


@app.post("/tasks/dispatch", dependencies=[Depends(require_manager)])
def dispatch_task(body: dict) -> dict:
    timestamp = now_iso()
    target_zone_id = body.get("targetZoneId") or None
    with connect() as conn:
        employee = select_dispatch_employee(conn, target_zone_id)
        if not employee:
            alert_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO alerts(id, category, severity, title, context, href, status, evidence_json, created_at)
                VALUES (%s, 'Unstaffed Zones', 'high', 'No eligible employee for dispatch', %s, '/alerts', 'active', %s, %s)
                """,
                (alert_id, "All on-shift employees are busy, unavailable or inactive.", json.dumps(body.get("evidence") or {}), timestamp),
            )
            conn.commit()
            raise HTTPException(status_code=409, detail="No eligible employee is available")
        instruction = str(body.get("instruction") or "Please assist customers in the requested zone.")
        create_task_for_employee(
            conn,
            employee["id"],
            instruction,
            target_zone_id,
            body.get("sourceZoneId") or None,
            body.get("alertId") or None,
            body.get("evidence") or {},
        )
        conn.commit()
        return my_tasks({"role": "Manager", "user_id": None, "email": None})


@app.post("/orchestrator/events", dependencies=[Depends(require_manager)])
def ingest_orchestration_event(body: dict) -> dict:
    with connect() as conn:
        result = handle_event(conn, body)
        if body.get("voiceAgent") and result["decision"] != "duplicate":
            zone_id = body.get("zoneId") or None
            zone = conn.execute("SELECT name FROM zones WHERE id = %s", (zone_id,)).fetchone() if zone_id else None
            result["voiceAgent"] = generate_voice_script(
                {
                    "eventType": str(body.get("eventType") or "manual_event"),
                    "title": str(body.get("title") or "RetailPulse orchestration event"),
                    "severity": body.get("severity") or "medium",
                    "zoneId": zone_id,
                    "zoneName": zone["name"] if zone else None,
                    "category": body.get("category") or "System",
                    "context": str(body.get("context") or "The orchestrator received a sustained operational event."),
                    "instruction": body.get("instruction") or "Please assist customers in the requested zone.",
                    "decision": result["decision"],
                    "evidence": body.get("evidence") or {},
                },
                store_context(conn),
            )
        conn.commit()
        return result


@app.get("/voice-agent/status", dependencies=[Depends(require_manager)])
def voice_agent_status() -> dict:
    return integration_status()


@app.post("/voice-agent/script", dependencies=[Depends(require_manager)])
def create_voice_script(body: dict) -> dict:
    with connect() as conn:
        event = body.get("event") if isinstance(body.get("event"), dict) else body
        return generate_voice_script(event, store_context(conn))


@app.post("/voice-agent/speech", dependencies=[Depends(require_manager)])
def create_voice_speech(body: dict) -> dict:
    script = str(body.get("script") or "").strip()
    if not script:
        raise HTTPException(status_code=400, detail="script is required")
    return synthesize_voice(script)


@app.post("/voice-agent/generate", dependencies=[Depends(require_manager)])
def generate_voice_agent_message(body: dict) -> dict:
    event = body.get("event") if isinstance(body.get("event"), dict) else body
    include_audio = bool(body.get("includeAudio", True))
    with connect() as conn:
        script_result = generate_voice_script(event, store_context(conn))
    audio_result = synthesize_voice(script_result["script"]) if include_audio else None
    return {"script": script_result, "audio": audio_result}


@app.post("/tasks/{task_id}/transition", dependencies=[Depends(require_employee_or_manager)])
def transition_task(task_id: str, body: dict, current: Annotated[dict[str, str | None], Depends(actor)]) -> dict:
    state = str(body.get("state") or "")
    allowed = {"acknowledged", "in_progress", "completed", "declined", "expired", "cancelled"}
    if state not in allowed:
        raise HTTPException(status_code=400, detail="Unsupported task state")
    with connect() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = %s", (task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if current.get("role") == "Employee" and task["employee_id"] != current.get("user_id"):
            raise HTTPException(status_code=403, detail="Employees can only update their own tasks")
        timestamp = now_iso()
        conn.execute("UPDATE tasks SET state = %s, updated_at = %s WHERE id = %s", (state, timestamp, task_id))
        if state == "acknowledged" and task["ack_seconds"] is None:
            ack = (datetime.fromisoformat(timestamp) - datetime.fromisoformat(task["created_at"])).total_seconds()
            conn.execute("UPDATE tasks SET ack_seconds = %s WHERE id = %s", (round(ack, 3), task_id))
        conn.execute(
            "INSERT INTO task_events(id, task_id, state, actor_id, note, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
            (uuid.uuid4().hex, task_id, state, current.get("user_id"), body.get("note") or None, timestamp),
        )
        conn.commit()
        return my_tasks(current)


@app.post("/tasks/{task_id}/voice", dependencies=[Depends(require_employee_or_manager)])
def task_voice(task_id: str, current: Annotated[dict[str, str | None], Depends(actor)]) -> dict:
    """C3: the spoken instruction for one task. Made on demand so dispatch never waits on HF or ElevenLabs;
    without their keys the script is the local template and audioBase64 is null (the page then speaks it itself)."""
    with connect() as conn:
        task = conn.execute(
            "SELECT tasks.*, zones.name AS zone_name FROM tasks LEFT JOIN zones ON zones.id = tasks.target_zone_id WHERE tasks.id = %s",
            (task_id,),
        ).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if current.get("role") == "Employee" and task["employee_id"] != current.get("user_id"):
            raise HTTPException(status_code=403, detail="Employees can only hear their own tasks")
        script = generate_voice_script(
            {"eventType": "task_assignment", "title": task["instruction"], "severity": "medium", "zoneId": task["target_zone_id"],
             "zoneName": task["zone_name"], "category": "Task", "context": task["instruction"], "instruction": task["instruction"],
             "decision": "dispatched", "evidence": parse_json(task["evidence_json"])},
            store_context(conn),
        )
    return {"script": script, "audio": synthesize_voice(script["script"])}


TASK_STREAM_POLL_S = 1.0
TASK_STREAM_MAX_S = 300  # the browser's EventSource reconnects by itself; a bounded stream frees its connection


def task_fingerprint(conn, current: dict[str, str | None]) -> str:
    """Changes whenever a task this user can see is created or changes state."""
    where, params = ("", ()) if current.get("role") == "Manager" else ("WHERE employee_id = %s", (current.get("user_id"),))
    row = conn.execute(f"SELECT count(*) AS n, max(updated_at) AS last FROM tasks {where}", params).fetchone()
    return f"{row['n']}:{row['last']}"


@app.get("/tasks/events", dependencies=[Depends(require_employee_or_manager)])
def task_events(current: Annotated[dict[str, str | None], Depends(actor)]) -> StreamingResponse:
    """Server-sent events: `ready` once, then a `message` each time this user's tasks change (the pages reload on it).
    One database connection per open stream, polled once a second, closed after TASK_STREAM_MAX_S."""
    async def stream():
        yield "retry: 1000\nevent: ready\ndata: {\"ok\": true}\n\n"
        try:
            conn = await asyncio.to_thread(connect)
        except (psycopg.Error, DatabaseNotConfigured):
            return
        try:
            await asyncio.to_thread(conn.set_autocommit, True)
            last = await asyncio.to_thread(task_fingerprint, conn, current)
            started = idle = time.monotonic()
            while time.monotonic() - started < TASK_STREAM_MAX_S:
                await asyncio.sleep(TASK_STREAM_POLL_S)
                now = await asyncio.to_thread(task_fingerprint, conn, current)
                if now != last:
                    last, idle = now, time.monotonic()
                    yield f"data: {json.dumps({'changed': True})}\n\n"
                elif time.monotonic() - idle > 15:
                    idle = time.monotonic()
                    yield ": keepalive\n\n"
        except psycopg.Error:
            return
        finally:
            await asyncio.to_thread(conn.close)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


WORKER_RECENT_S = 900  # a worker counts as active when it wrote something in the last 15 minutes


def worker_states(conn) -> dict:
    """Derived from what the workers last wrote, not from a heartbeat: dispatch events for the orchestrator, pipeline
    health rows for CV. 'not_configured' means nothing has ever been written, 'idle' means nothing recently."""
    now = datetime.now().astimezone()
    recent = lambda stamp: stamp is not None and (now - stamp).total_seconds() <= WORKER_RECENT_S
    state = lambda stamp, seen: "not_configured" if not seen else "active" if recent(stamp) else "idle"
    event = conn.execute("SELECT max(created_at) AS last, count(*) AS n FROM orchestration_events").fetchone()
    last_event = datetime.fromisoformat(event["last"]) if event["last"] else None
    health = None
    if conn.execute("SELECT to_regclass('pipeline_health') AS t").fetchone()["t"]:
        health = conn.execute("SELECT max(ts_end) AS last, count(*) AS n FROM pipeline_health").fetchone()
    return {"orchestrator": state(last_event, event["n"]),
            "cv": state(health["last"] if health else None, health["n"] if health else 0)}


@app.get("/system-status", dependencies=[Depends(require_manager)])
def system_status() -> dict:
    with connect() as conn:
        active_alerts = conn.execute("SELECT count(*) AS total FROM alerts WHERE status = 'active'").fetchone()["total"]
        active_tasks = conn.execute(
            "SELECT count(*) AS total FROM tasks WHERE state IN ('pending', 'delivered', 'acknowledged', 'in_progress')"
        ).fetchone()["total"]
        cameras = conn.execute("SELECT count(*) AS total, sum(online) AS online FROM cameras").fetchone()
        ack = conn.execute(
            "SELECT count(ack_seconds) AS n, avg(ack_seconds) AS mean, percentile_cont(0.5) WITHIN GROUP (ORDER BY ack_seconds) AS median FROM tasks"
        ).fetchone()
        decisions = conn.execute(
            "SELECT decision, count(*) AS total FROM dispatch_decisions GROUP BY decision ORDER BY decision"
        ).fetchall()
        return {
            "dispatchOutcomes": {row["decision"]: row["total"] for row in decisions},
            "acknowledgement": {"tasks": ack["n"], "meanSeconds": ack["mean"], "medianSeconds": ack["median"]},
            "ok": True,
            "workers": worker_states(conn),
            "activeAlerts": active_alerts,
            "activeTasks": active_tasks,
            "cameras": {"total": cameras["total"], "online": cameras["online"] or 0},
        }
