from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, Response

# Configure file logging
logging.basicConfig(
    filename="events.log",
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

app = FastAPI(title="GitPulse Webhook Engine")

import dashboard
import db
import notifier
import digest

# Webhook secret key configuration (from environment)
WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET") or os.getenv("WEBHOOK_SECRET")
MAX_PAYLOAD_SIZE = int(os.getenv("MAX_PAYLOAD_SIZE", 2 * 1024 * 1024))  # 2MB default max


def verify_signature(payload_body: bytes, signature_header: str | None) -> bool:
    """Validate X-Hub-Signature-256 against raw request payload using HMAC SHA-256."""
    if not WEBHOOK_SECRET:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False

    expected_signature = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        payload_body,
        hashlib.sha256
    ).hexdigest()

    received_signature = signature_header[len("sha256="):]
    return hmac.compare_digest(expected_signature, received_signature)


# Database and persistent telemetry initialization
db.init_db()
telemetry_data = db.load_metrics()
SERVER_START_TIME = datetime.now(timezone.utc)


def get_uptime_seconds() -> float:
    """Calculate process uptime in seconds."""
    return round((datetime.now(timezone.utc) - SERVER_START_TIME).total_seconds(), 2)


@app.get("/")
def home():
    return {
        "app": "GitPulse Engine",
        "status": "healthy",
        "version": "0.1.0",
        "endpoints": {
            "health": "/health",
            "dashboard": "/dashboard",
            "webhook": "/webhook",
            "metrics": "/metrics",
            "analytics_leaderboard": "/analytics/leaderboard",
            "reset_metrics": "/metrics/reset",
            "events": "/events",
            "digest": "/digest",
            "digest_view": "/digest/view",
            "sync": "/sync",
            "events_search": "/events/search?q={query}",
            "events_export": "/events/export?format=json|csv",
            "event_detail": "/events/{event_id}",
            "replay_event": "/events/{event_id}/replay",
            "dlq": "/dlq",
            "dlq_clear": "/dlq/clear"
        }
    }


