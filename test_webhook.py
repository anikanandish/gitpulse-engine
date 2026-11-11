import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

FIXTURE_MAP = {
    "push": "tests/sample_push.json",
    "pull_request": "tests/sample_pull_request.json",
    "issues": "tests/sample_issues.json",
    "workflow_run": "tests/sample_workflow_run.json",
    "release": "tests/sample_release.json",
}


def load_fixture(event_type: str) -> dict:
    """Load mock event payload from fixtures or generate built-in default."""
    fixture_path = FIXTURE_MAP.get(event_type, f"tests/sample_{event_type}.json")
    if os.path.exists(fixture_path):
        with open(fixture_path, "r", encoding="utf-8") as f:
            return json.load(f)
    elif event_type == "ping":
        return {
            "zen": "Keep it logically awesome.",
            "hook_id": 998877,
            "repository": {"name": "gitpulse-engine"},
            "sender": {"login": "octocat"}
        }
    else:
        raise FileNotFoundError(f"Fixture file not found for event '{event_type}': {fixture_path}")


def send_test_webhook(
    event_type: str = "push",
    host: str = "http://127.0.0.1:8000",
    delivery_id: str | None = None,
    secret: str | None = None,
    verbose: bool = True
) -> dict | None:
    """Send a simulated GitHub webhook event with HMAC-SHA256 signature and delivery tracking."""
    data = load_fixture(event_type)
    payload_bytes = json.dumps(data).encode("utf-8")
    delivery = delivery_id or str(uuid.uuid4())

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "GitHub-Hookshot/GitPulse-TestRunner",
        "X-GitHub-Event": event_type,
        "X-GitHub-Delivery": delivery,
    }

    effective_secret = secret if secret is not None else (
        os.getenv("GITHUB_WEBHOOK_SECRET") or os.getenv("WEBHOOK_SECRET")
    )
    if effective_secret:
        sig = hmac.new(effective_secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
        headers["X-Hub-Signature-256"] = f"sha256={sig}"

    url = f"{host.rstrip('/')}/webhook"
    req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req) as response:
            body = response.read().decode("utf-8")
            parsed = json.loads(body)
            if verbose:
                print(f"[{event_type.upper()}] HTTP {response.status} -> Delivery: {delivery}")
                print(f"  Response: {parsed}")
            return parsed
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8")
        if verbose:
            print(f"[{event_type.upper()}] HTTP Error {e.code}: {err_body}")
        return {"error": e.code, "detail": err_body}
    except urllib.error.URLError as e:
        if verbose:
            print(f"Connection Error: {e.reason}. Is GitPulse Engine running at {url}?")
        return None


def main():
    parser = argparse.ArgumentParser(description="GitPulse Engine Webhook Test Runner & Simulation Tool")
    parser.add_argument("event", nargs="?", default="push", help="Event type: push, pull_request, issues, workflow_run, release, ping")
    parser.add_argument("--host", default="http://127.0.0.1:8000", help="Target GitPulse server URL")
    parser.add_argument("--delivery-id", default=None, help="Explicit X-GitHub-Delivery GUID")
    parser.add_argument("--secret", default=None, help="Override webhook HMAC secret")
    parser.add_argument("--count", type=int, default=1, help="Number of times to send the event")
    parser.add_argument("--dedup", action="store_true", help="Send payload twice with identical delivery ID to test deduplication")

    args = parser.parse_args()

    if args.dedup:
        delivery = args.delivery_id or str(uuid.uuid4())
        print(f"--- 1/2: Sending initial delivery ({delivery}) ---")
        res1 = send_test_webhook(args.event, host=args.host, delivery_id=delivery, secret=args.secret)
        print(f"\n--- 2/2: Resending duplicate delivery ({delivery}) ---")
        res2 = send_test_webhook(args.event, host=args.host, delivery_id=delivery, secret=args.secret)
        if res2 and res2.get("duplicate") is True:
            print("\n[SUCCESS] Webhook deduplication verified! Engine recognized duplicate delivery.")
        else:
            print("\n[INFO] Second delivery response:", res2)
        return

    for i in range(args.count):
        if args.count > 1:
            print(f"Sending event {i + 1}/{args.count}...")
        send_test_webhook(args.event, host=args.host, delivery_id=args.delivery_id, secret=args.secret)
        if i < args.count - 1:
            time.sleep(0.05)


if __name__ == "__main__":
    main()
