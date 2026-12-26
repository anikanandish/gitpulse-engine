"""Markdown digests for GitPulse push and pull request event logs."""

import argparse
import json
import html
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def load_events(path: str | Path) -> list[dict[str, Any]]:
    """Read a JSON array/export, one JSON object, or JSONL event log."""
    content = Path(path).read_text(encoding="utf-8").strip()
    if not content:
        return []
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in content.splitlines() if line.strip()]
    if isinstance(data, dict):
        data = data.get("events", [data])
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("Expected a JSON event object, array, export, or JSONL file")
    return data


def _fields(event: dict[str, Any]) -> tuple[str, str, str, dict[str, Any], str]:
    payload = event.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    kind = event.get("event_type") or event.get("type") or ""
    sender = event.get("sender") or (payload.get("sender") or {}).get("login", "unknown")
    repo_obj = payload.get("repository") or {}
    repo = event.get("repository") or repo_obj.get("full_name") or repo_obj.get("name") or "repository"
    pr = payload.get("pull_request") or {}
    when = pr.get("updated_at") or event.get("created_at") or event.get("timestamp") or payload.get("timestamp")
    return str(kind), str(sender), str(repo), payload, str(when or "")


def render_digest(events: list[dict[str, Any]], stale_days: int = 7, user: str | None = None,
                  now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)
    normalized = []
    for event in events:
        kind, sender, repo, payload, when_text = _fields(event)
        pr = payload.get("pull_request") or {}
        actor = str((pr.get("user") or {}).get("login") or sender)
        date = _date(when_text)
        normalized.append({"kind": kind, "sender": sender, "actor": actor, "repo": repo,
                           "payload": payload, "pr": pr, "date": date, "when": when_text})
    relevant = [e for e in normalized if e["kind"] in ("push", "pull_request")]
    recent = [e for e in relevant if e["date"] and e["date"] >= cutoff]
    lines = ["# PR Review & Activity Digest", "", f"Generated: {now.date().isoformat()} (last 7 days)", ""]
    if user:
        mine = [e for e in recent if e["sender"].casefold() == user.casefold() or e["actor"].casefold() == user.casefold()]
        lines += [f"## Activity for @{user}", ""]
        if mine:
            for e in mine:
                if e["kind"] == "push":
                    lines.append(f"- Push to **{e['repo']}** - {e['when']}")
                else:
                    pr = e["pr"]
                    title = pr.get("title") or e["payload"].get("title") or "Pull request"
                    number = pr.get("number") or e["payload"].get("number")
                    action = e["payload"].get("action", "updated")
                    lines.append(f"- PR {('#' + str(number) + ' ') if number else ''}**{title}** ({action}) - {e['repo']}, {e['when']}")
        else:
            lines.append("- No push or PR events found in the last 7 days.")
        open_prs = {}
        for e in normalized:
            if e["kind"] != "pull_request" or e["actor"].casefold() != user.casefold():
                continue
            pr = e["pr"]
            number = pr.get("number") or e["payload"].get("number")
            if number is None:
                continue
            key = (e["repo"], number)
            current = open_prs.get(key)
            if current is None or (e["date"] or datetime.min.replace(tzinfo=timezone.utc)) > (current["date"] or datetime.min.replace(tzinfo=timezone.utc)):
                open_prs[key] = e
        stale = [e for e in open_prs.values() if e["pr"].get("state", "open") == "open"
                 and e["payload"].get("action") != "closed" and e["date"] and now - e["date"] > timedelta(days=stale_days)]
        lines += ["", f"## Open PRs waiting over {stale_days} days", ""]
        if stale:
            for e in stale:
                pr = e["pr"]
                number = pr.get("number") or e["payload"].get("number")
                title = pr.get("title") or "Pull request"
                age = (now - e["date"]).days
                url = pr.get("html_url")
                link = f"[#{number} {title}]({url})" if url else f"#{number} {title}"
                lines.append(f"- {link} - {e['repo']}, open for {age} days.")
            lines += ["", "> Hi! Just checking in on this PR when you have a chance. I would appreciate any feedback or review. Thanks!"]
        else:
            lines.append("- None.")
    else:
        lines += ["## Repository activity (last 7 days)", ""]
        push_count = sum(e["kind"] == "push" for e in recent)
        pr_count = sum(e["kind"] == "pull_request" for e in recent)
        lines.append(f"- **{push_count} {'push' if push_count == 1 else 'pushes'}** and **{pr_count} PR {'event' if pr_count == 1 else 'events'}**")
        waiting = {}
        for e in normalized:
            if e["kind"] != "pull_request":
                continue
            pr = e["pr"]
            number = pr.get("number") or e["payload"].get("number")
            if number is None:
                continue
            key = (e["repo"], number)
            if key not in waiting or (e["date"] or datetime.min.replace(tzinfo=timezone.utc)) > (waiting[key]["date"] or datetime.min.replace(tzinfo=timezone.utc)):
                waiting[key] = e
        waiting = [e for e in waiting.values() if e["pr"].get("state", "open") == "open"
                   and e["payload"].get("action") not in ("closed", "merged") and e["date"]
                   and now - e["date"] > timedelta(days=stale_days)]
        lines += ["", f"## PRs waiting for review over {stale_days} days", ""]
        if waiting:
            for e in waiting:
                pr = e["pr"]
                number = pr.get("number") or e["payload"].get("number")
                title = pr.get("title") or "Pull request"
                url = pr.get("html_url")
                link = f"[#{number} {title}]({url})" if url else f"#{number} {title}"
                lines.append(f"- {link} by @{e['actor']} - {e['repo']}, {(now - e['date']).days} days.")
            lines += ["", "> Hi! Just checking in on this PR when you have a chance. I would appreciate any feedback or review. Thanks!"]
        else:
            lines.append("- None.")
        counts: dict[str, int] = {}
        for e in recent:
            counts[e["sender"]] = counts.get(e["sender"], 0) + 1
        lines += ["", "## Active contributors", ""]
        lines.extend([f"- @{name}: {count} {'event' if count == 1 else 'events'}" for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))] or ["- No activity found."])
    return "\n".join(lines) + "\n"


