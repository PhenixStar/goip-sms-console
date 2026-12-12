"""JSON API routes of the console. Every route here already passed the login check."""
from __future__ import annotations

import re
import time

from .config_editor import ConfigError

_GROUP_PATH = re.compile(r"^/api/config/([a-z_]+)$")
_PROPOSAL_PATH = re.compile(r"^/api/proposals/(\d+)/(apply|reject)$")


def route(app, method: str, path: str, data: dict):
    """Return a JSON-able result, or None when the path is unknown."""
    if method == "GET":
        return _get(app, path, data)
    return _post(app, path, data)


def _get(app, path: str, q: dict):
    if path == "/api/status":
        push = app.push
        return {
            "status": app.poller.status, "age_s": round(time.time() - app.poller.status_at, 1),
            "error": app.poller.error, "model": app.settings.ollama_model,
            "down_for_s": round(time.time() - app.poller.down_since) if app.poller.down_since else 0,
            "inbox_latest_id": app.store.latest_sms_id(),
            "push": {"enabled": bool(push), "port": app.settings.push_port,
                     "clients": {k: round(time.time() - v) for k, v in (push.last_seen if push else {}).items()}},
        }
    if path == "/api/inbox":
        limit = max(1, min(int(q.get("limit", 200)), 1000))
        messages = app.store.list_sms(limit + 1, int(q["before"]) if q.get("before") else None,
                                      str(q.get("q", "")).strip()[:100], int(q["line"]) if q.get("line") else None)
        # One row more than asked tells the page whether a "load older" would find anything.
        return {"messages": messages[:limit], "more": len(messages) > limit, "lines": app.store.sms_lines()}
    if path == "/api/outbox":
        return {"items": app.store.list_outbox()}
    if path == "/api/config/groups":
        return {"groups": app.editor.groups()}
    m = _GROUP_PATH.match(path)
    if m:
        return app.editor.describe(m.group(1))
    if path == "/api/snapshots":
        return {"snapshots": app.store.list_snapshots()}
    if path == "/api/proposals":
        return {"proposals": app.store.list_proposals()}
    if path == "/api/audit":
        return {"audit": app.store.list_audit()}
    if path == "/api/push-raw":
        return {"datagrams": app.store.list_push_raw()}
    if path == "/api/send-status":
        return app.send_status(int(q["id"]), int(q["line"]))
    return None


def _post(app, path: str, body: dict):
    if path == "/api/refresh":
        app.poller.poll_once()
        return {"ok": not app.poller.error, "error": app.poller.error}
    if path == "/api/send-sms":
        return app.send("sms", int(body["line"]), str(body["number"]).strip(), str(body["text"]))
    if path == "/api/send-ussd":
        return app.send("ussd", int(body["line"]), str(body["code"]).strip(), "")
    if path == "/api/config/preview":
        changes = _string_map(body["changes"])
        return {"diff": app.editor.preview(str(body["group"]), str(body["form"]), changes)}
    if path == "/api/config/apply":
        if body.get("confirm") is not True:
            raise ConfigError("confirmation is required to change the device")
        changes = _string_map(body["changes"])
        rows = [{"group": str(body["group"]), "form": str(body["form"]), "field": k, "value": v}
                for k, v in changes.items()]
        return {"results": app.apply_changes(rows, "edited in the console")}
    if path == "/api/config/restore-preview":
        snap, changes = app.editor.restore_changes(int(body["snapshot_id"]))
        return {"group": snap["grp"], "form": snap["form_id"],
                "diff": app.editor.preview(snap["grp"], snap["form_id"], changes)}
    if path == "/api/config/restore":
        if body.get("confirm") is not True:
            raise ConfigError("confirmation is required to change the device")
        snap, changes = app.editor.restore_changes(int(body["snapshot_id"]))
        rows = [{"group": snap["grp"], "form": snap["form_id"], "field": k, "value": v}
                for k, v in changes.items()]
        return {"results": app.apply_changes(rows, f"restore of snapshot {snap['id']}")}
    if path == "/api/ai/ask":
        question = str(body["question"]).strip()[:1000]
        if not question:
            raise ConfigError("please type a request")
        reply = app.assistant.ask(question, app.poller.status)
        reply["id"] = app.store.add_proposal(question, reply["answer"], reply["changes"])
        app.store.audit("ai-ask", {"question": question, "changes": len(reply["changes"]),
                                   "dropped": len(reply["dropped"])})
        return reply
    m = _PROPOSAL_PATH.match(path)
    if m:
        proposal = app.store.get_proposal(int(m.group(1)))
        if proposal is None or proposal["status"] != "pending":
            raise ConfigError("this proposal is not pending any more")
        if m.group(2) == "reject":
            app.store.set_proposal_status(proposal["id"], "rejected")
            return {"ok": True}
        if body.get("confirm") is not True:
            raise ConfigError("confirmation is required to change the device")
        results = app.apply_changes(proposal["changes"], f"AI proposal {proposal['id']}: {proposal['question'][:120]}")
        app.store.set_proposal_status(proposal["id"], "applied")
        return {"results": results}
    return None


def _string_map(value) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ConfigError("no changes given")
    return {str(k): "" if v is None else str(v) for k, v in value.items()}
