"""Private command-center view. Public GitHub reporter shape is unchanged."""
from __future__ import annotations

import json
import re
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler, Request

from tools.github_status_reporter import BACKEND, TELEGRAM, observe, _safe_snapshot
from tools.telegram_poll_identity import HEX64, digest

SHA = re.compile(r"[0-9a-f]{40}\Z")
IDENTITY_FIELDS = ("database", "process", "bot")
HEALTH = BACKEND + "/api/health"
TG_HEALTH = TELEGRAM + "/health"
ALLOWED = frozenset((HEALTH, TG_HEALTH, BACKEND + "/api/robot/state",
                     BACKEND + "/api/scanner/status", BACKEND + "/api/robot/autopilot",
                     BACKEND + "/api/open-positions", BACKEND + "/api/robot/protection-health"))
MAX_HTTP = 2 * 1024 * 1024


def _hex(value):
    return value if type(value) is str and HEX64.fullmatch(value) else ""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("unexpected loopback redirect")


def fetch_local(url):
    if url not in ALLOWED:
        raise ValueError("unapproved observation URL")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(Request(url, headers={"Accept": "application/json"}, method="GET"),
                     timeout=3) as reply:
        raw = reply.read(MAX_HTTP + 1)
    if len(raw) > MAX_HTTP:
        raise ValueError("observation too large")
    result = json.loads(raw)
    if type(result) is not dict:
        raise ValueError("invalid observation")
    return result


def _owner(health):
    if (type(health) is not dict or health.get("ok") is not True
            or health.get("component") != "paper_backend"
            or health.get("mode") != "paper" or health.get("paper_live_safe") is not True):
        return None
    db, instance, build = health.get("database_identity"), health.get("process_instance_id"), health.get("build_sha")
    if (not _hex(db) or type(instance) is not str or not 1 <= len(instance) <= 128
            or type(build) is not str or SHA.fullmatch(build) is None):
        return None
    return db, instance, build


def observe_contour(fetch=fetch_local):
    """Reuse the existing observer; prove one process across its reads."""
    samples = {}

    def record(url):
        reply = fetch(url)
        if url in (HEALTH, TG_HEALTH):
            samples[url] = reply
        return reply

    status = _safe_snapshot(observe(fetch=record))
    identity = dict.fromkeys(IDENTITY_FIELDS, "")
    if status["backend"] == "REACHABLE":
        before = _owner(samples.get(HEALTH))
        if before is not None:
            after = _owner(fetch(HEALTH))
            if before != after or status["backend_build_sha"] != before[2]:
                raise ValueError("PAPER owner changed during observation")
            db, instance, _ = before
            identity["database"] = db
            identity["process"] = digest(instance, "BybitScanner-PAPER-Process-v1")
            tg = samples.get(TG_HEALTH, {})
            if tg.get("component") == "telegram_monitoring" and tg.get("status") == "ready":
                if tg.get("database_identity") == db:
                    identity["bot"] = _hex(tg.get("poller_identity"))
                else:
                    status["telegram"] = "UNAVAILABLE"
                    status["assessment"] = "ATTENTION"
        # Older health payloads stay useful but cannot prove independence.
    return {"status": status, "identity": identity}


def validated_contour(raw):
    """Accept legacy coarse observer output, never infer missing identities."""
    if type(raw) is not dict:
        raise ValueError("invalid contour")
    if set(raw) == {"status", "identity"}:
        status = _safe_snapshot(raw["status"])
        identity = raw["identity"]
        if type(identity) is not dict or set(identity) != set(IDENTITY_FIELDS):
            raise ValueError("invalid contour identity")
        if any(value != "" and not _hex(value) for value in identity.values()):
            raise ValueError("invalid contour identity")
        if status["backend"] != "REACHABLE":
            identity = dict.fromkeys(IDENTITY_FIELDS, "")
        elif not identity["database"] or not identity["process"]:
            identity = dict.fromkeys(IDENTITY_FIELDS, "")
        elif status["telegram"] != "READY":
            identity = {**identity, "bot": ""}
        return {"status": status, "identity": identity}
    return {"status": _safe_snapshot(raw), "identity": dict.fromkeys(IDENTITY_FIELDS, "")}


def compare_contours(pc, vps):
    """Only compare current observations, not command authority or host acceptance."""
    if not pc or not vps:
        return "UNKNOWN"
    if all(pc.get(k) and vps.get(k) for k in ("database", "process")):
        if pc["database"] == vps["database"] or pc["process"] == vps["process"]:
            return "PAPER_IDENTITY_COLLISION"
        if pc.get("bot") and vps.get("bot"):
            return "TELEGRAM_COLLISION" if pc["bot"] == vps["bot"] else "SEPARATE_OBSERVED"
        return "PAPER_SEPARATE_TELEGRAM_UNKNOWN"
    return "UNKNOWN"


if __name__ == "__main__":
    print(json.dumps(observe_contour(), separators=(",", ":")))