def render_html(markdown: str, username: str = "") -> str:
    """Render the digest's small Markdown subset as a standalone dark HTML page."""
    safe_username = html.escape(username, quote=True)
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_title = None
    current_lines: list[str] = []
    for raw in markdown.splitlines():
        if raw.startswith("## "):
            if current_title is not None:
                sections.append((current_title, current_lines))
            current_title, current_lines = raw[3:], []
        elif current_title is None:
            preamble.append(raw)
        else:
            current_lines.append(raw)
    if current_title is not None:
        sections.append((current_title, current_lines))

    def section_kind(title: str) -> str:
        lower = title.casefold()
        if lower.startswith("open prs waiting") or lower.startswith("prs waiting for review"):
            return "prs"
        if lower.startswith("activity for @") or lower.startswith("repository activity"):
            return "activity"
        return "other"

    if any(section_kind(title) == "prs" for title, _ in sections) and any(section_kind(title) == "activity" for title, _ in sections):
        sections.sort(key=lambda section: {"prs": 0, "activity": 1, "other": 2}[section_kind(section[0])])

    def render_lines(lines: list[str]) -> str:
        output = []
        in_list = False
        for raw in lines:
            line = raw.strip()
            if line.startswith("- "):
                if not in_list:
                    output.append("<ul>")
                    in_list = True
                item = html.escape(line[2:], quote=True)
                item = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", item)
                item = re.sub(r"\[(.+?)\]\((https?://[^ )]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', item)
                output.append(f"<li>{item}</li>")
            else:
                if in_list:
                    output.append("</ul>")
                    in_list = False
                if line.startswith("# "):
                    output.append(f"<h1>{html.escape(line[2:])}</h1>")
                elif line.startswith("> "):
                    output.append(f'<blockquote><p id="follow-up">{html.escape(line[2:])}</p><button type="button" onclick="copyFollowUp()">Copy</button><span id="copy-status" aria-live="polite"></span></blockquote>')
                elif line:
                    output.append(f"<p>{html.escape(line)}</p>")
        if in_list:
            output.append("</ul>")
        return "\n".join(output)

    body = [render_lines(preamble)]
    for title, lines in sections:
        kind = section_kind(title)
        section_id = "pr-section" if kind == "prs" else "activity-section" if kind == "activity" else ""
        panel_class = ' class="scroll-panel"' if section_id else ""
        id_attr = f' id="{section_id}"' if section_id else ""
        body.append(f"<section{panel_class}{id_attr}><h2>{html.escape(title)}</h2>{render_lines(lines)}</section>")
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GitPulse Digest</title><style>
:root{color-scheme:dark;scroll-behavior:smooth;font:15px/1.6 system-ui,-apple-system,Segoe UI,sans-serif;background:#0b1020;color:#e5eaf5}
body{max-width:760px;margin:0 auto;padding:40px 22px}h1{font-size:1.8rem;margin:0 0 8px}h2{font-size:1.1rem;margin:0 0 8px;color:#a9b8d4}
p{color:#9aa8c2}ul{list-style:none;padding:0;margin:8px 0}li{padding:12px 15px;margin:8px 0;background:#141c30;border:1px solid #25314b;border-radius:9px}
a{color:#8bb8ff}strong{color:#fff}blockquote{display:flex;align-items:center;gap:12px;margin:14px 0;padding:12px 15px;border-left:3px solid #6ea8fe;background:#141c30;border-radius:6px}
blockquote p{flex:1;margin:0;color:#dce6f7}button{border:1px solid #425678;border-radius:6px;background:#20304b;color:#fff;padding:7px 12px;cursor:pointer}button:hover{background:#2c4265}#copy-status{font-size:.85rem;color:#9cdbb1}
.sync{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 26px;padding:14px;background:#11192b;border:1px solid #25314b;border-radius:9px}.sync label{color:#a9b8d4}.sync input{background:#0b1020;border:1px solid #425678;border-radius:6px;color:#fff;padding:8px 10px}.sync span{color:#9cdbb1;font-size:.9rem}.sync button:disabled{opacity:.6;cursor:wait}
.scroll-panel{max-height:280px;overflow-y:auto;scrollbar-width:thin;scrollbar-color:#3b4c6b #11192b;padding:15px;margin:16px 0;background:#10182a;border:1px solid #202d45;border-radius:10px}.scroll-panel::-webkit-scrollbar{width:8px}.scroll-panel::-webkit-scrollbar-track{background:#11192b;border-radius:8px}.scroll-panel::-webkit-scrollbar-thumb{background:#3b4c6b;border-radius:8px}.scroll-panel::-webkit-scrollbar-thumb:hover{background:#52698f}
.jump-nav{display:flex;gap:8px;margin:-12px 0 22px}.jump-nav a{font-size:.85rem;text-decoration:none;border:1px solid #34435f;border-radius:6px;padding:5px 10px;color:#b7c7e3;background:#11192b}.jump-nav a:hover{background:#20304b}
</style></head><body><main><header class="sync"><label for="sync-user">GitHub username</label><input id="sync-user" value=""" + '"' + safe_username + '"' + """ maxlength="39" autocomplete="username"><button id="sync-button" type="button" onclick="syncFromGitHub()">Sync from GitHub</button><span id="sync-status" aria-live="polite"></span></header><nav class="jump-nav"><a href="#pr-section">Scroll to PRs</a><a href="#activity-section">Scroll to Activity</a></nav>""" + "\n".join(body) + """</main><script>
async function copyFollowUp(){const text=document.getElementById('follow-up').innerText;const status=document.getElementById('copy-status');try{await navigator.clipboard.writeText(text);status.textContent='Copied';}catch(e){status.textContent='Copy unavailable';}}
async function syncFromGitHub(){const input=document.getElementById('sync-user');const status=document.getElementById('sync-status');const button=document.getElementById('sync-button');const username=input.value.trim();if(!username){status.textContent='Enter a username';return;}button.disabled=true;status.textContent='Syncing…';try{const response=await fetch('/sync?username='+encodeURIComponent(username),{method:'POST'});const result=await response.json();if(!response.ok)throw new Error(result.detail||'Sync failed');status.textContent='Synced '+result.synced+' PRs';window.location.href='/digest/view?user='+encodeURIComponent(username);}catch(error){status.textContent=error.message;}finally{button.disabled=false;}}
</script></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", nargs="?", default="samples/digest_events.jsonl", help="JSON or JSONL event log")
    parser.add_argument("--user", help="Show contributor view for this GitHub username")
    parser.add_argument("--stale-days", type=int, default=7, help="Age threshold for waiting PRs (default: 7)")
    args = parser.parse_args()
    if args.stale_days < 0:
        parser.error("--stale-days must be zero or greater")
    try:
        print(render_digest(load_events(args.log), args.stale_days, args.user), end="")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
