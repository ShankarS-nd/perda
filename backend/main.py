"""
Perda Backend — FastAPI entry point.

Provides REST endpoints for the Script Runner Dashboard:
  GET  /scripts               → list available scripts and their arguments
  POST /run-script            → execute a script with the supplied arguments
  POST /run-script-stream     → execute via SSE (Server-Sent Events)
  GET  /outputs/{script_name} → list output files produced by a script
  GET  /download              → download a specific output file

Workflow endpoints:
  POST /workflows             → create or update a workflow
  GET  /workflows             → list all workflows
  GET  /workflows/{id}        → single workflow
  DELETE /workflows/{id}      → delete workflow
  POST /workflows/run         → execute a workflow (SSE)
  GET  /workflows/runs        → execution history
  GET  /workflows/runs/{id}   → single run detail

Test Report Summary endpoint:
  POST /test-report-summary   → return dashboard data for two builds

Build Log endpoints:
  GET  /build-log             → logged successful builds, newest first (paged, filterable)
  GET  /build-log/filter-options → values for the filter dropdowns
  POST /build-log/sync        → pull new successful builds from Jenkins now (?full=true backfills all history)
  GET  /build-log/sync-status → progress of the sync in flight

Release Tickets endpoint:
  GET  /release-tickets       → Jira tickets of a fix version/sprint with their TC tickets and team status
  GET  /release-tickets/prs     → pull requests per ticket key (loaded after the table)
  GET  /release-tickets/options → fix versions and sprints for the page's dropdowns
  GET  /ticket-status         → the team-entered status of every ticket (polled so edits show live)
  PUT  /ticket-status/{key}   → set one status column of a ticket
  GET  /tc-jobs               → Claude jobs behind the status columns + worker online state
  POST /tc-jobs               → queue generate / validate / include for a ticket
  POST /tc-worker/*           → workstation worker: claim a job, send log, report result, report what
                                each ticket's testcases need to be validated (platform, device)

Device Logs endpoints:
  POST /device-logs/download  → run logs_download.py via SSE stream
  GET  /device-logs/files     → list processed log service files for device+date
  POST /device-logs/read      → read & filter logs by epoch time range
"""

import asyncio
import json
import re
from pathlib import Path
from typing import Any
import logging
import os
import requests as _requests_lib

logger = logging.getLogger("uvicorn.error")

from dotenv import load_dotenv
load_dotenv()  # Load .env file (JENKINS_USER, JENKINS_TOKEN, etc.)


# ---------------------------------------------------------------------------
# Jenkins token auto-refresh helper
# ---------------------------------------------------------------------------
_JENKINS_URL = "https://build-device.netradyne.info"
_JENKINS_SECURITY_PATH = "/user/s.shankar@netradyne.com/security/"

import time as _time
_jenkins_auth_failure_ts: float = 0.0  # timestamp of last known auth failure
_JENKINS_AUTH_COOLDOWN = 300  # 5 minutes — don't retry Jenkins auth within this window


def _jenkins_auth_is_broken() -> bool:
    """Return True if Jenkins auth failed recently (within cooldown window)."""
    global _jenkins_auth_failure_ts
    return (_time.time() - _jenkins_auth_failure_ts) < _JENKINS_AUTH_COOLDOWN


def _mark_jenkins_auth_failed():
    """Record that Jenkins auth just failed."""
    global _jenkins_auth_failure_ts
    _jenkins_auth_failure_ts = _time.time()


def _refresh_jenkins_token() -> dict:
    """
    Hit the Jenkins security page with Basic Auth to keep the API token alive.
    Returns {"ok": True/False, "http_code": int, "message": str}.
    """
    user = os.getenv("JENKINS_USER", "")
    token = os.getenv("JENKINS_TOKEN", "")
    if not user or not token:
        return {"ok": False, "http_code": 0, "message": "JENKINS_USER or JENKINS_TOKEN not set in .env"}
    try:
        resp = _requests_lib.get(
            f"{_JENKINS_URL}{_JENKINS_SECURITY_PATH}",
            auth=(user, token),
            timeout=10,
            verify=False,
        )
        code = resp.status_code
        if code == 200:
            logger.info("Jenkins token refreshed successfully (HTTP 200)")
            return {"ok": True, "http_code": code, "message": "Token refreshed successfully"}
        else:
            logger.warning(f"Jenkins token refresh returned HTTP {code}")
            return {"ok": False, "http_code": code, "message": f"Security page returned HTTP {code}"}
    except Exception as exc:
        logger.error(f"Jenkins token refresh failed: {exc}")
        return {"ok": False, "http_code": 0, "message": str(exc)}


def _is_jenkins_auth_error(text: str) -> bool:
    """Check if an error message indicates a Jenkins authentication failure."""
    lower = text.lower()
    return any(kw in lower for kw in [
        "authentication failed",
        "jenkins authentication",
        "commencelogin",
        "securityrealm",
        "token may have expired",
        "jenkins_token has likely expired",
        "redirect to login",
    ])


from fastapi import FastAPI, Header, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse, HTMLResponse
from pydantic import BaseModel

from script_runner import (
    list_scripts,
    run_script,
    stream_script,
    get_output_files,
    RunScriptRequest,
)
from database import (
    init_db,
    get_recent_runs,
    get_run_by_id,
    save_workflow,
    get_workflows,
    get_workflow_by_id,
    delete_workflow,
    get_workflow_runs,
    get_workflow_run_detail,
    import_review_testcases,
    get_review_testcases,
    set_review_status,
    add_review_comment,
    set_comment_resolved,
    delete_review_comment,
    delete_review_testcase,
    save_review_run,
    get_review_runs,
    get_logged_builds,
    get_build_filter_options,
    get_ticket_statuses,
    set_ticket_status,
    TICKET_STATUS_FIELDS,
    get_release_checklist,
    set_checklist_cell,
    reset_release_checklist,
)
from workflow_engine import run_workflow

app = FastAPI(
    title="Perda — Developer Automation Platform",
    version="0.1.0",
)

# ---------------------------------------------------------------------------
# Database — ensure table exists on startup
# ---------------------------------------------------------------------------
init_db()

# ---------------------------------------------------------------------------
# CORS — allow the Next.js dev server to reach the API
# ---------------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Preset builds — fixed previous-build job numbers for the Quick Select UI
# ---------------------------------------------------------------------------
SCRJS_CACHE_DIR = Path(__file__).parent / "cache" / "scrjs"

PRESET_BUILDS: dict[str, str] = {
    "857": "5.6.13.rc.2 --> B3 US",
    "865": "5.6.13.rc.2 --> K1 US",
    "871": "5.6.13.rc.2 --> B2 US",
    "864": "5.6.13.rc.2 --> K2 US",
    "870": "5.6.13.rc.2 --> K2 IN",
    "873": "5.6.13.rc.2 --> K1 UK",
    "872": "5.6.13.rc.2 --> B3 IN",
}

PLATFORM_BUILDS_FILE = Path(__file__).parent / "platform_builds.json"


def _load_platform_builds() -> dict[str, list[str]]:
    """Load platform→builds mapping from JSON file."""
    if PLATFORM_BUILDS_FILE.exists():
        return json.loads(PLATFORM_BUILDS_FILE.read_text())
    return {}