@app.get("/health")
def health_check():
    """System health check, uptime, and database connectivity status."""
    uptime_sec = get_uptime_seconds()
    db_status = db.check_health()
    is_healthy = db_status.get("database") == "connected"
    return {
        "status": "healthy" if is_healthy else "degraded",
        "app": "GitPulse Engine",
        "version": "0.1.0",
        "uptime_seconds": uptime_sec,
        "database": db_status,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


@app.get("/dashboard", response_class=HTMLResponse)
def view_dashboard():
    """Render real-time telemetry dashboard UI."""
    return HTMLResponse(content=dashboard.get_dashboard_html())

@app.get("/metrics")
def get_metrics():
    return {
        "telemetry": telemetry_data,
        "status": "recording",
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


@app.get("/analytics/leaderboard")
def get_analytics_leaderboard(limit: int = 10):
    """Retrieve activity leaderboard across repositories and authors."""
    analytics = db.get_analytics_leaderboard(limit=limit)
    return {
        "status": "success",
        "limit": limit,
        "analytics": analytics,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


@app.get("/events")
def get_events(
    event_type: Optional[str] = None,
    repository: Optional[str] = None,
    sender: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    limit: int = 20,
    offset: int = 0
):
    return db.get_events(
        event_type=event_type,
        repository=repository,
        sender=sender,
        since=since,
        until=until,
        limit=limit,
        offset=offset
    )


@app.get("/digest", response_class=Response)
def get_digest(user: Optional[str] = None, stale_days: int = 7):
    """Return a Markdown activity and PR review digest from stored webhook events."""
    if stale_days < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="stale_days must be zero or greater")
    data = db.get_events(limit=10000)
    events = [db.get_event_by_id(item["id"]) for item in data.get("events", [])]
    markdown = digest.render_digest([event for event in events if event], stale_days=stale_days, user=user)
    return Response(content=markdown, media_type="text/markdown")


@app.get("/digest/view", response_class=HTMLResponse)
def get_digest_view(user: Optional[str] = None, stale_days: int = 7):
    """Show the activity digest in a compact, self-contained dark view."""
    if stale_days < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="stale_days must be zero or greater")
    data = db.get_events(limit=10000)
    events = [db.get_event_by_id(item["id"]) for item in data.get("events", [])]
    markdown = digest.render_digest([event for event in events if event], stale_days=stale_days, user=user)
    return HTMLResponse(content=digest.render_html(markdown, username=user or ""))


@app.post("/sync")
def sync_github_prs(username: str = "anikanandish"):
    """Sync a user's public pull requests from GitHub Search into event storage."""
    username = username.strip()
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", username):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid GitHub username")
    query = urllib.parse.urlencode({"q": f"type:pr author:{username} is:public", "sort": "updated", "order": "desc", "per_page": 50})
    headers = {"User-Agent": "gitpulse-engine", "Accept": "application/vnd.github+json"}
    token = os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"https://api.github.com/search/issues?{query}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"GitHub API returned {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Could not reach GitHub API: {exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="GitHub API returned invalid JSON") from exc

    synced = 0
    for item in result.get("items", []):
        repository_url = item.get("repository_url", "")
        repo = repository_url.removeprefix("https://api.github.com/repos/")
        if not repo or repo == repository_url:
            continue
        author = (item.get("user") or {}).get("login", username)
        number = item.get("number")
        pr = {
            "number": number,
            "title": item.get("title", "Pull request"),
            "html_url": item.get("html_url"),
            "state": item.get("state", "open"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
            "user": {"login": author},
        }
        payload = {"action": "synced", "repository": {"full_name": repo}, "sender": {"login": author}, "pull_request": pr}
        updated_at = item.get("updated_at") or item.get("created_at") or datetime.now(timezone.utc).isoformat()
        delivery_id = f"github-search:{repo}#{number}:{updated_at}"
        if not db.is_duplicate_delivery(delivery_id):
            title = pr["title"]
            db.save_event("pull_request", repo, author, f"PR '{title}' (synced) by {author}", payload,
                          created_at=updated_at, delivery_id=delivery_id)
            synced += 1

    events_url = f"https://api.github.com/users/{urllib.parse.quote(username)}/events/public?per_page=100"
    events_request = urllib.request.Request(events_url, headers=headers)
    try:
        with urllib.request.urlopen(events_request, timeout=20) as response:
            public_events = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"GitHub events API returned {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Could not reach GitHub events API: {exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="GitHub events API returned invalid JSON") from exc

    synced_pushes = 0
    for item in public_events:
        if item.get("type") != "PushEvent":
            continue
        repo = (item.get("repo") or {}).get("name")
        actor = (item.get("actor") or {}).get("login", username)
        event_id = item.get("id")
        if not repo or not event_id:
            continue
        event_payload = item.get("payload") or {}
        commits = event_payload.get("commits") or []
        payload = {
            "repository": {"full_name": repo},
            "sender": {"login": actor},
            "ref": event_payload.get("ref", ""),
            "commits": commits,
            "size": event_payload.get("size", len(commits)),
        }
        created_at = item.get("created_at") or datetime.now(timezone.utc).isoformat()
        delivery_id = f"github-push:{event_id}"
        if not db.is_duplicate_delivery(delivery_id):
            db.save_event("push", repo, actor, f"Push with {len(commits)} commits by {actor}", payload,
                          created_at=created_at, delivery_id=delivery_id)
            synced_pushes += 1
    return {"status": "success", "username": username, "synced": synced,
            "synced_prs": synced, "synced_pushes": synced_pushes,
            "pr_results": len(result.get("items", [])), "public_events": len(public_events),
            "message": f"Synced {synced} pull requests and {synced_pushes} pushes for @{username}"}


@app.get("/events/export")
def export_events(
    format: str = "json",
    event_type: Optional[str] = None,
    repository: Optional[str] = None
):
    """Export stored webhook events in CSV or JSON format."""
    format_lower = format.lower().strip()
    if format_lower == "csv":
        csv_data = db.export_events_csv(event_type=event_type, repository=repository)
        return Response(
            content=csv_data,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=gitpulse-events.csv"}
        )
    elif format_lower == "json":
        data = db.get_events(event_type=event_type, repository=repository, limit=10000)
        return {
            "export_format": "json",
            "total_count": data.get("total", 0),
            "events": data.get("events", [])
        }
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported format '{format}'. Supported formats: csv, json."
        )


@app.get("/events/search")
def search_events(q: str, limit: int = 20):
    """Search events by keyword query across summary, repository, or sender."""
    if not q or not q.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Query parameter 'q' must not be empty"
        )
    return db.search_events(query=q, limit=limit)


@app.get("/events/{event_id}")
def get_single_event(event_id: int):
    event = db.get_event_by_id(event_id)
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Event {event_id} not found"
        )
    return event

