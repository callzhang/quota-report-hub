"""Read the current credential's quota without starting an inference turn."""
from __future__ import annotations

import json
import math
import socket
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from quota_reporters import (
    CODEX_FREE_PLAN_ERROR, access_token_fingerprint, auth_metadata, empty_windows,
    human_plan_name, read_json, reporter_name,
)

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
REQUEST_TIMEOUT_SECONDS = 20
CODEX_ACCESS_TOKEN_REJECTED = "codex access token rejected"
CODEX_USAGE_UNAVAILABLE = "codex ordinary usage unavailable"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_usage(request):
    # The access token must never follow a redirect to another host.
    return urllib.request.build_opener(NoRedirect()).open(request, timeout=REQUEST_TIMEOUT_SECONDS)


def probe_codex_quota(auth_path: Path) -> dict:
    metadata = auth_metadata(auth_path)
    now = datetime.now(timezone.utc)
    base = {
        "source": "codex", "hostname": socket.gethostname(), "reporter_name": reporter_name(),
        "reported_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        **{k: metadata.get(k) for k in ("account_id", "provider_account_id", "access_token_fingerprint", "email", "name", "plan_name", "auth_last_refresh", "auth_path")},
        "usage_summary": {"probe_kind": "quota_only"}, "windows": empty_windows(),
    }
    auth = read_json(auth_path)
    tokens = auth.get("tokens") or {}
    if (
        not tokens.get("account_id") or not tokens.get("access_token")
        or not metadata.get("access_token_fingerprint")
        or tokens.get("account_id") != metadata.get("provider_account_id")
        or access_token_fingerprint(auth, "codex") != metadata.get("access_token_fingerprint")
    ):
        return {**base, "status": "error", "error": "codex auth changed during quota read"}
    request = urllib.request.Request(USAGE_URL, headers={
        "Authorization": "Bearer " + str(tokens.get("access_token") or ""),
        "ChatGPT-Account-Id": str(tokens.get("account_id") or ""),
        "User-Agent": "codex-cli", "Accept": "application/json",
    })
    try:
        with open_usage(request) as response:
            body = response.read(2 * 1024 * 1024 + 1)
            if len(body) > 2 * 1024 * 1024:
                raise ValueError("quota response too large")
            usage = json.loads(body)
    except urllib.error.HTTPError as exc:
        return {**base, "status": "error", "error": CODEX_ACCESS_TOKEN_REJECTED if exc.code == 401 else "codex quota request unavailable"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return {**base, "status": "error", "error": "codex quota request unavailable"}
    if not isinstance(usage, dict) or usage.get("account_id") != metadata.get("provider_account_id"):
        return {**base, "status": "error", "error": "codex quota account mismatch"}
    limits = usage.get("rate_limit")
    if not isinstance(limits, dict):
        return {**base, "status": "error", "error": "codex returned no rate limits"}
    if limits.get("allowed") is False:
        # Which window shut the account, so the person can be told why and until when. With several
        # exhausted, the account is back only once the last of them resets.
        spent = [
            window for window in (limits.get("primary_window"), limits.get("secondary_window"))
            if isinstance(window, dict) and window.get("used_percent") == 100
            and isinstance(window.get("reset_at"), (int, float))
        ]
        blocked = max(spent, key=lambda window: window["reset_at"], default=None)
        return {
            **base, "status": "error", "error": CODEX_USAGE_UNAVAILABLE,
            "blocked_window_seconds": blocked.get("limit_window_seconds") if blocked else None,
            "blocked_until": blocked["reset_at"] if blocked else None,
        }
    windows = empty_windows()
    for slot in ("primary_window", "secondary_window"):
        window = limits.get(slot)
        if not isinstance(window, dict):
            continue
        duration = window.get("limit_window_seconds")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            continue
        key = {18000: "5h", 604800: "1week"}.get(duration)
        used, reset = window.get("used_percent"), window.get("reset_at")
        if (
            key is None or isinstance(used, bool) or not isinstance(used, (int, float))
            or not math.isfinite(used) or not 0 <= used <= 100
        ):
            continue
        unstarted = reset is None and used == 0
        if not unstarted and (
            isinstance(reset, bool) or not isinstance(reset, (int, float))
            or not math.isfinite(reset) or reset <= now.timestamp()
        ):
            continue
        if windows[key] is not None:
            return {**base, "status": "error", "error": "codex returned duplicate quota windows"}
        reset_at = None
        if not unstarted:
            try:
                reset_at = datetime.fromtimestamp(reset, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            except (OverflowError, OSError, ValueError):
                continue
        windows[key] = {"used_percent": float(used), "remaining_percent": round(100 - used, 1), "window_minutes": int(duration // 60), "reset_in_seconds": None if unstarted else max(int(reset - now.timestamp()), 0), "reset_at": reset_at}
    if windows["1week"] is None:
        if human_plan_name(usage.get("plan_type")) == "Free":
            return {**base, "status": "error", "error": CODEX_FREE_PLAN_ERROR, "plan_name": "Free"}
        return {**base, "status": "error", "error": "codex returned no complete weekly quota"}
    return {**base, "status": "ok", "error": None, "plan_name": human_plan_name(usage.get("plan_type")) or base["plan_name"], "windows": windows, "usage_summary": {"probe_kind": "quota_only", "meter": {"limit_id": "codex", "limit_name": None, "individual_limit": None}, "ordinary_usage_allowed": limits.get("allowed"), "rate_limit_reached_type": usage.get("rate_limit_reached_type")}}