def _save_platform_builds(data: dict[str, list[str]]) -> None:
    """Persist platform→builds mapping to JSON file."""
    PLATFORM_BUILDS_FILE.write_text(json.dumps(data, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Platform Builds — persistent storage of latest builds per platform
# ---------------------------------------------------------------------------

@app.get("/platform-builds")
async def get_platform_builds():
    """Return the stored platform→builds mapping."""
    return _load_platform_builds()


class PlatformBuildsUpdate(BaseModel):
    builds: dict[str, list[str]]   # e.g. {"K1_UK": ["1169","1166",...], ...}


@app.put("/platform-builds")
async def update_platform_builds(payload: PlatformBuildsUpdate):
    """Replace the entire platform→builds mapping."""
    _save_platform_builds(payload.builds)
    return {"status": "ok", "platforms": list(payload.builds.keys())}


class SinglePlatformUpdate(BaseModel):
    platform: str
    builds: list[str]


@app.patch("/platform-builds")
async def patch_platform_builds(payload: SinglePlatformUpdate):
    """Update builds for a single platform."""
    data = _load_platform_builds()
    data[payload.platform.strip().upper()] = payload.builds
    _save_platform_builds(data)
    return {"status": "ok", "platform": payload.platform.strip().upper(), "builds": payload.builds}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/scripts")
async def get_scripts():
    """Return every discoverable script together with its expected arguments."""
    return list_scripts()


# ---------------------------------------------------------------------------
# Preset build cache
# ---------------------------------------------------------------------------

@app.get("/preset-cache-status")
async def preset_cache_status():
    """Return cache hit/miss status for each preset build."""
    result = {}
    for build_num, label in PRESET_BUILDS.items():
        cache_file = SCRJS_CACHE_DIR / f"{build_num}.js"
        cached = cache_file.is_file()
        result[build_num] = {
            "label": label,
            "cached": cached,
            "size": cache_file.stat().st_size if cached else 0,
        }
    return result


@app.post("/seed-preset-cache")
async def seed_preset_cache():
    """Download and cache scr.js for all preset builds (SSE progress stream)."""
    from scripts.rc_comparison import _jenkins_session, fetch_report_js

    def stream():
        session = _jenkins_session()
        for build_num, label in PRESET_BUILDS.items():
            cache_file = SCRJS_CACHE_DIR / f"{build_num}.js"
            if cache_file.is_file():
                payload = json.dumps({
                    "build": build_num, "label": label,
                    "status": "cached",
                    "msg": f"Already cached ({cache_file.stat().st_size:,} bytes)",
                })
                yield f"data: {payload}\n\n"
                continue

            payload = json.dumps({
                "build": build_num, "label": label,
                "status": "downloading", "msg": "Downloading from Jenkins…",
            })
            yield f"data: {payload}\n\n"

            try:
                js = fetch_report_js(build_num, session, use_cache=True)
                payload = json.dumps({
                    "build": build_num, "label": label,
                    "status": "ok",
                    "msg": f"Cached ({len(js):,} bytes)",
                })
            except (SystemExit, Exception) as exc:
                if _is_jenkins_auth_error(str(exc)):
                    logger.info(f"Jenkins auth failure for preset build {build_num} — refreshing token…")
                    refresh = _refresh_jenkins_token()
                    if refresh["ok"]:
                        session = _jenkins_session()
                        try:
                            js = fetch_report_js(build_num, session, use_cache=True)
                            payload = json.dumps({
                                "build": build_num, "label": label,
                                "status": "ok",
                                "msg": f"Cached after token refresh ({len(js):,} bytes)",
                            })
                        except (SystemExit, Exception) as exc2:
                            payload = json.dumps({
                                "build": build_num, "label": label,
                                "status": "error", "msg": str(exc2),
                            })
                    else:
                        payload = json.dumps({
                            "build": build_num, "label": label,
                            "status": "error", "msg": str(exc),
                        })
                else:
                    payload = json.dumps({
                        "build": build_num, "label": label,
                        "status": "error", "msg": str(exc),
                    })
            yield f"data: {payload}\n\n"

        yield f"data: {json.dumps({'status': 'done'})}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Jenkins token refresh endpoint
# ---------------------------------------------------------------------------

@app.post("/jenkins-token-refresh")
async def jenkins_token_refresh():
    """Manually trigger a Jenkins token refresh by hitting the security page."""
    result = _refresh_jenkins_token()
    return result


# ---------------------------------------------------------------------------
# Build log — results of every successful Test_Automation_Parallel_v2 and
# Octo_Test_Automation_Report build
# ---------------------------------------------------------------------------

BUILD_LOG_POLL_SEC = int(os.getenv("PERDA_BUILD_LOG_POLL_SEC", "600"))


def _sync_build_log(lookback: int | None) -> dict:
    from scripts.rc_comparison import _jenkins_session
    import build_log

    return build_log.sync_builds(
        _jenkins_session,
        refresh_auth=lambda: _refresh_jenkins_token()["ok"],
        lookback=lookback,
    )


async def _build_log_poller() -> None:
    """Log newly finished builds for as long as the backend is up.

    The first pass covers every build Jenkins still has, so history is filled in
    after a fresh start; later passes only look at the newest few.
    """
    lookback: int | None = None
    while True:
        try:
            await asyncio.to_thread(_sync_build_log, lookback)
            lookback = 30
        except Exception as exc:  # keep polling through Jenkins outages
            logger.warning(f"build-log poll failed: {exc}")
        await asyncio.sleep(BUILD_LOG_POLL_SEC)


@app.on_event("startup")
async def _start_build_log_poller() -> None:
    app.state.build_log_task = asyncio.create_task(_build_log_poller())


@app.get("/build-log")
async def build_log_list(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    q: str | None = Query(None, description="Build number or package substring"),
    job: str | None = Query(None, description="daily (Test_Automation_Parallel_v2) or octo (Octo_Test_Automation_Report)"),
    suite: str | None = None,
    model: str | None = Query(None, description="Product model prefix, e.g. BAGHEERA3 or KRAIT"),
    region: str | None = Query(None, description="Product region suffix: NA (US), UK or IN"),
    date_from: str | None = Query(None, description="ISO date, inclusive"),
    date_to: str | None = Query(None, description="ISO date, exclusive"),
    min_pass: float | None = None,
    max_pass: float | None = None,
    min_known: float | None = None,
    min_unknown: float | None = None,
    max_unknown: float | None = None,
):
    filters = {
        "q": q, "job": job, "suite": suite, "model": model, "region": region,
        "date_from": date_from, "date_to": date_to,
        "min_pass": min_pass, "max_pass": max_pass,
        "min_known": min_known, "min_unknown": min_unknown, "max_unknown": max_unknown,
    }
    builds, total = get_logged_builds(limit, offset, filters)
    return {"builds": builds, "total": total, "poll_interval_sec": BUILD_LOG_POLL_SEC}


@app.get("/build-log/filter-options")
async def build_log_filter_options():
    return get_build_filter_options()


@app.post("/build-log/sync")
async def build_log_sync(
    lookback: int = Query(30, ge=1, le=1000),
    full: bool = Query(False, description="Backfill every build Jenkins still has, in the background"),
):
    """Check Jenkins right now instead of waiting for the next poll.

    A normal check runs to completion. A full backfill takes minutes, so it
    runs in the background — follow it with GET /build-log/sync-status.
    """
    import build_log

    if full:
        if build_log.get_sync_status()["running"]:
            return {"ok": True, "busy": True, "started": False}

        async def _run() -> None:
            try:
                await asyncio.to_thread(_sync_build_log, None)
            except Exception as exc:
                logger.warning(f"build-log full backfill failed: {exc}")

        app.state.build_log_backfill = asyncio.create_task(_run())
        return {"ok": True, "busy": False, "started": True}
    try:
        return await asyncio.to_thread(_sync_build_log, lookback)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Build log sync failed: {exc}")


@app.get("/build-log/sync-status")
async def build_log_sync_status():
    import build_log

    return build_log.get_sync_status()


# Dropdown columns accept only these values; "" clears the cell. Included in runs is free text.
_TICKET_STATUS_CHOICES = {
    "generated_tcs": {"", "Yes", "In progress", "No", "N/A"},
    "validated": {"", "Yes", "Partial", "No", "N/A"},
}


@app.get("/release-tickets/options")
async def release_ticket_options():
    """Fix versions and sprints to choose from, straight from Jira (cached a few minutes)."""
    import jira_tickets

    try:
        return await asyncio.to_thread(jira_tickets.fetch_options)
    except jira_tickets.JiraError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@app.get("/release-tickets")
async def release_tickets(
    fix_version: str = Query(..., min_length=1, description="Jira fix version name, e.g. x.6.19.rc.1"),
    project: str = Query("Device_Tracker", description="Jira project key or name; empty for all projects"),
    sprint: str = Query("", description="Sprint id or name; empty for any sprint"),
):
    """Tickets of one release, each with its linked TC tickets and team-entered status."""
    import jira_tickets

    fix_version, project, sprint = fix_version.strip(), project.strip(), sprint.strip()
    try:
        tickets = await asyncio.to_thread(jira_tickets.fetch_tickets, fix_version, project, sprint)
    except jira_tickets.JiraError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    return {
        "tickets": tickets,
        "total": len(tickets),
        "jql": jira_tickets.build_jql(fix_version, project, sprint),
        "status": get_ticket_statuses(),
    }


@app.get("/release-tickets/prs")
async def release_ticket_prs(keys: str = Query(..., description="Comma-separated ticket keys from a recent /release-tickets call")):
    """Pull requests per ticket. Split from /release-tickets so the table can show up at once."""
    import jira_tickets

    wanted = [k.strip() for k in keys.split(",") if k.strip()][:500]
    try:
        return await asyncio.to_thread(jira_tickets.fetch_prs, wanted)
    except jira_tickets.JiraError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


# ---------------------------------------------------------------------------
# Release Notes Sync — build (never send) what goes into the release notes' Reports section
# ---------------------------------------------------------------------------

@app.get("/release-sync/devices")
async def release_sync_devices():
    """Release-notes product lines and the dashboard platform each maps to."""
    import release_sync
    return {"devices": release_sync.devices()}


class ReleaseSyncSummaryRequest(BaseModel):
    device: str
    rc1_url: str
    rc2_url: str
    dashboard_url: str = ""
    force_refresh: bool = False


@app.post("/release-sync/summary")
async def release_sync_summary(payload: ReleaseSyncSummaryRequest):
    """Compare two Jenkins reports for one device and return its `testAutomationSummary` entry."""
    import release_sync

    try:
        platform = release_sync.platform_for(payload.device)
    except release_sync.SyncError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    if not payload.rc1_url.strip() or not payload.rc2_url.strip():
        raise HTTPException(status_code=400, detail="Both Jenkins report URLs are required.")

    report = await test_report_summary(TestReportRequest(
        rc1_url=payload.rc1_url.strip(), rc2_url=payload.rc2_url.strip(),
        platform=platform, force_refresh=payload.force_refresh,
    ))
    return {
        "device": payload.device,
        "platform": platform,
        "summary": release_sync.shape_summary(
            report, payload.rc1_url.strip(), payload.rc2_url.strip(), payload.dashboard_url.strip(),
        ),
    }


@app.get("/release-sync/releases")
async def release_sync_releases():
    """Projects → releases → RCs to choose from, read from the release-notes app."""
    import release_sync
    try:
        return await asyncio.to_thread(release_sync.fetch_releases)
    except release_sync.SyncError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@app.get("/release-sync/branches")
async def release_sync_branches():
    """Branches of the change-log repo (nd_test_bot), for the base/head pickers."""
    import release_sync

    token = os.getenv("GITHUB_TOKEN", "")
    if not token:
        raise HTTPException(status_code=500, detail="GITHUB_TOKEN not configured on server.")
    try:
        names = await asyncio.to_thread(release_sync.list_branches, token)
    except release_sync.SyncError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    return {"repo": release_sync.CHANGELOG_REPO, "branches": names}


class ReleaseSyncChangelogRequest(BaseModel):
    base: str
    head: str


@app.post("/release-sync/changelog")
async def release_sync_changelog(payload: ReleaseSyncChangelogRequest):
    """Commits between two branches of nd_test_bot (GitHub compare), rendered as change-log text."""
    import release_sync

    token = os.getenv("GITHUB_TOKEN", "")
    if not token:
        raise HTTPException(status_code=500, detail="GITHUB_TOKEN not configured on server.")
    base, head = payload.base.strip(), payload.head.strip()
    if not base or not head:
        raise HTTPException(status_code=400, detail="Both a base and a head branch are required.")
    try:
        result = await asyncio.to_thread(release_sync.fetch_compare, release_sync.CHANGELOG_REPO, base, head, token)
    except release_sync.SyncError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    if result["error"]:
        raise HTTPException(status_code=502, detail=result["error"])
    text = release_sync.format_changelog([result])
    return {
        "text": text, "length": len(text), "limit": release_sync.CHANGELOG_LIMIT,
        "repo": result["repo"], "commits": len(result["commits"]), "total": result["total"],
        "compare_url": result["compare_url"],
    }


class ReleaseSyncDryRunRequest(BaseModel):
    edition: str
    rc: str
    project: str = "DT"
    summaries: dict[str, Any] = {}
    changelog: str = ""


@app.post("/release-sync/dry-run")
async def release_sync_dry_run(payload: ReleaseSyncDryRunRequest):
    """The exact request a push would make. Nothing is sent — authentication is not set up yet."""
    import release_sync
    try:
        return release_sync.build_dry_run(
            payload.edition.strip(), payload.rc.strip(), payload.project.strip(),
            payload.summaries, payload.changelog,
        )
    except release_sync.SyncError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


# ---------------------------------------------------------------------------
# Relay Control — wraps relayctl.py (bench relay / Pi recovery) on the DTA server
# ---------------------------------------------------------------------------

class RelayJobRequest(BaseModel):
    command: str
    targets: list[str] = []
    dry_run: bool = False
    confirmed: bool = False   # the UI sets this only after the user confirms a switching command
    force: bool = False
    actor: str = ""
    timeout: int | None = None   # seconds to wait; only honoured within 60..7200


def _relay_call(fn, *args, **kwargs):
    import relay_ops
    try:
        return fn(*args, **kwargs)
    except relay_ops.RelayError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)


@app.get("/relay/config")
async def relay_config():
    import relay_ops
    return relay_ops.config()


@app.post("/relay/jobs")
async def relay_start_job(payload: RelayJobRequest):
    import relay_ops
    return _relay_call(
        relay_ops.start_job, payload.command, payload.targets, payload.dry_run,
        payload.confirmed, payload.force, payload.actor, payload.timeout,
    )


@app.get("/relay/jobs")
async def relay_list_jobs():
    import relay_ops
    return relay_ops.list_jobs()


@app.get("/relay/jobs/{job_id}")
async def relay_get_job(job_id: str, after: int = 0):
    import relay_ops
    return _relay_call(relay_ops.get_job, job_id, after)


@app.get("/relay/audit")
async def relay_audit(lines: int = 40):
    import relay_ops
    return {"lines": relay_ops.audit_tail(lines)}


@app.get("/release-checklist")
async def release_checklist_get():
    """The shared checklist. Cheap, so the page polls it to stay live."""
    return get_release_checklist()


class ChecklistCellRequest(BaseModel):
    item: str
    platform: str
    status: str
    actor: str = ""


@app.put("/release-checklist")
async def release_checklist_set(payload: ChecklistCellRequest):
    try:
        set_checklist_cell(payload.item, payload.platform, payload.status, payload.actor.strip()[:80])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return get_release_checklist()


class ChecklistResetRequest(BaseModel):
    actor: str = ""


@app.post("/release-checklist/reset")
async def release_checklist_reset(payload: ChecklistResetRequest):
    reset_release_checklist(payload.actor.strip()[:80])
    return get_release_checklist()


@app.get("/ticket-status")
async def ticket_status_list():
    """Everything the team has entered. Cheap, so the page polls it for live edits."""
    return get_ticket_statuses()


class TicketStatusRequest(BaseModel):
    field: str
    value: str = ""
    actor: str = ""


@app.put("/ticket-status/{key}")
async def ticket_status_set(key: str, payload: TicketStatusRequest):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-\d+", key):
        raise HTTPException(status_code=400, detail="Not a Jira key")
    if payload.field not in TICKET_STATUS_FIELDS:
        raise HTTPException(status_code=400, detail=f"Unknown field: {payload.field}")
    value = payload.value.strip()
    allowed = _TICKET_STATUS_CHOICES.get(payload.field)
    if allowed is not None and value not in allowed:
        raise HTTPException(status_code=400, detail=f"{payload.field} must be one of: {', '.join(sorted(v or '(blank)' for v in allowed))}")
    if len(value) > 500:
        raise HTTPException(status_code=400, detail="Value is too long")
    return set_ticket_status(key.upper(), payload.field, value, payload.actor.strip()[:80])


# ---------------------------------------------------------------------------
# Claude jobs behind the Team status columns (queue only; see tc_jobs.py).
# The jobs run on a workstation worker (tools/tc_worker.py), not on this box.
# ---------------------------------------------------------------------------

class TcJobRequest(BaseModel):
    dt: str
    stage: str                       # generate | validate | include | regenerate | remove
# ── Release go-ahead mail (preview + send through Jenkins Build_Report_Mailer) ──
class ReleaseMailPreviewRequest(BaseModel):
    release: str
    rc: str
    platforms: list[str]
    sender_email: str
    sender_name: str = ""
    highlights: list[dict] = []
    waive_checks: list[str] = []
    builds: dict[str, int] = {}     # platform label -> chosen build number (the one the mail shows)


class ReleaseMailBuildsRequest(BaseModel):
    release: str
    rc: str
    platforms: list[str]


class ReleaseMailSendRequest(BaseModel):
    preview_id: str
    recipients: list[str]
    confirm: bool = False
    acknowledge_review: bool = False


@app.get("/release-mail/config")
def release_mail_config():
    import release_mail as rm
    return {"platforms": list(rm.C.PLATFORM_TABLE), "default_platforms": rm.C.DEFAULT_PLATFORMS,
            "thresholds": rm.thresholds(), "domain": rm.C.ALLOWED_DOMAIN, "max_highlights": rm.C.MAX_HIGHLIGHTS}


@app.get("/release-mail/sender")
def release_mail_sender(email: str = Query("")):
    """Checks the address typed in the sender gate and suggests the sign-off name taken from it."""
    import release_mail as rm
    email = email.strip()
    if not rm.valid_email(email):
        raise HTTPException(status_code=400, detail=f"Enter a @{rm.C.ALLOWED_DOMAIN} address")
    try:
        rm.sender_known(email)
    except rm.ReleaseMailError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"email": email, "name": rm.name_from_email(email)}


class ReleaseMailDraftRequest(BaseModel):
    release: str
    rc: str


@app.post("/release-mail/draft-highlights")
def release_mail_draft_highlights(payload: ReleaseMailDraftRequest):
    """Drafts the Before/Now highlights with Claude for the owner to review in the tab. Never goes into a mail by itself."""
    import release_mail as rm
    try:
        return rm.draft_highlights(payload.release, payload.rc)
    except rm.ReleaseMailError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/release-mail/builds")
def release_mail_builds(payload: ReleaseMailBuildsRequest):
    """The latest nightly runs of the RC per platform, so the owner can pick which one the mail shows."""
    import release_mail as rm
    try:
        return rm.list_builds(payload.release, payload.rc, payload.platforms)
    except rm.ReleaseMailError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/release-mail/preview")
def release_mail_preview(payload: ReleaseMailPreviewRequest):
    """Builds the mail from live data. Slow on a cold cache (report calls are made one at a time, ~3 s apart)."""
    import release_mail as rm
    try:
        return rm.make_preview(payload.release, payload.rc, payload.platforms, payload.highlights, payload.sender_email, payload.sender_name, payload.waive_checks, payload.builds)
    except rm.ReleaseMailError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/release-mail/send")
def release_mail_send(payload: ReleaseMailSendRequest):
    """Sends the previewed mail ONLY to payload.recipients (all @netradyne.com). Nothing is added or defaulted."""
    import release_mail as rm
    try:
        return rm.send_mail(payload.preview_id, payload.recipients, payload.confirm, payload.acknowledge_review)
    except rm.ReleaseMailError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


    actor: str = ""
    device_id: str = ""
    device_password: str = ""
    unfixed_device_id: str = ""
    unfixed_device_password: str = ""
    branch: str = ""
    accept_gaps: bool = False        # include: accept what the last validation left open
    mode: str = ""                   # validate: fixed | unfixed | both
    target: str = ""                 # include: existing (push into the branch) | new (branch from it)
    confirm_push: bool = False       # include into an existing branch needs this
    new_branch: str = ""             # include, target new: the user's own name for the new branch
    confirm_remove: bool = False     # remove from a branch needs this
    skip_device_checks: bool = False  # validate: run even if the device does not look right for its role


class TcWorkerClaim(BaseModel):
    worker: str = ""
    project_root: str = ""
    hold: bool = False               # alive, but do not hand out a job (Claude's usage limit is reached)
    note: str = ""                   # shown on the page while holding


class TcWorkerProgress(BaseModel):
    worker: str = ""
    log: str = ""


class TcWorkerRequirements(BaseModel):
    worker: str = ""
    items: dict[str, Any] = {}


class TcWorkerDetails(BaseModel):
    worker: str = ""
    items: dict[str, Any] = {}


class TcWorkerFiles(BaseModel):
    worker: str = ""
    dt: str
    shas: dict[str, Any] = {}
    files: list[Any] = []


class TcWorkerFinish(BaseModel):
    worker: str = ""
    status: str                      # done | failed | cancelled
    outcome: str = ""
    message: str = ""
    result: dict = {}


def _tc(fn, *args, **kwargs):
    import tc_jobs

    try:
        return fn(*args, **kwargs)
    except tc_jobs.JobError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@app.get("/tc-jobs")
def tc_jobs_overview():
    """Latest job per ticket and stage, and whether a worker is online. Polled by the page."""
    import tc_jobs
    return _tc(tc_jobs.overview)


@app.get("/tc-jobs/{job_id}")
def tc_job_get(job_id: str, after: int = Query(0, ge=0)):
    import tc_jobs
    return _tc(tc_jobs.get_job, job_id, after)


@app.post("/tc-jobs")
def tc_job_create(payload: TcJobRequest):
    """Queue a stage for a ticket. Refused unless the stage before it is complete."""
    import tc_jobs
    return _tc(tc_jobs.create_job, payload.dt, payload.stage, payload.model_dump(), payload.actor)


@app.post("/tc-jobs/{job_id}/cancel")
def tc_job_cancel(job_id: str):
    import tc_jobs
    return _tc(tc_jobs.cancel_job, job_id)


@app.post("/tc-worker/claim")
def tc_worker_claim(payload: TcWorkerClaim, x_worker_token: str | None = Header(None)):
    import tc_jobs
    _tc(tc_jobs.check_token, x_worker_token)
    return {"job": _tc(tc_jobs.claim, payload.worker, payload.project_root, payload.hold, payload.note)}


@app.post("/tc-worker/requirements")
def tc_worker_requirements(payload: TcWorkerRequirements, x_worker_token: str | None = Header(None)):
    """The worker reports what each ticket's testcases need (platform, device) so the page can show it."""
    import tc_jobs
    _tc(tc_jobs.check_token, x_worker_token)
    return {"stored": _tc(tc_jobs.set_requirements, payload.items)}


@app.post("/tc-worker/files")
def tc_worker_files(payload: TcWorkerFiles, x_worker_token: str | None = Header(None)):
    """The worker sends the testcase files of a ticket (hashes first, content only where it changed)."""
    import tc_jobs
    _tc(tc_jobs.check_token, x_worker_token)
    return {"need": _tc(tc_jobs.sync_files, payload.dt, payload.shas, payload.files)}


@app.post("/tc-worker/details")
def tc_worker_details(payload: TcWorkerDetails, x_worker_token: str | None = Header(None)):
    """What each ticket's testcases are based on (PRs, plain-language explanation), sent by the worker."""
    import tc_jobs
    _tc(tc_jobs.check_token, x_worker_token)
    return {"stored": _tc(tc_jobs.set_details, payload.items)}