@app.post("/events/{event_id}/replay")
def replay_event(event_id: int):
    """Replay an existing event and re-trigger notifications without re-ingesting."""
    event = db.get_event_by_id(event_id)
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Event {event_id} not found"
        )
    notifier.dispatch_notifications(
        event_type=event["event_type"],
        summary=f"[REPLAY] {event['summary']}",
        details={"repository": event["repository"], "sender": event["sender"], "event_id": event_id}
    )
    logging.info(f"Replayed event {event_id}: {event['summary']}")
    return {
        "status": "replayed",
        "event_id": event_id,
        "event_type": event["event_type"],
        "summary": event["summary"]
    }

@app.get("/dlq")
def get_dead_letter_queue(limit: int = 50):
    """Inspect dead-letter queue records for failed event/notification deliveries."""
    items = db.get_dlq_events(limit=limit)
    return {
        "dlq": items,
        "count": len(items),
        "limit": limit
    }

@app.post("/dlq/clear")
def clear_dead_letter_queue():
    """Clear all records from Dead-Letter Queue."""
    deleted = db.clear_dlq()
    return {
        "message": f"Cleared {deleted} entries from Dead-Letter Queue",
        "cleared_count": deleted
    }

# --- METRICS RESET ROUTE ---
@app.post("/metrics/reset")
def reset_metrics():
    global telemetry_data
    db.reset_db()
    telemetry_data = {
        "total_events": 0,
        "pushes": 0,
        "pull_requests": 0,
        "issues": 0,
        "workflow_runs": 0,
        "releases": 0,
        "repositories": {}
    }
    logging.info("Telemetry metrics reset to zero")
    return {"message": "Telemetry metrics reset successfully", "telemetry": telemetry_data}

@app.post("/webhook")
async def receive_github_webhook(request: Request, background_tasks: BackgroundTasks):
    payload_body = await request.body()
    payload_size = len(payload_body)

    if payload_size > MAX_PAYLOAD_SIZE:
        logging.warning(f"Rejected webhook: payload size ({payload_size} bytes) exceeds limit ({MAX_PAYLOAD_SIZE} bytes)")
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Payload size exceeds maximum allowed limit of {MAX_PAYLOAD_SIZE} bytes"
        )

    if not payload_body or not payload_body.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload body cannot be empty"
        )

    github_signature = request.headers.get("X-Hub-Signature-256")
    delivery_id = request.headers.get("X-GitHub-Delivery")
    event_type = request.headers.get("X-GitHub-Event", "unknown")
    client_host = request.client.host if request.client else "unknown"
    user_agent = request.headers.get("User-Agent", "unknown")

    if WEBHOOK_SECRET:
        if not github_signature or not verify_signature(payload_body, github_signature):
            logging.warning(f"Rejected webhook from {client_host}: invalid or missing HMAC signature")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing X-Hub-Signature-256 signature"
            )
    elif not github_signature:
        logging.warning("Received webhook without X-Hub-Signature-256 header (WEBHOOK_SECRET not set)")

    try:
        payload = json.loads(payload_body)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload"
        )

    # Webhook Idempotency Check: prevent duplicate event processing
    if delivery_id:
        existing_event = db.is_duplicate_delivery(delivery_id)
        if existing_event:
            logging.info(f"Duplicate webhook delivery detected: {delivery_id} (already recorded as event #{existing_event['id']})")
            return {
                "status": "already_processed",
                "duplicate": True,
                "event": existing_event["event_type"],
                "event_id": existing_event["id"],
                "delivery_id": delivery_id,
                "recorded_events_total": telemetry_data["total_events"]
            }

    # Increment total event counter
    telemetry_data["total_events"] += 1
    
    # Log incoming event type to events.log
    logging.info(
        f"Incoming GitHub event: {event_type} | Delivery: {delivery_id or 'none'} | Client: {client_host} | Agent: {user_agent}"
    )

    print("\n" + "=" * 45)
    print(f" RECEIVED GITHUB EVENT: {event_type.upper()}")
    print("=" * 45)
    
    summary = f"GitHub event {event_type}"
    repo = payload.get("repository", {}).get("name", "Unknown") if isinstance(payload.get("repository"), dict) else "Unknown"
    sender = payload.get("sender", {}).get("login", "Unknown") if isinstance(payload.get("sender"), dict) else "Unknown"

    if event_type == "push":
        telemetry_data["pushes"] += 1
        pusher = payload.get("pusher", {}).get("name", sender)
        commits = payload.get("commits", [])
        commit_count = len(commits)
        summary = f"Push with {commit_count} commits by {pusher}"
        if repo not in telemetry_data["repositories"]:
            telemetry_data["repositories"][repo] = {"pushes": 0, "pull_requests": 0}
        telemetry_data["repositories"][repo]["pushes"] += 1
        distinct_authors = len({c.get("author", {}).get("username") for c in commits if c.get("author", {}).get("username")})
        
        logging.info(f"Push by {pusher} in {repo} with {commit_count} commits across {distinct_authors} authors")
        print(f" Pusher: {pusher}")
        print(f" Repo: {repo}")
        print(f" Total Commits: {commit_count} (Unique Authors: {distinct_authors})")
        for c in commits:
            print(f"   - {c.get('message')}")
            
    elif event_type == "pull_request":
        telemetry_data["pull_requests"] = telemetry_data.get("pull_requests", 0) + 1
        if repo not in telemetry_data["repositories"]:
            telemetry_data["repositories"][repo] = {"pushes": 0, "pull_requests": 0, "issues": 0, "workflow_runs": 0}
        telemetry_data["repositories"][repo]["pull_requests"] = telemetry_data["repositories"][repo].get("pull_requests", 0) + 1
        action = payload.get("action", "")
        pr_title = payload.get("pull_request", {}).get("title", "")
        author = payload.get("sender", {}).get("login", sender)
        summary = f"PR '{pr_title}' ({action}) by {author}"
        logging.info(f"PR '{pr_title}' ({action}) by {author}")
        print(f" Action: {action}")
        print(f" PR Title: {pr_title}")
        print(f" Author: {author}")

    elif event_type == "issues":
        telemetry_data["issues"] = telemetry_data.get("issues", 0) + 1
        if repo not in telemetry_data["repositories"]:
            telemetry_data["repositories"][repo] = {"pushes": 0, "pull_requests": 0, "issues": 0, "workflow_runs": 0}
        telemetry_data["repositories"][repo]["issues"] = telemetry_data["repositories"][repo].get("issues", 0) + 1
        action = payload.get("action", "")
        issue_title = payload.get("issue", {}).get("title", "")
        issue_num = payload.get("issue", {}).get("number", "")
        summary = f"Issue #{issue_num} '{issue_title}' ({action}) by {sender}"
        logging.info(summary)
        print(f" Action: {action}")
        print(f" Issue: #{issue_num} {issue_title}")

    elif event_type == "workflow_run":
        telemetry_data["workflow_runs"] = telemetry_data.get("workflow_runs", 0) + 1
        if repo not in telemetry_data["repositories"]:
            telemetry_data["repositories"][repo] = {"pushes": 0, "pull_requests": 0, "issues": 0, "workflow_runs": 0}
        telemetry_data["repositories"][repo]["workflow_runs"] = telemetry_data["repositories"][repo].get("workflow_runs", 0) + 1
        wf_name = payload.get("workflow_run", {}).get("name", "Unknown Workflow")
        wf_conclusion = payload.get("workflow_run", {}).get("conclusion") or payload.get("workflow_run", {}).get("status", "running")
        branch = payload.get("workflow_run", {}).get("head_branch", "unknown")
        summary = f"Workflow '{wf_name}' [{str(wf_conclusion).upper()}] on branch {branch}"
        logging.info(summary)
        print(f" Workflow: {wf_name}")
        print(f" Status: {wf_conclusion}")
        print(f" Branch: {branch}")

    elif event_type == "release":
        telemetry_data["releases"] = telemetry_data.get("releases", 0) + 1
        tag = payload.get("release", {}).get("tag_name", "unversioned")
        action = payload.get("action", "published")
        summary = f"Release {tag} ({action}) by {sender}"
        logging.info(summary)
        print(f" Release: {tag} ({action})")

    elif event_type == "ping":
        zen = payload.get("zen", "Keep it logically awesome.")
        summary = f"GitHub webhook ping (zen: {zen})"
        logging.info(summary)
        print(f" Ping Zen: {zen}")

    event_id = db.save_event(
        event_type=event_type,
        repository=repo,
        sender=sender,
        summary=summary,
        payload=payload,
        delivery_id=delivery_id
    )

    # Non-blocking async notification and downstream fan-out dispatch
    background_tasks.add_task(
        notifier.dispatch_notifications,
        event_type=event_type,
        summary=summary,
        details={"repository": repo, "sender": sender, "event_id": event_id}
    )
    background_tasks.add_task(
        notifier.forward_webhook,
        event_type=event_type,
        payload=payload,
        delivery_id=delivery_id
    )

    response_data = {
        "status": "success",
        "event": event_type,
        "event_id": event_id,
        "recorded_events_total": telemetry_data["total_events"]
    }
    if delivery_id:
        response_data["delivery_id"] = delivery_id
    return response_data