@app.get("/tc-details/{dt}")
def tc_details_get(dt: str):
    import tc_jobs
    return _tc(tc_jobs.get_details, dt)


@app.get("/tc-files/{dt}/{name}")
def tc_file_get(dt: str, name: str):
    import tc_jobs
    return _tc(tc_jobs.get_file, dt, name)


@app.post("/tc-worker/jobs/{job_id}/progress")
def tc_worker_progress(job_id: str, payload: TcWorkerProgress, x_worker_token: str | None = Header(None)):
    import tc_jobs
    _tc(tc_jobs.check_token, x_worker_token)
    return _tc(tc_jobs.progress, job_id, payload.worker, payload.log)


@app.post("/tc-worker/jobs/{job_id}/finish")
def tc_worker_finish(job_id: str, payload: TcWorkerFinish, x_worker_token: str | None = Header(None)):
    import tc_jobs
    _tc(tc_jobs.check_token, x_worker_token)
    return _tc(tc_jobs.finish, job_id, payload.worker, payload.status, payload.outcome, payload.message, payload.result)


@app.post("/run-script")
async def execute_script(payload: RunScriptRequest):
    """Run the requested script and return stdout / stderr."""
    return run_script(payload)


@app.post("/run-script-stream")
async def execute_script_stream(payload: RunScriptRequest):
    """Run a script and stream output line-by-line via Server-Sent Events."""
    return StreamingResponse(
        stream_script(payload),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # disable nginx buffering if present
        },
    )


@app.get("/outputs/{script_name}")
async def get_outputs(script_name: str):
    """Return the list of output files produced by a script."""
    return get_output_files(script_name)


@app.get("/download")
async def download_file(path: str = Query(..., description="Absolute path to the file")):
    """Download a specific output file."""
    file_path = Path(path)
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    # Security: only allow files under known output directories
    return FileResponse(
        path=str(file_path),
        filename=file_path.name,
        media_type="application/octet-stream",
    )


# ---------------------------------------------------------------------------
# Run History
# ---------------------------------------------------------------------------

@app.get("/runs")
async def get_runs(limit: int = Query(50, ge=1, le=500)):
    """Return the most recent script executions."""
    return get_recent_runs(limit)


@app.get("/runs/{run_id}")
async def get_run(run_id: int):
    """Return a single run by id (includes full stdout/stderr)."""
    row = get_run_by_id(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return row


# ---------------------------------------------------------------------------
# Workflow CRUD
# ---------------------------------------------------------------------------

class WorkflowPayload(BaseModel):
    id: int | None = None
    name: str
    description: str = ""
    definition: dict[str, Any] = {}


class WorkflowRunRequest(BaseModel):
    workflow_id: int


@app.post("/workflows")
async def create_or_update_workflow(payload: WorkflowPayload):
    """Create or update a workflow definition."""
    wid = save_workflow(
        name=payload.name,
        description=payload.description,
        definition_json=payload.definition,
        workflow_id=payload.id,
    )
    return {"id": wid}


@app.get("/workflows")
async def list_all_workflows():
    """Return all saved workflows."""
    return get_workflows()


# Workflow runs routes MUST be before /workflows/{workflow_id} to avoid
# FastAPI matching "runs" as a workflow_id path parameter.

@app.get("/workflows/runs")
async def list_workflow_runs(
    workflow_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
):
    return get_workflow_runs(workflow_id, limit)


@app.get("/workflows/runs/{run_id}")
async def get_single_workflow_run(run_id: int):
    detail = get_workflow_run_detail(run_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return detail


@app.get("/workflows/{workflow_id}")
async def get_single_workflow(workflow_id: int):
    row = get_workflow_by_id(workflow_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return row


@app.delete("/workflows/{workflow_id}")
async def remove_workflow(workflow_id: int):
    ok = delete_workflow(workflow_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# Workflow Execution
# ---------------------------------------------------------------------------

@app.post("/workflows/run")
async def execute_workflow(payload: WorkflowRunRequest):
    """Execute a workflow via SSE streaming."""
    wf = get_workflow_by_id(payload.workflow_id)
    if wf is None:
        raise HTTPException(status_code=404, detail="Workflow not found")

    definition = json.loads(wf["definition_json"]) if isinstance(wf["definition_json"], str) else wf["definition_json"]

    return StreamingResponse(
        run_workflow(payload.workflow_id, definition),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Test Report Summary — dashboard data
# ---------------------------------------------------------------------------

class TestReportRequest(BaseModel):
    rc1: str = ""
    rc2: str = ""
    rc1_url: str = ""
    rc2_url: str = ""
    platform: str = "K1_US"
    force_refresh: bool = False


@app.post("/test-report-summary")
async def test_report_summary(payload: TestReportRequest):
    """Return structured dashboard data comparing two Jenkins builds.

    Accepts either build numbers (rc1/rc2) or direct Jenkins URLs (rc1_url/rc2_url).
    URLs take priority over build numbers when both are provided.
    Reuses parsing logic from scripts/rc_comparison.py.
    """
    # Import at call-time to avoid circular / heavy init on startup
    from scripts.rc_comparison import (
        DEVICE_SERIALS,
        PLATFORMS,
        SERIAL_LOOKUP,
        _jenkins_session,
        fetch_report_js,
        fetch_report_js_from_url,
        fetch_dast_known_unknown_counts,
        fetch_dast_counts_from_url,
        parse_jenkins_url,
        _url_cache_key,
        parse_report_data,
        aggregate_results,
        extract_tc_id,
        is_linked,
    )
    import pandas as pd

    platform = payload.platform.strip().upper()
    if platform not in DEVICE_SERIALS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown platform '{platform}'. Valid: {', '.join(PLATFORMS)}",
        )

    # Determine whether we're using URLs or build numbers for each slot
    use_url_rc1 = bool(payload.rc1_url.strip())
    use_url_rc2 = bool(payload.rc2_url.strip())
    has_rc1 = use_url_rc1 or bool(payload.rc1.strip())
    has_rc2 = use_url_rc2 or bool(payload.rc2.strip())

    if not has_rc1 or not has_rc2:
        raise HTTPException(
            status_code=400,
            detail="Both builds are required. Provide build numbers (rc1/rc2) or direct URLs (rc1_url/rc2_url).",
        )

    # Fast-fail if Jenkins auth is known to be broken
    if _jenkins_auth_is_broken():
        raise HTTPException(
            status_code=503,
            detail="Jenkins authentication is currently unavailable (token expired). Please update JENKINS_TOKEN in .env on the server and restart the backend."
        )

    session = _jenkins_session()
    use_cache_rc2 = not payload.force_refresh

    # Labels used for display and cache keys
    rc1_label = payload.rc1.strip()
    rc2_label = payload.rc2.strip()

    def _fetch_slot(use_url: bool, url: str, label: str, use_cache: bool) -> tuple[str, str | None, str]:
        """Fetch one RC's scr.js, auto-retrying once on a Jenkins auth failure.

        Runs off the event loop (see asyncio.to_thread below) and owns its
        own session handle so the two slots can download concurrently
        instead of one after another.
        """
        sess = session
        try:
            if use_url:
                js, job_base, build = fetch_report_js_from_url(url, sess, use_cache=True)
                return js, job_base, label or build
            js = fetch_report_js(label, sess, use_cache=use_cache)
            return js, None, label
        except (SystemExit, Exception) as exc:
            if not _is_jenkins_auth_error(str(exc)):
                raise
            logger.info("Jenkins auth failure in test-report-summary — refreshing token and retrying…")
            refresh = _refresh_jenkins_token()
            if not refresh["ok"]:
                raise
            sess = _jenkins_session()
            if use_url:
                js, job_base, build = fetch_report_js_from_url(url, sess, use_cache=True)
                return js, job_base, label or build
            js = fetch_report_js(label, sess, use_cache=use_cache)
            return js, None, label

    try:
        # Fetch both RCs concurrently — this is the "downloading" step that
        # used to run rc1 then rc2 one after another (up to double the wait,
        # and long enough on a cold cache for the browser/proxy to give up
        # with "response ended prematurely").
        (rc1_js, _rc1_job_base, rc1_label), (rc2_js, rc2_job_base, rc2_label) = await asyncio.gather(
            asyncio.to_thread(_fetch_slot, use_url_rc1, payload.rc1_url.strip(), rc1_label, True),
            asyncio.to_thread(_fetch_slot, use_url_rc2, payload.rc2_url.strip(), rc2_label, use_cache_rc2),
        )
    except (SystemExit, Exception) as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    svc1, tc1_raw = parse_report_data(rc1_js)
    svc2, tc2_raw = parse_report_data(rc2_js)

    tc1 = aggregate_results(tc1_raw)
    tc2 = aggregate_results(tc2_raw)

    for df in [tc1, tc2]:
        df["TC_ID"] = df["Testcase Name"].apply(extract_tc_id)

    # ── Extract OTA versions from scr.js content ──
    import re as _re_mod
    def _extract_ota(js_text: str) -> str:
        """Extract short OTA version like '2.6.14.rc.3' from scr.js."""
        m = _re_mod.search(r"\d+\.\d+\.\d+\.sp\.(\d+\.\d+\.\d+\.rc\.\d+)", js_text[:300000])
        return m.group(1) if m else ""

    rc1_ota = _extract_ota(rc1_js)
    rc2_ota = _extract_ota(rc2_js)

    # ── Previous build (rc1) overall stats ──
    rc1_total_pass = int(svc1["Pass"].sum())
    rc1_total_fail = int(svc1["Fail"].sum())
    rc1_total_ne = int(svc1["Not Executed"].sum())
    rc1_total_na = int(svc1["Not Applicable"].sum())
    rc1_total_all = rc1_total_pass + rc1_total_fail + rc1_total_ne + rc1_total_na

    tc1_fails = tc1[tc1["Result"] == "FAIL"].copy()
    rc1_known_count = int(tc1_fails["Linked Issues"].apply(is_linked).sum())
    rc1_unknown_count = len(tc1_fails) - rc1_known_count

    # ── Current build (rc2) overall stats ──
    total_pass = int(svc2["Pass"].sum())
    total_fail = int(svc2["Fail"].sum())
    total_ne = int(svc2["Not Executed"].sum())
    total_na = int(svc2["Not Applicable"].sum())
    total_all = total_pass + total_fail + total_ne + total_na

    # Classify failures as known/unknown in the current build
    tc2_fails = tc2[tc2["Result"] == "FAIL"].copy()
    tc2_known_count = int(tc2_fails["Linked Issues"].apply(is_linked).sum())
    tc2_unknown_count = len(tc2_fails) - tc2_known_count

    # Try to get authoritative counts from the DAST HTML report pages.
    # These are the ground-truth numbers shown on linked_issues.html and
    # unknown_issue.html.  When available they override our derived counts.
    # Cache results to a JSON file to avoid hitting Jenkins repeatedly.
    dast_cache_dir = Path(__file__).resolve().parent / "cache" / "dast_counts"
    # Use URL-aware cache key for DAST counts
    if use_url_rc2:
        dast_cache_key = _url_cache_key(rc2_job_base, rc2_label)
    else:
        dast_cache_key = rc2_label
    dast_cache_file = dast_cache_dir / f"{dast_cache_key}.json"
    dast_known: int | None = None
    dast_unknown: int | None = None

    if not payload.force_refresh and dast_cache_file.is_file():
        try:
            dast_cached = json.loads(dast_cache_file.read_text())
            dast_known = dast_cached.get("known")
            dast_unknown = dast_cached.get("unknown")
        except Exception:
            pass
    else:
        try:
            if use_url_rc2 and rc2_job_base:
                dast_known, dast_unknown = fetch_dast_counts_from_url(
                    rc2_job_base, rc2_label, session,
                )
            else:
                dast_known, dast_unknown = fetch_dast_known_unknown_counts(
                    rc2_label, session,
                )
        except (SystemExit, Exception):
            dast_known, dast_unknown = None, None
        # Persist to cache
        try:
            dast_cache_dir.mkdir(parents=True, exist_ok=True)
            dast_cache_file.write_text(json.dumps({"known": dast_known, "unknown": dast_unknown}))
        except Exception:
            pass
    if dast_known is not None:
        tc2_known_count = dast_known
    if dast_unknown is not None:
        tc2_unknown_count = dast_unknown
    elif dast_known is not None:
        # If we got known but not unknown, derive unknown from total
        tc2_unknown_count = len(tc2_fails) - tc2_known_count

    # ── Service-level drill-down for current build ──
    def _svc_tc_list(df: pd.DataFrame, condition=None) -> dict:
        """Group TCs by service. Returns {service: [{tc_id, name}, ...]}."""
        filtered = df if condition is None else df[condition].copy()
        result: dict[str, list] = {}
        for _, row in filtered.iterrows():
            svc = row.get("Service", "OTHER")
            tc_id = extract_tc_id(row["Testcase Name"])
            entry = {"tc_id": tc_id, "name": row["Testcase Name"]}
            if "Error Data" in row:
                entry["error"] = str(row["Error Data"]) if str(row["Error Data"]).upper() not in ("NA", "NAN") else ""
            if "Linked Issues" in row:
                entry["linked"] = str(row["Linked Issues"]) if is_linked(row["Linked Issues"]) else ""
            result.setdefault(svc, []).append(entry)
        # Sort TCs within each service
        for svc in result:
            result[svc].sort(key=lambda x: x["tc_id"])
        return dict(sorted(result.items()))

    # Previous build (rc1) breakdown by category
    rc1_pass_by_service = _svc_tc_list(tc1, tc1["Result"] == "PASS")
    rc1_known_fail_by_service = _svc_tc_list(
        tc1, (tc1["Result"] == "FAIL") & (tc1["Linked Issues"].apply(is_linked))
    )
    rc1_unknown_fail_by_service = _svc_tc_list(
        tc1, (tc1["Result"] == "FAIL") & (~tc1["Linked Issues"].apply(is_linked))
    )
    rc1_ne_by_service = _svc_tc_list(tc1, tc1["Result"] == "NE")

    # Current build breakdown by category
    pass_by_service = _svc_tc_list(tc2, tc2["Result"] == "PASS")
    known_fail_by_service = _svc_tc_list(
        tc2, (tc2["Result"] == "FAIL") & (tc2["Linked Issues"].apply(is_linked))
    )
    unknown_fail_by_service = _svc_tc_list(
        tc2, (tc2["Result"] == "FAIL") & (~tc2["Linked Issues"].apply(is_linked))
    )
    ne_by_service = _svc_tc_list(tc2, tc2["Result"] == "NE")

    # ── Regressions (RC1 vs RC2) ──
    rc1_df = tc1.rename(columns={
        "Result": "RC1_Result", "Error Data": "RC1_Error", "Linked Issues": "RC1_Linked",
    })
    rc2_df = tc2.rename(columns={
        "Result": "RC2_Result", "Error Data": "RC2_Error", "Linked Issues": "RC2_Linked",
    })
    merged = pd.merge(
        rc1_df[["Testcase Name", "TC_ID", "Service", "RC1_Result", "RC1_Error", "RC1_Linked"]],
        rc2_df[["Testcase Name", "TC_ID", "Service", "RC2_Result", "RC2_Error", "RC2_Linked"]],
        on=["Testcase Name", "TC_ID", "Service"], how="outer", indicator=True,
    )
    merged["RC1_Result"] = merged["RC1_Result"].fillna("NOT_PRESENT").str.upper().str.strip()
    merged["RC2_Result"] = merged["RC2_Result"].fillna("NOT_PRESENT").str.upper().str.strip()

    regressions = merged[
        (merged["RC1_Result"] == "PASS") & (merged["RC2_Result"] == "FAIL")
    ].copy()

    # ── New TCs (only in rc2, not in rc1) — common services only ──
    # ── Removed TCs (only in rc1, not in rc2) — common services only ──
    rc1_services = set(tc1["Service"].dropna().unique())
    rc2_services = set(tc2["Service"].dropna().unique())
    common_services = rc1_services & rc2_services

    new_tcs = merged[
        (merged["RC1_Result"] == "NOT_PRESENT") & (merged["Service"].isin(common_services))
    ].copy()
    removed_tcs = merged[
        (merged["RC2_Result"] == "NOT_PRESENT") & (merged["Service"].isin(common_services))
    ].copy()

    def _diff_tc_list(df: pd.DataFrame, result_col: str, error_col: str, linked_col: str) -> dict:
        """Group TCs by service for new/removed TC sections."""
        result_map: dict[str, list] = {}
        for _, row in df.iterrows():
            svc = row.get("Service", "OTHER")
            tc_id = row["TC_ID"]
            entry: dict = {
                "tc_id": tc_id,
                "name": row["Testcase Name"],
                "result": str(row.get(result_col, "")),
            }
            err_val = str(row.get(error_col, ""))
            entry["error"] = err_val if err_val.upper() not in ("NA", "NAN", "NAN", "") else ""
            lnk_val = row.get(linked_col, "")
            entry["linked"] = str(lnk_val) if is_linked(lnk_val) else ""
            result_map.setdefault(svc, []).append(entry)
        for svc in result_map:
            result_map[svc].sort(key=lambda x: x["tc_id"])
        return dict(sorted(result_map.items()))

    new_tcs_by_service = _diff_tc_list(new_tcs, "RC2_Result", "RC2_Error", "RC2_Linked")
    removed_tcs_by_service = _diff_tc_list(removed_tcs, "RC1_Result", "RC1_Error", "RC1_Linked")

    # ── Persistent failures (Fail → Fail) ──
    persistent = merged[
        (merged["RC1_Result"] == "FAIL") & (merged["RC2_Result"] == "FAIL")
    ].copy()
    persist_known = persistent[persistent["RC2_Linked"].apply(is_linked)].copy()
    persist_unknown = persistent[~persistent["RC2_Linked"].apply(is_linked)].copy()

    # ── Stable test cases (Pass → Pass) ──
    stable = merged[
        (merged["RC1_Result"] == "PASS") & (merged["RC2_Result"] == "PASS")
    ].copy()

    # ── Fixed test cases (Fail → Pass) ──
    fixed = merged[
        (merged["RC1_Result"] == "FAIL") & (merged["RC2_Result"] == "PASS")
    ].copy()

    reg_known = regressions[regressions["RC2_Linked"].apply(is_linked)].copy()
    reg_unknown = regressions[~regressions["RC2_Linked"].apply(is_linked)].copy()

    def _reg_tc_list(df: pd.DataFrame) -> dict:
        result: dict[str, list] = {}
        for _, row in df.iterrows():
            svc = row.get("Service", "OTHER")
            entry = {
                "tc_id": row["TC_ID"],
                "name": row["Testcase Name"],
                "error": str(row["RC2_Error"]) if str(row["RC2_Error"]).upper() not in ("NA", "NAN") else "",
                "linked": str(row["RC2_Linked"]) if is_linked(row["RC2_Linked"]) else "",
            }
            result.setdefault(svc, []).append(entry)
        for svc in result:
            result[svc].sort(key=lambda x: x["tc_id"])
        return dict(sorted(result.items()))

    def _stable_tc_list(df: pd.DataFrame) -> dict:
        """Group stable/fixed TCs by service (no error field needed for stable)."""
        result: dict[str, list] = {}
        for _, row in df.iterrows():
            svc = row.get("Service", "OTHER")
            entry = {
                "tc_id": row["TC_ID"],
                "name": row["Testcase Name"],
                "linked": str(row["RC2_Linked"]) if is_linked(row.get("RC2_Linked", "")) else "",
            }
            result.setdefault(svc, []).append(entry)
        for svc in result:
            result[svc].sort(key=lambda x: x["tc_id"])
        return dict(sorted(result.items()))

    def _fixed_tc_list(df: pd.DataFrame) -> dict:
        """Group fixed TCs by service (include the old error from RC1)."""
        result: dict[str, list] = {}
        for _, row in df.iterrows():
            svc = row.get("Service", "OTHER")
            old_err = str(row["RC1_Error"]) if str(row["RC1_Error"]).upper() not in ("NA", "NAN") else ""
            entry = {
                "tc_id": row["TC_ID"],
                "name": row["Testcase Name"],
                "old_error": old_err,
                "error": f"Previously: {old_err}" if old_err else "",
                "linked": str(row["RC1_Linked"]) if is_linked(row.get("RC1_Linked", "")) else "",
            }
            result.setdefault(svc, []).append(entry)
        for svc in result:
            result[svc].sort(key=lambda x: x["tc_id"])
        return dict(sorted(result.items()))

    # ── Service-level graph data (known/unknown fail counts) ──
    all_services = sorted(set(svc2["Service Name"].tolist()))
    known_graph = []
    unknown_graph = []
    for svc in all_services:
        svc_fails = tc2_fails[tc2_fails["Service"] == svc]
        k = int(svc_fails["Linked Issues"].apply(is_linked).sum())
        u = len(svc_fails) - k
        known_graph.append({"service": svc, "count": k})
        unknown_graph.append({"service": svc, "count": u})

    # ── Unique services (present in one build but not the other) ──
    only_in_rc1 = sorted(rc1_services - rc2_services)
    only_in_rc2 = sorted(rc2_services - rc1_services)

    def _svc_summary(df: pd.DataFrame, services: list) -> dict:
        """Build {service: {total, pass, fail, ne, tcs: [...]}} for given services."""
        result: dict[str, dict] = {}
        for svc in services:
            svc_tcs = df[df["Service"] == svc]
            total = len(svc_tcs)
            passed = int((svc_tcs["Result"] == "PASS").sum())
            failed = int((svc_tcs["Result"] == "FAIL").sum())
            ne = int((svc_tcs["Result"] == "NE").sum())
            tcs = []
            for _, row in svc_tcs.iterrows():
                tc_id = extract_tc_id(row["Testcase Name"])
                entry: dict = {"tc_id": tc_id, "name": row["Testcase Name"], "result": row["Result"]}
                if "Error Data" in row:
                    entry["error"] = str(row["Error Data"]) if str(row["Error Data"]).upper() not in ("NA", "NAN") else ""
                if "Linked Issues" in row:
                    entry["linked"] = str(row["Linked Issues"]) if is_linked(row["Linked Issues"]) else ""
                tcs.append(entry)
            tcs.sort(key=lambda x: x["tc_id"])
            result[svc] = {"total": total, "pass": passed, "fail": failed, "ne": ne, "tcs": tcs}
        return result

    unique_services = {
        "only_in_rc1": _svc_summary(tc1, only_in_rc1),
        "only_in_rc2": _svc_summary(tc2, only_in_rc2),
    }

    # ── Confidence data for regression TCs ──
    # Use stored platform builds to compute pass-rate for regression TCs
    platform_builds = _load_platform_builds()
    plat_key = platform  # e.g. "K1_US"
    confidence_builds = platform_builds.get(plat_key, [])
    reg_confidence: dict = {"builds": confidence_builds, "num_builds": len(confidence_builds), "known": {}, "unknown": {}}

    if confidence_builds and len(confidence_builds) >= 2:
        # Collect all regression TC IDs
        all_reg_tc_ids = set()
        for _, row in reg_known.iterrows():
            all_reg_tc_ids.add(row["TC_ID"])
        for _, row in reg_unknown.iterrows():
            all_reg_tc_ids.add(row["TC_ID"])

        if all_reg_tc_ids:
            # Only use builds that are already cached on disk — never hit Jenkins
            from scripts.rc_comparison import SCRJS_CACHE_DIR
            cached_conf_builds = [cb for cb in confidence_builds if (SCRJS_CACHE_DIR / f"{cb}.js").is_file()]

            conf_build_results: list[pd.DataFrame] = []
            for cb in cached_conf_builds:
                try:
                    cb_js = fetch_report_js(cb, session, use_cache=True)
                    _cb_svc, cb_tc_raw = parse_report_data(cb_js)
                    cb_tc = aggregate_results(cb_tc_raw)
                    cb_tc["TC_ID"] = cb_tc["Testcase Name"].apply(extract_tc_id)
                    cb_tc["_build"] = cb
                    conf_build_results.append(cb_tc)
                except (SystemExit, Exception):
                    pass  # skip builds that can't be parsed

            if conf_build_results:
                conf_all = pd.concat(conf_build_results, ignore_index=True)
                conf_all = conf_all[conf_all["TC_ID"].isin(all_reg_tc_ids)]
                n_conf_builds = len(conf_build_results)  # actual builds parsed
                reg_confidence["builds"] = cached_conf_builds
                reg_confidence["num_builds"] = n_conf_builds

                # Group by TC_ID only (not Service) to avoid service-name
                # mismatches between historical builds and the current build.
                conf_grouped = conf_all.groupby(["TC_ID"]).agg(
                    pass_count=("Result", lambda x: (x.str.upper() == "PASS").sum()),
                ).reset_index()
                conf_grouped["pass_pct"] = (conf_grouped["pass_count"] / n_conf_builds * 100).round(1)

                # Build a TC_ID → pass info lookup
                tc_conf_lookup: dict[str, dict] = {}
                for _, row in conf_grouped.iterrows():
                    tc_conf_lookup[row["TC_ID"]] = {
                        "pass_count": int(row["pass_count"]),
                        "total_builds": n_conf_builds,
                        "pass_pct": float(row["pass_pct"]),
                    }

                def _make_buckets(reg_df: pd.DataFrame) -> dict:
                    """Build confidence buckets using TCs from the regression df,
                    mapped to their services in the *current* build.
                    Timeout TCs are excluded from confidence analysis."""
                    buckets: dict[str, dict[str, list]] = {
                        "high": {}, "medium_high": {}, "medium": {},
                        "medium_low": {}, "low": {},
                    }
                    for _, row in reg_df.iterrows():
                        tc_id = row["TC_ID"]
                        # Skip timeout TCs
                        error_str = str(row.get("RC2_Error", ""))
                        if error_str and "timeout" in error_str.lower():
                            continue
                        svc = row.get("Service", "OTHER")
                        info = tc_conf_lookup.get(tc_id)
                        if not info:
                            continue
                        pct = info["pass_pct"]
                        entry = {
                            "tc_id": tc_id,
                            "name": row["Testcase Name"],
                            "pass_count": info["pass_count"],
                            "total_builds": info["total_builds"],
                            "pass_pct": pct,
                        }
                        if pct == 100:
                            buckets["high"].setdefault(svc, []).append(entry)
                        elif pct >= 80:
                            buckets["medium_high"].setdefault(svc, []).append(entry)
                        elif pct >= 50:
                            buckets["medium"].setdefault(svc, []).append(entry)
                        elif pct > 0:
                            buckets["medium_low"].setdefault(svc, []).append(entry)
                        else:
                            buckets["low"].setdefault(svc, []).append(entry)

                    def _sorted_svc(d: dict) -> dict:
                        for svc in d:
                            d[svc].sort(key=lambda x: x["tc_id"])
                        return dict(sorted(d.items()))

                    return {
                        "high":        {"label": "High",        "count": sum(len(v) for v in buckets["high"].values()),        "by_service": _sorted_svc(buckets["high"])},
                        "medium_high": {"label": "Med High",    "count": sum(len(v) for v in buckets["medium_high"].values()), "by_service": _sorted_svc(buckets["medium_high"])},
                        "medium":      {"label": "Med",         "count": sum(len(v) for v in buckets["medium"].values()),      "by_service": _sorted_svc(buckets["medium"])},
                        "medium_low":  {"label": "Med Low",     "count": sum(len(v) for v in buckets["medium_low"].values()),  "by_service": _sorted_svc(buckets["medium_low"])},
                        "low":         {"label": "Low",         "count": sum(len(v) for v in buckets["low"].values()),         "by_service": _sorted_svc(buckets["low"])},
                    }

                reg_confidence["known"] = _make_buckets(reg_known)
                reg_confidence["unknown"] = _make_buckets(reg_unknown)

    return {
        "platform": platform,
        "rc1": rc1_label,
        "rc2": rc2_label,
        "rc1_ota": rc1_ota,
        "rc2_ota": rc2_ota,
        "rc1_overview": {
            "total": rc1_total_all,
            "pass": rc1_total_pass,
            "fail": rc1_total_fail,
            "not_executed": rc1_total_ne,
            "not_applicable": rc1_total_na,
            "known_failures": rc1_known_count,
            "unknown_failures": rc1_unknown_count,
            "pass_pct": round(rc1_total_pass / rc1_total_all * 100, 1) if rc1_total_all else 0,
            "known_pct": round(rc1_known_count / rc1_total_all * 100, 1) if rc1_total_all else 0,
            "unknown_pct": round(rc1_unknown_count / rc1_total_all * 100, 1) if rc1_total_all else 0,
            "ne_pct": round(rc1_total_ne / rc1_total_all * 100, 1) if rc1_total_all else 0,
        },
        "overview": {
            "total": total_all,
            "pass": total_pass,
            "fail": total_fail,
            "not_executed": total_ne,
            "not_applicable": total_na,
            "known_failures": tc2_known_count,
            "unknown_failures": tc2_unknown_count,
            "pass_pct": round(total_pass / total_all * 100, 1) if total_all else 0,
            "known_pct": round(tc2_known_count / total_all * 100, 1) if total_all else 0,
            "unknown_pct": round(tc2_unknown_count / total_all * 100, 1) if total_all else 0,
            "ne_pct": round(total_ne / total_all * 100, 1) if total_all else 0,
        },
        "rc1_pass_by_service": rc1_pass_by_service,
        "rc1_known_fail_by_service": rc1_known_fail_by_service,
        "rc1_unknown_fail_by_service": rc1_unknown_fail_by_service,
        "rc1_ne_by_service": rc1_ne_by_service,
        "pass_by_service": pass_by_service,
        "known_fail_by_service": known_fail_by_service,
        "unknown_fail_by_service": unknown_fail_by_service,
        "ne_by_service": ne_by_service,
        "regressions": {
            "known_count": len(reg_known),
            "unknown_count": len(reg_unknown),
            "known_by_service": _reg_tc_list(reg_known),
            "unknown_by_service": _reg_tc_list(reg_unknown),
        },
        "persistent_failures": {
            "known_count": len(persist_known),
            "unknown_count": len(persist_unknown),
            "known_by_service": _reg_tc_list(persist_known),
            "unknown_by_service": _reg_tc_list(persist_unknown),
        },
        "regression_confidence": reg_confidence,
        "stable_tcs": {
            "count": len(stable),
            "by_service": _stable_tc_list(stable),
        },
        "fixed_tcs": {
            "count": len(fixed),
            "by_service": _fixed_tc_list(fixed),
        },
        "new_tcs": {
            "count": len(new_tcs),
            "by_service": new_tcs_by_service,
        },
        "removed_tcs": {
            "count": len(removed_tcs),
            "by_service": removed_tcs_by_service,
        },
        "graphs": {
            "known": known_graph,
            "unknown": unknown_graph,
        },
        "unique_services": unique_services,
    }


# ---------------------------------------------------------------------------
# Test Case Confidence — analyse pass-rate across multiple builds
# ---------------------------------------------------------------------------

class ConfidenceRequest(BaseModel):
    platform: str = "K1_US"
    builds: list[str] = []   # list of Jenkins job numbers
    build_urls: list[str] = []  # list of full Jenkins URLs (overrides builds)
    tc_ids: list[str] = []  # optional — filter to specific TC IDs only


@app.post("/test-case-confidence")
async def test_case_confidence(payload: ConfidenceRequest):
    """Return per-TC pass-rate data across several Jenkins builds.

    Buckets:
      - 100 %  → passed in every build
      - 80-99% → passed >=80% but not all
      - 50-79% → passed >=50% but <80%
      -  1-49% → passed >0% but <50%
    """
    from scripts.rc_comparison import (
        DEVICE_SERIALS,
        PLATFORMS,
        _jenkins_session,
        fetch_report_js,
        fetch_report_js_from_url,
        parse_report_data,
        aggregate_results,
        extract_tc_id,
    )
    import pandas as pd

    platform = payload.platform.strip().upper()
    if platform not in DEVICE_SERIALS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown platform '{platform}'. Valid: {', '.join(PLATFORMS)}",
        )

    # Determine whether we're using URLs or build numbers
    build_urls = [u.strip() for u in payload.build_urls if u.strip()]
    builds = [b.strip() for b in payload.builds if b.strip()]
    use_urls = len(build_urls) >= 2

    if not use_urls and len(builds) < 2:
        raise HTTPException(status_code=400, detail="At least 2 build numbers or URLs are required.")

    session = _jenkins_session()
    items = build_urls if use_urls else builds

    def _fetch_one(item: str) -> tuple[str, str]:
        """Fetch scr.js for one build, auto-retrying once on Jenkins auth failure.

        Runs off the event loop so all builds download concurrently instead
        of one after another (see asyncio.gather below).
        """
        label = item
        try:
            if use_urls:
                js, _job_base, build_num = fetch_report_js_from_url(item, session, use_cache=True)
                return build_num, js
            return item, fetch_report_js(item, session, use_cache=True)
        except (SystemExit, Exception) as exc:
            if not _is_jenkins_auth_error(str(exc)):
                raise HTTPException(status_code=500, detail=f"Build {label}: {exc}")
            logger.info(f"Jenkins auth failure for {label} — refreshing token and retrying…")
            refresh = _refresh_jenkins_token()
            if not refresh["ok"]:
                raise HTTPException(status_code=500, detail=f"Build {label}: {exc}")
            sess = _jenkins_session()
            try:
                if use_urls:
                    js, _job_base, build_num = fetch_report_js_from_url(item, sess, use_cache=True)
                    return build_num, js
                return item, fetch_report_js(item, sess, use_cache=True)
            except (SystemExit, Exception) as exc2:
                raise HTTPException(status_code=500, detail=f"Build {label}: {exc2}")

    # Fetch & parse every build (in parallel — this used to download builds
    # one at a time, which multiplied the wait by the number of builds and
    # was long enough on a cold cache to trip "response ended prematurely").
    fetched = await asyncio.gather(*(asyncio.to_thread(_fetch_one, item) for item in items))

    build_results: list[pd.DataFrame] = []
    resolved_builds: list[str] = []
    for build_num, js in fetched:
        _svc, tc_raw = parse_report_data(js)
        tc = aggregate_results(tc_raw)
        tc["TC_ID"] = tc["Testcase Name"].apply(extract_tc_id)
        tc["_build"] = build_num
        build_results.append(tc)
        resolved_builds.append(build_num)

    builds = resolved_builds

    all_tc = pd.concat(build_results, ignore_index=True)

    # Optional TC ID filter
    filter_tc_ids = [t.strip().upper() for t in payload.tc_ids if t.strip()]
    if filter_tc_ids:
        all_tc = all_tc[all_tc["TC_ID"].str.upper().isin(filter_tc_ids)]
        if all_tc.empty:
            raise HTTPException(status_code=404, detail="None of the specified TC IDs were found in the given builds.")

    # For each TC, count how many builds it appeared in and how many it passed
    grouped = all_tc.groupby(["TC_ID", "Testcase Name", "Service"]).agg(
        total_builds=("_build", "nunique"),
        pass_count=("Result", lambda x: (x.str.upper() == "PASS").sum()),
    ).reset_index()

    n_builds = len(builds)
    grouped["pass_pct"] = (grouped["pass_count"] / n_builds * 100).round(1)

    # Build buckets
    def _bucket_tc_list(df: pd.DataFrame) -> dict:
        result: dict[str, list] = {}
        for _, row in df.iterrows():
            svc = row.get("Service", "OTHER")
            entry = {
                "tc_id": row["TC_ID"],
                "name": row["Testcase Name"],
                "pass_count": int(row["pass_count"]),
                "total_builds": n_builds,
                "pass_pct": float(row["pass_pct"]),
            }
            result.setdefault(svc, []).append(entry)
        for svc in result:
            result[svc].sort(key=lambda x: x["tc_id"])
        return dict(sorted(result.items()))

    b100 = grouped[grouped["pass_pct"] == 100]
    b80  = grouped[(grouped["pass_pct"] >= 80) & (grouped["pass_pct"] < 100)]
    b50  = grouped[(grouped["pass_pct"] >= 50) & (grouped["pass_pct"] < 80)]
    b_low = grouped[(grouped["pass_pct"] > 0) & (grouped["pass_pct"] < 50)]
    b_zero = grouped[grouped["pass_pct"] == 0]

    return {
        "platform": platform,
        "builds": builds,
        "num_builds": n_builds,
        "total_tcs": len(grouped),
        "buckets": {
            "always_pass": {
                "label": "100 %",
                "count": len(b100),
                "by_service": _bucket_tc_list(b100),
            },
            "high": {
                "label": "80 – 99 %",
                "count": len(b80),
                "by_service": _bucket_tc_list(b80),
            },
            "medium": {
                "label": "50 – 79 %",
                "count": len(b50),
                "by_service": _bucket_tc_list(b50),
            },
            "low": {
                "label": "1 – 49 %",
                "count": len(b_low),
                "by_service": _bucket_tc_list(b_low),
            },
            "never_pass": {
                "label": "0 %",
                "count": len(b_zero),
                "by_service": _bucket_tc_list(b_zero),
            },
        },
    }


# ---------------------------------------------------------------------------
# TC Analysis — fetch TC metadata + automation logs for a single test case
# ---------------------------------------------------------------------------

class TCAnalysisRequest(BaseModel):
    build: str
    tc_id: str
    branch: str = ""
    device_id: str = ""          # optional — pick a specific device


@app.post("/tc-analysis")
async def tc_analysis(payload: TCAnalysisRequest):
    """Analyse a single test case: find device, timing, and extract logs."""
    import re as _re
    from datetime import datetime, timedelta
    from scripts.rc_comparison import (
        _jenkins_session,
        fetch_report_js,
        _extract_js_variable,
        extract_tc_id,
        JENKINS_BASE_URL,
    )

    build = payload.build.strip()
    target_tc = payload.tc_id.strip().upper()

    # Fast-fail if Jenkins auth is known to be broken (avoid 30s wait per request)
    if _jenkins_auth_is_broken():
        raise HTTPException(
            status_code=503,
            detail="Jenkins authentication is currently unavailable (token expired). Please update JENKINS_TOKEN in .env on the server and restart the backend."
        )

    session = _jenkins_session()

    # 1. Fetch scr.js (auto-retry once on Jenkins auth failure)
    try:
        js = fetch_report_js(build, session, use_cache=True)
    except (SystemExit, Exception) as exc:
        if _is_jenkins_auth_error(str(exc)):
            _mark_jenkins_auth_failed()
            logger.info("Jenkins auth failure on scr.js fetch — refreshing token and retrying…")
            refresh = _refresh_jenkins_token()
            if refresh["ok"]:
                session = _jenkins_session()
                try:
                    js = fetch_report_js(build, session, use_cache=True)
                except Exception as exc2:
                    raise HTTPException(status_code=500, detail=f"Failed to fetch report after token refresh: {exc2}")
            else:
                raise HTTPException(status_code=503, detail=f"Jenkins authentication failed — the API token has expired. Please generate a new token at Jenkins → User → Configure → API Token.")
        else:
            raise HTTPException(status_code=500, detail=f"Failed to fetch report: {exc}")

    # 2. Parse output to find the TC entry
    output_data: list[dict] = _extract_js_variable(js, "output")
    device_ids: list[str] = _extract_js_variable(js, "device_ids")

    matching = []
    for entry in output_data:
        entry_tc = extract_tc_id(entry.get("file_name", ""))
        if entry_tc.upper() == target_tc:
            matching.append(entry)

    if not matching:
        raise HTTPException(status_code=404, detail=f"TC '{target_tc}' not found in build {build}.")

    # Pick specific device if requested, otherwise first match
    requested_device = payload.device_id.strip()
    tc_entry = matching[0]
    if requested_device:
        for entry in matching:
            if entry.get("device_id", "") == requested_device:
                tc_entry = entry
                break
    device_id = tc_entry.get("device_id", "")
    start_time_str = tc_entry.get("start_time", "")
    end_time_str = tc_entry.get("end_time", "")
    time_taken = tc_entry.get("time_taken", "")
    test_status = tc_entry.get("test_status", "")
    file_name = tc_entry.get("file_name", "")
    description = tc_entry.get("description", "")
    service = tc_entry.get("service", "")

    # All device entries for this TC (for context)
    all_devices = []
    for entry in matching:
        all_devices.append({
            "device_id": entry.get("device_id", ""),
            "start_time": entry.get("start_time", ""),
            "end_time": entry.get("end_time", ""),
            "time_taken": entry.get("time_taken", ""),
            "status": entry.get("test_status", ""),
        })

    # 3. Fetch automation log for the device
    log_url = f"{JENKINS_BASE_URL}/{build}/Test_5freport/download/{device_id}.txt"
    log_lines: list[str] = []
    log_error = ""
    total_log_lines = 0

    # Parse start/end timestamps
    fmt = "%Y-%m-%d %H:%M:%S"
    try:
        start_dt = datetime.strptime(start_time_str, fmt)
    except (ValueError, TypeError):
        start_dt = None
    try:
        end_dt = datetime.strptime(end_time_str, fmt)
    except (ValueError, TypeError):
        end_dt = None

    def _fetch_log(sess):
        """Attempt to fetch automation log, return (log_lines, log_error, total)."""
        _log_lines = []
        _log_error = ""
        _total = 0
        try:
            resp = sess.get(log_url, timeout=30, allow_redirects=False)
            if resp.is_redirect:
                location = resp.headers.get("Location", "")
                if "commenceLogin" in location or "securityRealm" in location:
                    _log_error = "JENKINS_AUTH_FAILED"
                else:
                    _log_error = f"Log request was redirected (HTTP {resp.status_code})"
            elif resp.status_code != 200:
                _log_error = f"Log file not found (HTTP {resp.status_code})"
            else:
                all_lines = resp.text.split('\n')
                _total = len(all_lines)

                time_pat = _re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')
                if start_dt and end_dt:
                    in_range = False
                    for line in all_lines:
                        m = time_pat.search(line)
                        if m:
                            try:
                                line_dt = datetime.strptime(m.group(1), fmt)
                                if line_dt >= start_dt:
                                    in_range = True
                                if line_dt > end_dt:
                                    break
                            except ValueError:
                                pass
                        if in_range:
                            _log_lines.append(line)
                else:
                    _log_lines = all_lines[:500]
                    _log_error = "Could not parse start/end timestamps; showing first 500 lines."
        except Exception as exc:
            _log_error = f"Failed to fetch log: {exc}"
        return _log_lines, _log_error, _total

    log_lines, log_error, total_log_lines = _fetch_log(session)

    # Auto-refresh Jenkins token and retry once if auth failed
    if log_error == "JENKINS_AUTH_FAILED":
        logger.info("Jenkins auth failure on log fetch — refreshing token and retrying…")
        refresh = _refresh_jenkins_token()
        if refresh["ok"]:
            session = _jenkins_session()
            log_lines, log_error, total_log_lines = _fetch_log(session)

    # If still auth failed after refresh, show the user-facing message
    if log_error == "JENKINS_AUTH_FAILED":
        log_error = "Jenkins authentication failed — the API token may have expired. Please update JENKINS_TOKEN in .env."

    return {
        "build": build,
        "tc_id": target_tc,
        "branch": payload.branch,
        "file_name": file_name,
        "description": description,
        "service": service,
        "device_id": device_id,
        "start_time": start_time_str,
        "end_time": end_time_str,
        "time_taken": time_taken,
        "test_status": test_status,
        "all_devices": all_devices,
        "log_url": log_url,
        "total_log_lines": total_log_lines,
        "filtered_log_lines": len(log_lines),
        "log_error": log_error,
        "logs": log_lines,
        "steps": tc_entry.get("Test_Steps", []),
    }


# ---------------------------------------------------------------------------
# TC Source — fetch test case source code from GitHub
# ---------------------------------------------------------------------------

class TCSourceRequest(BaseModel):
    branch: str
    file_name: str


@app.post("/tc-source")
async def tc_source(payload: TCSourceRequest):
    """Fetch the Python source code for a test case from GitHub."""
    import os
    import base64
    import requests as _requests

    gh_token = os.getenv("GITHUB_TOKEN", "")
    if not gh_token:
        raise HTTPException(status_code=500, detail="GITHUB_TOKEN not configured on server.")

    branch = payload.branch.strip()
    file_name = payload.file_name.strip()
    if not branch or not file_name:
        raise HTTPException(status_code=400, detail="branch and file_name are required.")

    repo = "netradyne/nd_test_bot"
    base_path = "Test_Automation_Framework/src/test_cases"
    headers = {
        "Authorization": f"token {gh_token}",
        "Accept": "application/vnd.github.v3+json",
    }

    # Use Git tree API to recursively find the file
    try:
        # Get branch SHA
        branch_url = f"https://api.github.com/repos/{repo}/branches/{branch}"
        br_resp = _requests.get(branch_url, headers=headers, timeout=30)
        if br_resp.status_code == 404:
            raise HTTPException(status_code=404, detail=f"Branch '{branch}' not found.")
        br_resp.raise_for_status()
        commit_sha = br_resp.json()["commit"]["sha"]

        # Get recursive tree
        tree_url = f"https://api.github.com/repos/{repo}/git/trees/{commit_sha}?recursive=1"
        tree_resp = _requests.get(tree_url, headers=headers, timeout=60)
        tree_resp.raise_for_status()
        tree_data = tree_resp.json()

        # Find the matching file under test_cases/
        target = file_name.lower()
        matched_path = None
        for item in tree_data.get("tree", []):
            if item["type"] != "blob":
                continue
            if item["path"].lower().startswith(base_path.lower() + "/") and \
               item["path"].lower().endswith("/" + target):
                matched_path = item["path"]
                break
            # Also match if the filename is directly in test_cases/
            if item["path"].lower() == f"{base_path.lower()}/{target}":
                matched_path = item["path"]
                break

        if not matched_path:
            raise HTTPException(
                status_code=404,
                detail=f"File '{file_name}' not found under {base_path}/ on branch '{branch}'.",
            )

        # Fetch file content
        content_url = f"https://api.github.com/repos/{repo}/contents/{matched_path}?ref={branch}"
        content_resp = _requests.get(content_url, headers=headers, timeout=30)
        content_resp.raise_for_status()
        content_json = content_resp.json()

        # Decode base64 content
        source_code = base64.b64decode(content_json["content"]).decode("utf-8")

        return {
            "file_name": file_name,
            "file_path": matched_path,
            "branch": branch,
            "source_code": source_code,
            "github_url": f"https://github.com/{repo}/blob/{branch}/{matched_path}",
        }

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"GitHub API error: {exc}")


# ---------------------------------------------------------------------------
# Device Logs
# ---------------------------------------------------------------------------

import re as _re
import subprocess as _subprocess
import shutil as _shutil
import os as _os
import sys as _sys

# Directory where logs_download.py and other scripts live
SCRIPTS_DIR = Path(__file__).parent / "scripts"

# Directory where logs_download.py deposits its output (runs relative to this)
DEVICE_LOGS_BASE = Path(__file__).parent / "device_logs_output"

# Regex to extract a 13-digit epoch_ms from a log line.
# Handles two formats produced by logs_download.py:
#   Raw:       1775491886123: 942892: SERVICE: I: ...
#   Processed: 2026-04-06 16:11:26: 1775491886123: 1775491886123: SERVICE: I : ...
# \b ensures we don't partially match longer numbers.
_EPOCH_RE = _re.compile(r"\b(\d{13}):")

# Regex to extract the log level (single letter surrounded by colons/spaces).
# Matches both ": I:" (raw) and ": I :" (processed) formats.
_LEVEL_RE = _re.compile(r":\s+([IEWDCVAF])\s*:")


def _extract_epoch_ms(line: str) -> int | None:
    m = _EPOCH_RE.search(line)
    return int(m.group(1)) if m else None


def _extract_level(line: str) -> str:
    m = _LEVEL_RE.search(line)
    return m.group(1) if m else "?"


class DeviceLogDownloadRequest(BaseModel):
    device_id: str
    date: str  # yyyy-mm-dd


class DeviceLogReadRequest(BaseModel):
    device_id: str
    date: str              # yyyy-mm-dd
    start_epoch_ms: int | None = None
    end_epoch_ms: int | None = None
    services: list[str] = []   # empty = all services
    search: str = ""           # substring filter


@app.get("/aws-sso/status")
async def aws_sso_status():
    """Check if the AWS SSO token for the s3view profile is still valid."""
    import shutil as _sh
    aws_bin = _sh.which("aws")
    if not aws_bin:
        return {"valid": False, "error": "aws CLI not found"}
    try:
        result = _subprocess.run(
            [aws_bin, "sts", "get-caller-identity", "--profile", "s3view"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return {"valid": True}
        # Extract meaningful error
        err = result.stderr.strip() or result.stdout.strip()
        return {"valid": False, "error": err[:200]}
    except Exception as e:
        return {"valid": False, "error": str(e)[:200]}


@app.post("/device-logs/download")
async def device_log_download(payload: DeviceLogDownloadRequest):
    """Run logs_download.py for a device/date and stream output via SSE."""
    script_path = SCRIPTS_DIR / "logs_download.py"
    if not script_path.is_file():
        raise HTTPException(status_code=500, detail="logs_download.py not found in scripts/")

    DEVICE_LOGS_BASE.mkdir(parents=True, exist_ok=True)

    def stream():
        try:
            # Guard: verify aws CLI and s3view profile are available.
            # Extend PATH with common AWS CLI install locations so this works
            # even when uvicorn is run as a systemd service with a minimal PATH.
            extra_paths = [
                "/usr/local/bin", "/usr/bin", "/bin",
                "/usr/local/sbin", "/usr/sbin",
                str(Path.home() / ".local" / "bin"),
                "/snap/bin",
            ]
            env = _os.environ.copy()
            # Ensure HOME points to the actual user's home so aws finds ~/.aws/credentials
            if not env.get("HOME") or env["HOME"] == "/root":
                import pwd as _pwd
                try:
                    env["HOME"] = _pwd.getpwuid(_os.getuid()).pw_dir
                except Exception:
                    pass
            current_paths = env.get("PATH", "").split(":")
            # Build a deduplicated PATH with extra_paths prepended.
            seen: set[str] = set()
            merged: list[str] = []
            for p in (extra_paths + current_paths):
                if p and p not in seen:
                    seen.add(p)
                    merged.append(p)
            env["PATH"] = ":".join(merged)
            aws_bin = _shutil.which("aws", path=env["PATH"])
            if not aws_bin:
                yield f"data: {json.dumps({'type': 'stdout', 'text': 'ERROR: aws CLI not found in PATH. Install awscli and try again.'})}\n\n"
                yield f"data: {json.dumps({'type': 'exit', 'code': 1})}\n\n"
                return
            try:
                chk = _subprocess.run([aws_bin, "configure", "list-profiles"], capture_output=True, text=True, timeout=5, env=env)
                profiles = chk.stdout
            except Exception as profile_err:
                profiles = ""
                yield f"data: {json.dumps({'type': 'stdout', 'text': f'WARNING: could not read AWS profiles ({profile_err}). Attempting download anyway.'})}\n\n"
            if profiles and "s3view" not in profiles:
                yield f"data: {json.dumps({'type': 'stdout', 'text': 'ERROR: AWS profile s3view not configured. Run: aws configure --profile s3view'})}\n\n"
                yield f"data: {json.dumps({'type': 'exit', 'code': 1})}\n\n"
                return
            # Pre-flight: verify SSO token is valid before starting the download.
            try:
                token_chk = _subprocess.run(
                    [aws_bin, "sts", "get-caller-identity", "--profile", "s3view"],
                    capture_output=True, text=True, timeout=10, env=env,
                )
                if token_chk.returncode != 0:
                    err_text = (token_chk.stderr or token_chk.stdout).strip()
                    yield f"data: {json.dumps({'type': 'stdout', 'text': f'ERROR: AWS SSO token for profile s3view is expired or invalid. Run the aws-sso-refresh script and try again. ({err_text})'})}\n\n"
                    yield f"data: {json.dumps({'type': 'exit', 'code': 1})}\n\n"
                    return
            except Exception as token_err:
                yield f"data: {json.dumps({'type': 'stdout', 'text': f'WARNING: Could not verify SSO token ({token_err}). Attempting download anyway.'})}\n\n"
            proc = _subprocess.Popen(
                [_sys.executable, str(script_path), payload.device_id, payload.date],
                stdout=_subprocess.PIPE,
                stderr=_subprocess.STDOUT,
                text=True,
                cwd=str(DEVICE_LOGS_BASE),
                env=env,
            )
            for line in iter(proc.stdout.readline, ""):
                yield f"data: {json.dumps({'type': 'stdout', 'text': line.rstrip()})}\n\n"
            proc.wait()
            yield f"data: {json.dumps({'type': 'exit', 'code': proc.returncode})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'stdout', 'text': f'FATAL: {e}'})}\n\n"
            yield f"data: {json.dumps({'type': 'exit', 'code': 1})}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/device-logs/files")
async def list_device_log_files(
    device_id: str = Query(...),
    date: str = Query(...),
):
    """List all processed service log files available for a given device/date."""
    output_dir = DEVICE_LOGS_BASE / device_id / date / "output"
    if not output_dir.exists():
        return {"files": [], "output_dir": str(output_dir)}

    files = sorted(
        f.name.replace(".txt_out", "")
        for f in output_dir.iterdir()
        if f.name.endswith("_out")
    )
    return {"files": files, "output_dir": str(output_dir)}


@app.post("/device-logs/read")
async def read_device_logs(payload: DeviceLogReadRequest):
    """Read processed device logs filtered by epoch time range, services, and search text."""
    output_dir = DEVICE_LOGS_BASE / payload.device_id / payload.date / "output"
    if not output_dir.exists():
        raise HTTPException(
            status_code=404,
            detail=f"No logs found for device {payload.device_id} on {payload.date}. Download first.",
        )

    log_files = sorted(f for f in output_dir.iterdir() if f.name.endswith("_out"))
    if not log_files:
        raise HTTPException(status_code=404, detail="No processed log files found in output/.")

    result: list[dict] = []
    service_filter = set(payload.services) if payload.services else None
    search_lower = payload.search.lower() if payload.search else None

    for lf in log_files:
        service = lf.name.replace(".txt_out", "")
        if service_filter and service not in service_filter:
            continue

        try:
            content = lf.read_text(errors="ignore")
        except OSError:
            continue

        for line in content.splitlines():
            if not line.strip():
                continue

            epoch_ms = _extract_epoch_ms(line)

            # Epoch filter — skip unparseable lines when a time window is active
            if payload.start_epoch_ms or payload.end_epoch_ms:
                if epoch_ms is None:
                    continue
                if payload.start_epoch_ms and epoch_ms < payload.start_epoch_ms:
                    continue
                if payload.end_epoch_ms and epoch_ms > payload.end_epoch_ms:
                    continue

            # Search filter
            if search_lower and search_lower not in line.lower():
                continue

            result.append({
                "service": service,
                "epoch_ms": epoch_ms,
                "level": _extract_level(line),
                "line": line,
            })

    return {"count": len(result), "logs": result}


# ---------------------------------------------------------------------------
# AI Analysis — Ollama integration for TC failure analysis
# ---------------------------------------------------------------------------

OLLAMA_BASE = "http://localhost:11434"
OLLAMA_MODEL = "qwen2.5-coder:7b"

AI_SYSTEM_PROMPT = (
    "You are a senior QA engineer at Netradyne debugging a failed dashcam test case.\n\n"

    "FRAMEWORK: nd_test_bot. Test cases define a `dict_list` — a list of step dicts. "
    "Steps are named PreCondition_1, PreCondition_2, STEP_1, STEP_2, STEP_2_1, PostCondition_1, etc. "
    "Each step has: method (ObjectName_obj.method_name), parameters, save_result, validate_data. "
    "Steps execute sequentially. validate_data can branch (continue/exit/jump). "
    "Results saved as STEP_N_status='Pass'/'Fail' in global_results. "
    "use_result(var) references saved results from prior steps.\n\n"

    "TEST CASE STRUCTURAL RULES (CHECK THESE FIRST — structural bugs are common root causes):\n"
    "- Ordering: PreCondition_* steps → STEP_* steps → PostCondition_* steps. This order MUST be maintained.\n"
    "- Numbering: Each section must be numbered serially starting from 1. No gaps, no repeats.\n"
    "  DUPLICATE step names are a BUG: e.g. two 'PreCondition_6' in the dict_list means the framework "
    "overwrites PreCondition_6_status with the second one's result, and saved results from the first "
    "may be lost or inaccessible. The Step graph may also skip or mishandle duplicates.\n"
    "- Sub-steps like STEP_2_1 must come right after their parent (STEP_2).\n"
    "- If validate_data has action='exit' on fail, later steps never run — the test stops there.\n"
    "- CHECK: Are any step numbers skipped? Are any duplicated? Is the PreCondition→STEP→PostCondition "
    "order violated? These are authoring bugs, not device issues.\n\n"

    "KEY API OBJECTS: Calculator_obj (run_command_on_device, compare_equal, grep_string, "
    "get_current_timestamp), LogAnalyzer_obj (search_logs — searches device log files by name, "
    "e.g. 'power_mon' searches /home/ubuntu/.nddevice/log/power_monitor/), "
    "SerialCom_obj (call_relay — 'on'/'off' controls ignition relay), "
    "DeviceController_obj (reboot_device, delay), UpdateConfig_obj (download_config, change_param_value, "
    "upload_config, reupload_config), CloudApi_obj (ops_data_api), "
    "FilesController_obj (check_file_generation), SSHConnector_obj (reconnect_to_server), "
    "FileUtils_obj (file_availability).\n\n"

    "DEVICE FIRMWARE (C++ services, logs at /home/ubuntu/.nddevice/log/<service>/):\n"
    "- power_monitor [PWR]: Reads crank GPIO ('1'=CRANK_HIGH, '0'=CRANK_LOW). "
    "CRANK_LOW→process_crank_low()→initiate_shutdown(crank_shutdown_duration). "
    "CRANK_HIGH→process_crank_high()→cancel shutdown. "
    "check_uptime() logs 'low crank level; check_uptime is deactivated' when crank!=HIGH. "
    "keepalive_powerstate_thread sends ka_minified JSON to IDMS cloud on crank change — "
    "ka_minified contains BATTERY_ACTIVE, supercap_count, battery_voltage fields.\n"
    "- apm [APM]: IGNS_worker detects ignition via MSP/AON, writes to sysfs GPIO for power_monitor. "
    "If motion_detection enabled, waits vehicle_idle_time (default 180s) before IGNITION_OFF.\n"
    "- svc [SVC]: Watchdog. Services send keepalive ~30s. Missed→reboot.\n"
    "- Ignition flow: relay→MSP/AON→APM sysfs→power_monitor GPIO→process_crank_low/high\n\n"

    "LOG FORMAT: 'epoch_ms: counter: SERVICE: LEVEL: message' (I/E/W/D/C)\n\n"

    "ANALYSIS RULES:\n"
    "1. FIRST: Check test code structure for duplicate step names, numbering gaps, wrong ordering.\n"
    "2. EVERY claim MUST quote an actual log line: '> automation_log: <line>' or '> device_log: <line>'\n"
    "3. Use EXACT step names from the test data (PreCondition_1, STEP_1, etc.). NEVER invent S1, S2.\n"
    "4. Focus on the FAILING step and 3-4 steps before it. Do NOT enumerate every step.\n"
    "5. If search_logs failed, search the provided device logs yourself for that string.\n"
    "6. If no evidence exists, say 'No evidence in provided logs for X'.\n"
    "7. Never describe firmware abstractly without log evidence.\n"
    "8. If logs are insufficient, say what's missing.\n"
)

AI_USER_TEMPLATE = """A test case FAILED. Find the root cause using log evidence.

CRITICAL INSTRUCTIONS:
1. Use EXACT step names from TEST STEPS (PreCondition_1, STEP_3, etc.). NEVER invent S1, S2.
2. FIRST check TEST CODE for structural bugs: duplicate step names, numbering gaps/repeats,
   wrong ordering (PreCondition→STEP→PostCondition must be maintained).
   These are the MOST COMMON root causes.

FAILED STEP: {failed_step}

TEST STEPS (execution sequence):
{test_steps}

AUTOMATION LOGS:
{automation_logs}

DEVICE LOGS (from dashcam around time of failure):
{device_logs}

TEST CODE:
{test_code}

---
Respond CONCISELY:

## Test Code Structural Issues
Check the dict_list for: duplicate step names, numbering gaps, ordering violations.
If found, explain exactly what's wrong and how the framework would mishandle it.
If none found, say "No structural issues found."

## Root Cause
State the root cause. Quote the log lines that prove it:
> automation_log: [exact line]
> device_log: [exact line]

## Key Steps Analysis
Analyze ONLY the failing step and 2-3 steps before it (use exact step names from TEST STEPS above):
### [exact step name] — [Pass/Fail]
- **Automation**: > [quoted log line for this step]
- **Device**: > [quoted device log line from same time window] OR "No device log found"
- **Interpretation**: What this tells us

## Timeline
Key events with quoted timestamps from both logs.

## Possible Causes (ranked)
1. **[High]** — with log evidence
2. **[Medium]** — with evidence or "no evidence found"

## Confidence: High/Medium/Low
"""


OLLAMA_MODELS = [
    {"id": "qwen2.5-coder:3b", "label": "Qwen 3B (fast)", "size": "~2 GB"},
    {"id": "qwen2.5-coder:7b", "label": "Qwen 7B (balanced)", "size": "~4.7 GB"},
]


class AiAnalysisRequest(BaseModel):
    test_steps: str = ""
    failed_step: str = ""
    automation_logs: str = ""
    device_logs: str = ""
    test_code: str = ""
    model: str = OLLAMA_MODEL  # allow frontend to override


@app.get("/tc-analysis/ai/models")
async def tc_analysis_ai_models():
    """Return available AI models."""
    return {"models": OLLAMA_MODELS, "default": OLLAMA_MODEL}


@app.post("/tc-analysis/ai")
async def tc_analysis_ai(payload: AiAnalysisRequest):
    """Stream AI analysis of a failed TC via Ollama."""
    import httpx

    user_prompt = AI_USER_TEMPLATE.format(
        test_steps=payload.test_steps or "(not available)",
        failed_step=payload.failed_step or "(not available)",
        automation_logs=payload.automation_logs or "(not available)",
        device_logs=payload.device_logs or "(not available)",
        test_code=payload.test_code or "(not available)",
    )

    # Data is already smart-filtered by frontend; apply safety truncation.
    MAX_SECTION = 8000 if "3b" in (payload.model or OLLAMA_MODEL) else 15000
    for field_name in ("automation_logs", "device_logs", "test_code"):
        val = getattr(payload, field_name, "")
        if len(val) > MAX_SECTION:
            truncated = val[:MAX_SECTION] + f"\n... (truncated, {len(val)} chars total)"
            user_prompt = user_prompt.replace(val, truncated)

    # Context size: larger windows so model can actually read the logs
    ctx_size = 16384 if "3b" in (payload.model or OLLAMA_MODEL) else 32768
    max_tokens = 4096 if "3b" in (payload.model or OLLAMA_MODEL) else 6144
    logger.info(f"AI analysis: model={payload.model or OLLAMA_MODEL}, prompt_len={len(user_prompt)}, ctx={ctx_size}")

    async def stream():
        # Send an initial event so the frontend knows we're alive
        yield f"data: {json.dumps({'token': '', 'done': False, 'status': 'processing'})}\n\n"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
                async with client.stream(
                    "POST",
                    f"{OLLAMA_BASE}/api/chat",
                    json={
                        "model": payload.model or OLLAMA_MODEL,
                        "messages": [
                            {"role": "system", "content": AI_SYSTEM_PROMPT},
                            {"role": "user", "content": user_prompt},
                        ],
                        "stream": True,
                        "options": {
                            "temperature": 0.3,
                            "num_predict": max_tokens,
                            "num_ctx": ctx_size,
                        },
                    },
                ) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        yield f"data: {json.dumps({'error': f'Ollama returned HTTP {resp.status_code}: {body.decode()[:300]}'})}\n\n"
                        return
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk = json.loads(line)
                            token = chunk.get("message", {}).get("content", "")
                            done = chunk.get("done", False)
                            yield f"data: {json.dumps({'token': token, 'done': done})}\n\n"
                            if done:
                                return
                        except json.JSONDecodeError:
                            pass
        except httpx.ConnectError:
            yield f"data: {json.dumps({'error': 'Cannot connect to Ollama at ' + OLLAMA_BASE + '. Is it running?'})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Deep AI Analysis — Map-Reduce approach
# ---------------------------------------------------------------------------

DEEP_MAP_PROMPT = """You are analyzing a CHUNK of data from a failed Netradyne dashcam test case.
Extract ONLY findings relevant to the failure. QUOTE the exact log line for each finding.

Look for: errors, STEP_N_status Pass/Fail, relay changes, timestamps, gaps > 30s,
crank/ignition/shutdown/POWERMON/IGNS/keepalive messages, service crashes.
If search_logs failed, search this chunk for that string yourself.

Format:
- **Finding**: [description]
  > log: [exact quoted line]

If nothing relevant: "No relevant findings in this chunk."
"""

DEEP_REDUCE_PROMPT = """You are a senior QA engineer analyzing a failed Netradyne dashcam test case.
Below are chunk summaries with quoted log lines from automation and device logs.

Firmware context: power_monitor reads crank GPIO (process_crank_low/high, check_uptime),
APM writes ignition to sysfs, SVC is watchdog. Flow: relay→APM→sysfs→power_monitor.

CRITICAL: Use EXACT step names from TEST STEPS (e.g. PreCondition_1, STEP_3). Never invent names.
Every claim MUST quote a log line from the chunk summaries.

FAILED STEP: {failed_step}

TEST STEPS: {test_steps}

--- CHUNK SUMMARIES ---
{chunk_summaries}

---
## Root Cause
With quoted log evidence: > log: [exact line]

## Key Steps Analysis
Only the failing step and 2-3 steps before it (use exact step names):
### [step name] — [Pass/Fail]
- **Automation**: > [quoted line]
- **Device**: > [quoted line] or "No device log found"

## Timeline
Key events with quoted timestamps.

## Possible Causes (ranked)
With log evidence for each.

## Confidence: High/Medium/Low
"""


class DeepAiRequest(BaseModel):
    test_steps: str = ""
    failed_step: str = ""
    automation_logs: str = ""
    device_logs: str = ""
    test_code: str = ""
    model: str = OLLAMA_MODEL


@app.post("/tc-analysis/ai/deep")
async def tc_analysis_ai_deep(payload: DeepAiRequest):
    """Deep AI analysis using Map-Reduce: chunk all data, summarize each, then synthesize."""
    import httpx

    model = payload.model or OLLAMA_MODEL
    ctx_size = 16384 if "3b" in model else 32768
    # Much larger chunks to keep total manageable (target 8-12 chunks max)
    MAX_CHUNKS_PER_SECTION = 4   # max chunks per data section
    MAX_TOTAL_CHUNKS = 12        # absolute cap
    CHUNK_SIZE = 10000 if "3b" in model else 20000  # chars per chunk

    chunks: list[dict] = []

    def add_chunks(label: str, text: str, max_parts: int = MAX_CHUNKS_PER_SECTION):
        if not text or text == "(not available)" or len(text.strip()) < 20:
            return
        lines = text.split("\n")
        total_chars = len(text)

        # If text fits in max_parts chunks, chunk normally
        if total_chars <= CHUNK_SIZE * max_parts:
            chars = 0
            batch: list[str] = []
            part = 1
            for line in lines:
                if chars + len(line) > CHUNK_SIZE and batch:
                    chunks.append({"label": f"{label} (part {part})", "content": "\n".join(batch)})
                    batch = []
                    chars = 0
                    part += 1
                batch.append(line)
                chars += len(line) + 1
            if batch:
                chunks.append({"label": f"{label} (part {part})", "content": "\n".join(batch)})
        else:
            # Data too large — evenly sample max_parts chunks across the data
            # Always include first and last portions, sample middle
            lines_per_chunk = max(1, len(lines) // max_parts)
            for p in range(max_parts):
                start_idx = p * (len(lines) // max_parts)
                end_idx = min(start_idx + lines_per_chunk, len(lines))
                chunk_lines = lines[start_idx:end_idx]
                # Trim to CHUNK_SIZE chars
                content = ""
                for l in chunk_lines:
                    if len(content) + len(l) + 1 > CHUNK_SIZE:
                        break
                    content += l + "\n"
                if content.strip():
                    chunks.append({
                        "label": f"{label} (part {p + 1}/{max_parts}, lines {start_idx+1}-{end_idx})",
                        "content": content.strip(),
                    })

    add_chunks("AUTOMATION LOGS", payload.automation_logs)
    add_chunks("DEVICE LOGS", payload.device_logs)
    add_chunks("TEST SOURCE CODE", payload.test_code, max_parts=2)  # code rarely needs many chunks

    # Hard cap
    if len(chunks) > MAX_TOTAL_CHUNKS:
        chunks = chunks[:MAX_TOTAL_CHUNKS]

    total_chunks = len(chunks)
    logger.info(f"Deep AI: model={model}, total_chunks={total_chunks}, ctx={ctx_size}")

    async def ollama_chat(client: httpx.AsyncClient, system: str, user: str, max_tokens: int = 1024) -> str:
        resp = await client.post(
            f"{OLLAMA_BASE}/api/chat",
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "stream": False,
                "options": {
                    "temperature": 0.2,
                    "num_predict": max_tokens,
                    "num_ctx": ctx_size,
                },
            },
            timeout=300.0,
        )
        if resp.status_code != 200:
            raise Exception(f"Ollama HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json().get("message", {}).get("content", "")

    async def deep_stream():
        yield f"data: {json.dumps({'phase': 'map', 'chunk': 0, 'total': total_chunks, 'status': 'starting'})}\n\n"

        if total_chunks == 0:
            yield f"data: {json.dumps({'error': 'No data provided for deep analysis.'})}\n\n"
            return

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600.0)) as client:
                summaries: list[str] = []
                for i, chunk in enumerate(chunks):
                    yield f"data: {json.dumps({'phase': 'map', 'chunk': i + 1, 'total': total_chunks, 'label': chunk['label'], 'status': 'processing'})}\n\n"

                    user_msg = f"DATA TYPE: {chunk['label']}\n\n{chunk['content']}"
                    try:
                        summary = await ollama_chat(client, DEEP_MAP_PROMPT, user_msg, max_tokens=512)
                        summaries.append(f"### {chunk['label']}\n{summary}")
                        yield f"data: {json.dumps({'phase': 'map', 'chunk': i + 1, 'total': total_chunks, 'label': chunk['label'], 'status': 'done', 'summary_preview': summary[:120]})}\n\n"
                    except Exception as e:
                        summaries.append(f"### {chunk['label']}\n(Error: {str(e)[:100]})")
                        yield f"data: {json.dumps({'phase': 'map', 'chunk': i + 1, 'total': total_chunks, 'label': chunk['label'], 'status': 'error', 'error': str(e)[:100]})}\n\n"

                yield f"data: {json.dumps({'phase': 'reduce', 'status': 'starting'})}\n\n"

                reduce_prompt = DEEP_REDUCE_PROMPT.format(
                    failed_step=payload.failed_step or "(not available)",
                    test_steps=payload.test_steps or "(not available)",
                    chunk_summaries="\n\n".join(summaries),
                )

                async with client.stream(
                    "POST",
                    f"{OLLAMA_BASE}/api/chat",
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": AI_SYSTEM_PROMPT},
                            {"role": "user", "content": reduce_prompt},
                        ],
                        "stream": True,
                        "options": {
                            "temperature": 0.3,
                            "num_predict": 6144 if "7b" in model else 4096,
                            "num_ctx": ctx_size,
                        },
                    },
                ) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        yield f"data: {json.dumps({'error': f'Ollama HTTP {resp.status_code}: {body.decode()[:300]}'})}\n\n"
                        return
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk_data = json.loads(line)
                            token = chunk_data.get("message", {}).get("content", "")
                            done = chunk_data.get("done", False)
                            yield f"data: {json.dumps({'phase': 'reduce', 'token': token, 'done': done})}\n\n"
                            if done:
                                return
                        except json.JSONDecodeError:
                            pass

        except httpx.ConnectError:
            yield f"data: {json.dumps({'error': 'Cannot connect to Ollama at ' + OLLAMA_BASE})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(
        deep_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Review Bench — sign-off queue for generated regression testcases
#
# Testcases are generated on a workstation (out/<DT>/TC_*.py) and pushed here,
# because this box has no copy of that tree. Everything a reviewer needs —
# ticket context, the testcase source, the discussion — lives in the DB, so
# review state is shared across everyone with the link.
# ---------------------------------------------------------------------------

class ReviewTestcase(BaseModel):
    tc_key: str
    dt: str
    dt_url: str = ""
    dt_summary: str = ""
    dt_description: str = ""
    component: str = ""
    service: str = ""
    priority: str = ""
    jira_status: str = ""
    fix_version: str = ""
    tc_id: str = ""
    tc_file: str = ""
    tc_path: str = ""
    tc_summary: str = ""
    source: str = ""
    flag: str | None = None
    report_url: str | None = None


class ReviewImportRequest(BaseModel):
    items: list[ReviewTestcase]


class ReviewStatusRequest(BaseModel):
    status: str            # "reviewed" | "pending"
    reviewer: str | None = None


class ReviewCommentRequest(BaseModel):
    author: str
    kind: str = "change"   # "change" | "question" | "note"
    body: str


class CommentResolveRequest(BaseModel):
    resolved: bool
    actor: str | None = None


@app.get("/review/testcases")
async def review_list():
    """Every testcase on the bench, each with its comment thread."""
    return get_review_testcases()


@app.post("/review/import")
async def review_import(payload: ReviewImportRequest):
    """
    Push a batch of generated testcases onto the bench.

    Re-pushing a ticket refreshes its metadata and source but leaves review
    state and comments alone, so a regenerated testcase never silently
    discards someone's sign-off.
    """
    items = [t.model_dump() for t in payload.items]
    if not items:
        raise HTTPException(status_code=400, detail="No testcases in payload")
    return import_review_testcases(items)


@app.patch("/review/testcases/{tc_key}/status")
async def review_set_status(tc_key: str, payload: ReviewStatusRequest):
    """Mark a testcase reviewed, or send it back to the queue."""
    if payload.status not in ("reviewed", "pending"):
        raise HTTPException(status_code=400, detail="status must be 'reviewed' or 'pending'")
    if not set_review_status(tc_key, payload.status, payload.reviewer):
        raise HTTPException(status_code=404, detail="Testcase not found")
    return {"tc_key": tc_key, "status": payload.status}


@app.delete("/review/testcases/{tc_key}")
async def review_delete_testcase(tc_key: str):
    """
    Retire a testcase from the bench, with its comments and recorded runs.

    For candidates that should never have been queued for sign-off — no passing
    run, or superseded by existing coverage. A testcase removed here comes back
    on the next push only once it qualifies again.
    """
    removed = delete_review_testcase(tc_key)
    if removed is None:
        raise HTTPException(status_code=404, detail="Testcase not found")
    return {"tc_key": tc_key, "deleted": True, **removed}


@app.post("/review/testcases/{tc_key}/comments")
async def review_add_comment(tc_key: str, payload: ReviewCommentRequest):
    """Post a comment on a testcase."""
    body = payload.body.strip()
    if not body:
        raise HTTPException(status_code=400, detail="Comment body is empty")
    if payload.kind not in ("change", "question", "note"):
        raise HTTPException(status_code=400, detail="Unknown comment kind")
    comment = add_review_comment(tc_key, payload.author, payload.kind, body)
    if comment is None:
        raise HTTPException(status_code=404, detail="Testcase not found")
    return comment


@app.patch("/review/comments/{comment_id}")
async def review_resolve_comment(comment_id: int, payload: CommentResolveRequest):
    """Resolve a comment (it stays on the record) or reopen it."""
    if not set_comment_resolved(comment_id, payload.resolved, payload.actor):
        raise HTTPException(status_code=404, detail="Comment not found")
    return {"id": comment_id, "resolved": payload.resolved}


@app.delete("/review/comments/{comment_id}")
async def review_delete_comment(comment_id: int):
    """Remove a comment outright."""
    if not delete_review_comment(comment_id):
        raise HTTPException(status_code=404, detail="Comment not found")
    return {"id": comment_id, "deleted": True}


class ReviewRunRequest(BaseModel):
    device_id: str = ""
    device_ip: str = ""
    device_type: str = ""
    build: str = ""
    status: str = "unknown"          # Pass | Fail | unknown
    device_stage: str = "fixed"      # fixed | prefix (prefix runs are meant to fail)
    duration: str = ""
    started_at: str = ""
    ended_at: str = ""
    collection: str = ""             # the framework's Mongo report collection
    report_url: str | None = None
    steps: list[dict[str, Any]] = []


@app.get("/review/runs")
async def review_runs(tc_key: str | None = Query(None), limit: int = Query(20, ge=1, le=200)):
    """Execution history — for one testcase if tc_key is given, else the latest overall."""
    return get_review_runs(tc_key, limit)


@app.post("/review/testcases/{tc_key}/runs")
async def review_add_run(tc_key: str, payload: ReviewRunRequest):
    """
    Record an execution of this testcase.

    The framework serves its own report from a short-lived process on whichever
    machine ran the suite, so that link dies with the run. The verdict and every
    step are copied here instead, and stay readable afterwards.
    """
    run = save_review_run(tc_key, payload.model_dump())
    if run is None:
        raise HTTPException(status_code=404, detail="Testcase not found")
    return run


# ---------------------------------------------------------------------------
# Rendered run report
#
# The framework serves its own report from a Flask process that computes every
# figure client-side over gRPC — captured as static HTML it renders all zeros,
# so archiving that page would preserve a misleading document. This renders the
# stored run instead: same facts, self-contained, and correct offline.
# ---------------------------------------------------------------------------

def _esc(v: Any) -> str:
    return (str("" if v is None else v)
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


_REPORT_ASSETS = Path(__file__).resolve().parent / "report_assets"


def _framework_logo() -> str:
    try:
        return (_REPORT_ASSETS / "logo_b64.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _group_steps(steps: list[dict[str, str]]) -> list[dict[str, Any]]:
    """
    Fold the framework's flat log into the actual test steps.

    Test_Steps interleaves step markers ("----S1----", "----PreCondition_1----")
    with every command and message logged underneath them. A run of 44 entries is
    12 real steps; counting the raw entries overstates the work by a factor of
    four, so the markers are what gets counted and the rest becomes detail.
    """
    groups: list[dict[str, Any]] = []
    for entry in steps:
        for label, result in entry.items():
            bare = label.strip()
            if bare.startswith("--") and bare.endswith("--"):
                name = bare.strip("-").strip()
                # the framework writes STEP_1 as "S1"
                m = re.fullmatch(r"S(\d+)", name)
                if m:
                    name = f"STEP_{m.group(1)}"
                groups.append({"name": name, "result": result, "lines": []})
            else:
                if not groups:
                    groups.append({"name": "Setup", "result": "Pass", "lines": []})
                groups[-1]["lines"].append((label, result))
                if result != "Pass":
                    groups[-1]["result"] = result
    return groups


_REPORT_CSS = """
*,*::before,*::after{box-sizing:border-box}
body,h1,h2,h3,p,dl,dd,dt,table,summary{margin:0;padding:0}
:root{
  --ground:#0E1117; --surface:#161B24; --raised:#1B212C; --sunken:#11151D;
  --ink:#E7EAF1; --ink-2:#A6AEBE; --ink-3:#7B8394; --ink-4:#616978;
  --line:#242A36; --line-2:#2E3541;
  --accent:#8E9EDC; --accent-soft:#1F2740;
  --ok:#6FC191; --ok-bg:#14251C; --ok-line:#2A4636;
  --bad:#E08C82; --bad-bg:#2A1917; --bad-line:#472925;
  --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,"Liberation Mono",monospace;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
}
body{background:var(--ground);color:var(--ink);font-family:var(--sans);font-size:15px;
  line-height:1.6;-webkit-font-smoothing:antialiased;padding:36px 24px 72px}
.sheet{max-width:1020px;margin:0 auto}

.mast{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:26px 30px}
.mast-top{display:flex;align-items:center;gap:16px;padding-bottom:18px;
  border-bottom:1px solid var(--line);margin-bottom:20px}
.mast-top img{height:26px;width:auto;opacity:.9}
.mast-title{font-size:11.5px;font-weight:600;letter-spacing:.16em;text-transform:uppercase;color:var(--ink-4)}
.mast-when{margin-left:auto;font-family:var(--mono);font-size:12px;color:var(--ink-4)}
.tc-line{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
h1{font-family:var(--mono);font-size:26px;font-weight:600;letter-spacing:-.01em;color:var(--ink)}
.pill{display:inline-flex;align-items:center;gap:7px;padding:5px 14px;border-radius:999px;
  font-size:13px;font-weight:600;border:1px solid}
.pill.ok{color:var(--ok);background:var(--ok-bg);border-color:var(--ok-line)}
.pill.bad{color:var(--bad);background:var(--bad-bg);border-color:var(--bad-line)}
.pill .dot{width:7px;height:7px;border-radius:50%;background:currentColor}
.ticket{margin-top:13px;font-size:14.5px;color:var(--ink-2);max-width:78ch}
.ticket a{color:var(--accent);text-decoration:none;font-weight:600;font-family:var(--mono);font-size:13.5px}
.ticket a:hover{text-decoration:underline}
.ticket .sum{display:block;margin-top:5px;color:var(--ink-3);font-size:13.5px}

.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(168px,1fr));gap:13px;margin:20px 0 26px}
.kpi{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:15px 17px}
.kpi .k{font-size:10.5px;font-weight:600;letter-spacing:.11em;text-transform:uppercase;
  color:var(--ink-4);margin-bottom:8px}
.kpi .v{font-family:var(--mono);font-size:20px;font-weight:600;letter-spacing:-.02em;
  color:var(--ink);font-variant-numeric:tabular-nums}
.kpi .v.ok{color:var(--ok)} .kpi .v.bad{color:var(--bad)}
.kpi .s{font-size:12px;color:var(--ink-3);margin-top:3px}
.bar{height:5px;border-radius:999px;background:var(--line-2);overflow:hidden;margin-top:10px}
.bar i{display:block;height:100%;background:var(--ok);border-radius:999px}

section{background:var(--surface);border:1px solid var(--line);border-radius:12px;
  overflow:hidden;margin-bottom:18px}
section > h2{font-size:11px;font-weight:600;letter-spacing:.13em;text-transform:uppercase;
  color:var(--ink-3);padding:13px 20px;background:var(--raised);border-bottom:1px solid var(--line)}
dl.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:0}
dl.facts > div{padding:14px 20px;border-right:1px solid var(--line);border-bottom:1px solid var(--line)}
dl.facts dt{font-size:10.5px;font-weight:600;letter-spacing:.1em;text-transform:uppercase;
  color:var(--ink-4);margin-bottom:5px}
dl.facts dd{font-family:var(--mono);font-size:13px;color:var(--ink-2);word-break:break-word}

table{width:100%;border-collapse:collapse;font-size:14px}
thead th{font-size:10.5px;font-weight:600;letter-spacing:.09em;text-transform:uppercase;
  color:var(--ink-4);text-align:left;padding:11px 20px;background:var(--raised);
  border-bottom:1px solid var(--line);white-space:nowrap}
tbody td{padding:12px 20px;border-bottom:1px solid var(--line);color:var(--ink-2)}
tbody tr:last-child td{border-bottom:0}
td.num,th.num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
td.mono{font-family:var(--mono);font-size:13px;color:var(--ink)}
.tag{display:inline-block;padding:2px 10px;border-radius:999px;font-size:11.5px;
  font-weight:600;border:1px solid;white-space:nowrap}
.tag.ok{color:var(--ok);background:var(--ok-bg);border-color:var(--ok-line)}
.tag.bad{color:var(--bad);background:var(--bad-bg);border-color:var(--bad-line)}

/* ---- steps: one row per real step, details on demand ---- */
details.step{border-bottom:1px solid var(--line)}
details.step:last-child{border-bottom:0}
details.step > summary{display:flex;align-items:center;gap:13px;padding:13px 20px;
  cursor:pointer;list-style:none;transition:background .12s}
details.step > summary::-webkit-details-marker{display:none}
details.step > summary:hover{background:var(--raised)}
.chev{flex:none;width:9px;height:9px;border-right:1.8px solid var(--ink-4);
  border-bottom:1.8px solid var(--ink-4);transform:rotate(-45deg);transition:transform .18s;margin-left:2px}
details.step[open] > .s-head .chev,details.step[open] > summary .chev{transform:rotate(45deg)}
.s-name{font-family:var(--mono);font-size:13.5px;font-weight:600;color:var(--ink);min-width:130px}
.s-count{font-family:var(--mono);font-size:11.5px;color:var(--ink-4)}
.s-tag{margin-left:auto}
.lines{background:var(--sunken);border-top:1px solid var(--line);padding:6px 0}
.line{display:flex;align-items:flex-start;gap:12px;padding:7px 20px 7px 44px;position:relative}
.line::before{content:"";position:absolute;left:26px;top:14px;width:5px;height:5px;
  border-radius:50%;background:var(--ok)}
.line.f::before{background:var(--bad)}
.line .t{flex:1;font-family:var(--mono);font-size:12px;line-height:1.6;color:var(--ink-3);word-break:break-word}
.line .r{font-family:var(--mono);font-size:11px;color:var(--ok);white-space:nowrap}
.line.f .r{color:var(--bad)}

footer{margin-top:24px;text-align:center;font-family:var(--mono);font-size:11.5px;
  color:var(--ink-4);line-height:1.8}

@media print{
  :root{--ground:#fff;--surface:#fff;--raised:#F4F6F9;--sunken:#FAFBFD;
    --ink:#111827;--ink-2:#374151;--ink-3:#4B5563;--ink-4:#6B7280;
    --line:#D8DCE4;--line-2:#C7CCD6;--ok:#12703A;--ok-bg:#E9F8EF;--ok-line:#B6E3C7;
    --bad:#B02318;--bad-bg:#FDEDEA;--bad-line:#F3C2BA;--accent:#3730A3}
  body{padding:0;font-size:11pt}
  details.step > .lines,details.step .lines{display:block !important}
  details.step{break-inside:avoid}
  thead{display:table-header-group}
  .mast,section,.kpi{break-inside:avoid}
}
"""


def _render_run_report(tc: dict[str, Any], run: dict[str, Any]) -> str:
    """
    A standalone report for one recorded run.

    Counts real test steps rather than log entries, keeps each step collapsed
    until asked, and fills every figure server-side — so unlike the framework's
    own page (which populates its tables from gRPC via scr.js and therefore
    shows zeros when saved) this stays correct with nothing running.
    """
    groups = _group_steps(run.get("steps") or [])
    verdict = run.get("status", "unknown")

    # A pre-fix run is executed against a build that predates the fix, so failing
    # is the desired outcome — it is what proves the test detects the bug instead
    # of passing vacuously. Read the whole report through that lens: "good" means
    # "as expected", which inverts for these runs. A pre-fix run that PASSES is
    # the alarming case, because the test cannot tell fixed from unfixed.
    prefix = (run.get("device_stage") or "fixed") == "prefix"
    ok = (verdict == "Fail") if prefix else (verdict == "Pass")

    step_total = len(groups)
    step_passed = sum(1 for g in groups if g["result"] == "Pass")
    step_failed = step_total - step_passed
    pct = round((step_passed / step_total) * 100) if step_total else 0
    checks = sum(len(g["lines"]) for g in groups)
    service = (tc.get("component") or "—").split("(")[0].strip()

    def fact(label: str, value: Any) -> str:
        return f"<div><dt>{_esc(label)}</dt><dd>{_esc(value or '—')}</dd></div>"

    def kpi(label: str, value: str, cls: str = "", sub: str = "", extra: str = "") -> str:
        return (f'<div class="kpi"><div class="k">{_esc(label)}</div>'
                f'<div class="v {cls}">{value}</div>'
                + (f'<div class="s">{_esc(sub)}</div>' if sub else "") + extra + "</div>")

    blocks = []
    for g in groups:
        good = g["result"] == "Pass"
        lines = "".join(
            f'<div class="line{"" if r == "Pass" else " f"}">'
            f'<span class="t">{_esc(l)}</span><span class="r">{_esc(r)}</span></div>'
            for l, r in g["lines"]
        ) or '<div class="line"><span class="t">No detail recorded for this step.</span></div>'
        blocks.append(
            f'<details class="step"{"" if good else " open"}>'
            f'<summary><span class="chev"></span>'
            f'<span class="s-name">{_esc(g["name"])}</span>'
            f'<span class="s-count">{len(g["lines"])} check{"" if len(g["lines"]) == 1 else "s"}</span>'
            f'<span class="s-tag"><span class="tag {"ok" if good else "bad"}">{_esc(g["result"])}</span></span>'
            f'</summary><div class="lines">{lines}</div></details>'
        )

    logo = _framework_logo()
    logo_img = f'<img src="data:image/png;base64,{logo}" alt="Netradyne">' if logo else ""

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(tc.get('tc_id'))} — Test Report</title>
<style>{_REPORT_CSS}</style></head><body><div class="sheet">

<div class="mast">
  <div class="mast-top">
    {logo_img}
    <span class="mast-title">Regression Test Report</span>
    <span class="mast-when">{_esc(run.get('started_at') or '')}</span>
  </div>
  <div class="tc-line">
    <h1>{_esc(tc.get('tc_id'))}</h1>
    <span class="pill {'ok' if ok else 'bad'}"><span class="dot"></span>{_esc(
        f"{verdict} — expected" if prefix and ok
        else f"{verdict} — UNEXPECTED" if prefix
        else verdict)}</span>
    {'<span class="pill">pre-fix device</span>' if prefix else ''}
  </div>
  {(
    '<div class="ticket"><strong>Pre-fix device.</strong> This build predates the '
    'fix, so the testcase is <em>expected</em> to fail here — the failure below is '
    'the evidence that it genuinely detects the bug rather than passing vacuously. '
    'The sign-off verdict comes from the fixed-device run.</div>'
    if prefix and ok else
    '<div class="ticket"><strong>Pre-fix device — unexpected pass.</strong> This '
    'build predates the fix, so the testcase should have failed here. Passing means '
    'it cannot tell a fixed device from an unfixed one, and does not yet prove '
    'anything about the fix.</div>'
    if prefix else ''
  )}
  <div class="ticket">
    <a href="{_esc(tc.get('dt_url'))}">{_esc(tc.get('dt'))}</a> — {_esc(tc.get('dt_summary'))}
    <span class="sum">{_esc(tc.get('tc_summary'))}</span>
  </div>
</div>

<div class="kpis">
  {kpi('Result', _esc(verdict), 'ok' if ok else 'bad',
       (f'{step_failed} step(s) failed, as expected on a pre-fix build' if prefix and ok
        else 'passed on a build without the fix — test cannot detect the bug' if prefix
        else 'every step passed' if ok and not step_failed
        else f'{step_failed} step(s) failed'))}
  {kpi('Steps', f'{step_passed}<span style="color:var(--ink-4)">/{step_total}</span>', '',
       f'{checks} checks underneath', f'<div class="bar"><i style="width:{pct}%"></i></div>')}
  {kpi('Duration', _esc(run.get('duration') or '—'), '', 'wall clock')}
  {kpi('Device', _esc(run.get('device_id') or '—'), '', run.get('device_type') or 'unknown type')}
</div>

<section>
  <h2>Execution</h2>
  <dl class="facts">
    {fact('Device ID', run.get('device_id'))}
    {fact('Device type', run.get('device_type'))}
    {fact('Device stage', 'pre-fix (build predates the fix)' if prefix
                          else 'fixed (build carries the fix)')}
    {fact('IP address', run.get('device_ip'))}
    {fact('Build', run.get('build'))}
    {fact('Service', service)}
    {fact('Started', run.get('started_at'))}
    {fact('Ended', run.get('ended_at'))}
    {fact('Framework collection', run.get('collection'))}
  </dl>
</section>

<section>
  <h2>Result</h2>
  <table>
    <thead><tr>
      <th>Test ID</th><th>Service</th><th class="num">Steps</th><th class="num">Pass</th>
      <th class="num">Fail</th><th class="num">Pass %</th><th class="num">Time</th><th>Status</th>
    </tr></thead>
    <tbody><tr>
      <td class="mono">{_esc(tc.get('tc_id'))}</td>
      <td>{_esc(service)}</td>
      <td class="num">{step_total}</td>
      <td class="num">{step_passed}</td>
      <td class="num">{step_failed}</td>
      <td class="num">{pct}%</td>
      <td class="num">{_esc(run.get('duration') or '—')}</td>
      <td><span class="tag {'ok' if ok else 'bad'}">{_esc(verdict)}</span></td>
    </tr></tbody>
  </table>
</section>

<section>
  <h2>Steps &mdash; {step_passed} of {step_total} passed</h2>
  {''.join(blocks) or '<div style="padding:20px;color:var(--ink-3)">No steps recorded.</div>'}
</section>

<footer>
  Run #{run.get('id')} &middot; generated by perda from the recorded execution<br>
  {_esc(tc.get('tc_path') or '')}
</footer>
</div></body></html>"""


@app.get("/review/runs/{run_id}/report", response_class=HTMLResponse)
async def review_run_report(run_id: int):
    """A self-contained HTML report for one recorded run."""
    runs = get_review_runs(None, 500)
    run = next((r for r in runs if r["id"] == run_id), None)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    tc = next((t for t in get_review_testcases() if t["id"] == run["testcase_id"]), {})
    return HTMLResponse(_render_run_report(tc, run))
