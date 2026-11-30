#!/usr/bin/env python3

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

from install_quota_guard import (
    CRON_MARKER,
    ERROR_LOG_PATH,
    LOG_PATH,
    LABEL as SCHEDULER_LABEL,
    PLIST_PATH as LAUNCH_AGENT_PLIST_PATH,
    WINDOWS_TASK_NAME,
    install_linux_crontab,
    install_windows_task_scheduler,
    load_launch_agent,
    trim_guard_log,
    write_plist,
)
from quota_reporters import (
    CODEX_FREE_PLAN_ERROR,
    CLAUDE_HOME,
    CLAUDE_LOGGED_OUT_ERROR,
    CLIENT_VERSION,
    KNOWN_AUTH_PATH,
    SEED_STATE_NOT_LOGGED_IN,
    SEED_STATE_POOLED,
    SEED_STATE_READY,
    SOURCE_AUTH_PATH,
    auth_metadata,
    auth_json_is_stripped,
    cli_auth_seed_state,
    complete_codex_refresh_handoff,
    access_token_fingerprint,
    adopt_hub_token_identity,
    reporter_installation_id,
    claude_auth_blob_metadata,
    detect_claude_custom_provider_env,
    discover_codex_executable,
    fetch_auth_pool_status,
    seed_guidance_lines,
    account_upload_excluded,
    fetch_best_auth,
    fetch_upload_exclusions,
    known_auth_state_for_source,
    read_known_auth_state,
    CLAUDE_AT_ONLY_TOKEN_REJECTED,
    fetched_auth_near_expiry,
    install_claude_credentials,
    seed_claude_desktop_from_pool_credential,
    local_access_token_seconds_left,
    restart_claude_app_if_idle,
    iso_now,
    load_config,
    move_config_off_retired_hub,
    known_codex_refresh_handoff,
    pending_codex_owner_repair,
    post_auth_pool_quota,
    probe_claude,
    probe_codex,
    read_claude_oauth_credentials,
    reporter_name,
    runtime_cli_path,
    sync_current_claude_auth_pool,
    sync_current_codex_auth_pool,
    set_known_codex_refresh_handoff,
    write_claude_keychain_credentials,
    write_known_auth_state,
)
import token_usage_repair
from token_usage_collector import collect_and_report_token_usage
from token_usage_state import TokenUsageState

DEFAULT_SELF_UPDATE_REPO = "callzhang/quota-report-hub"
DEFAULT_SELF_UPDATE_REF = "main"
SELF_UPDATE_STATE_PATH = Path.home() / ".agents" / "auth" / "quota-reporter-self-update.json"
# Long enough to keep a stack trace's first line, short enough that a runaway message cannot push a
# heartbeat past what the hub will accept.
SELF_UPDATE_ERROR_MAX_LENGTH = 300
# How often a hub refusal may force a full re-copy of the skill tree, as opposed to the ordinary
# already-current check. One hour: long enough that a fleet cannot spend GitHub's unauthenticated
# rate limit on it, short enough that a machine the hub is refusing recovers within the hour.
SELF_UPDATE_FORCE_INTERVAL_SECONDS = 60 * 60
# The one-time usage repair costs a multi-gigabyte parse, so a failing one retries on its own clock
# rather than on the guard's fifteen-minute one.
USAGE_REPAIR_ATTEMPT_KEY = "repair_attempted_at"
USAGE_REPAIR_RETRY_SECONDS = 6 * 60 * 60
HUB_NOTICE_STATE_PATH = Path.home() / ".agents" / "auth" / "quota-reporter-hub-notices.json"
HUB_NOTICE_REPEAT_SECONDS = 6 * 60 * 60
PROBE_FAILURE_STATE_PATH = Path.home() / ".agents" / "auth" / "quota-reporter-probe-failures.json"
# Three consecutive failed runs is ~45 minutes of a guard that is alive but blind. Below that it is
# usually a laptop waking up mid-run or a flaky DNS lookup, and a toast would just be noise.
PROBE_FAILURE_NOTIFY_THRESHOLD = 3
PROBE_FAILURE_REPEAT_SECONDS = 6 * 60 * 60
SKILL_ROOT = Path(__file__).resolve().parents[1]
AUTH_POOL_MISSING_CONFIG_TEXT = "auth pool not configured (run install_quota_guard.py)"
DESKTOP_SHORTCUT_DISPLAY_NAME = "刷新code账号"
DESKTOP_SHORTCUT_NAME_DARWIN = f"{DESKTOP_SHORTCUT_DISPLAY_NAME}.command"
DESKTOP_SHORTCUT_NAME_WINDOWS = f"{DESKTOP_SHORTCUT_DISPLAY_NAME}.lnk"
CODEX_ACTIVITY_SNAPSHOT_PATH = Path.home() / ".agents" / "auth" / "codex-activity.json"
CODEX_ACTIVITY_MAX_AGE_SECONDS = 120


def install_auth_with_usage_boundary(
    *,
    provider: str,
    from_account_id: str | None,
    to_account_id: str | None,
    usage_state: TokenUsageState | None,
    write_auth,
    read_installed_account,
    now_iso=iso_now,
) -> dict:
    switch_id = None
    switched = from_account_id != to_account_id
    if usage_state is None:
        write_auth()
        return {"switch_id": None, "switched": switched}
    if switched:
        prepared_at = now_iso()
        switch_id = usage_state.prepare_account_switch(
            provider=provider,
            from_account_id=from_account_id,
            to_account_id=to_account_id,
            prepared_at=prepared_at,
        )
    try:
        write_auth()
        observed_account_id = read_installed_account()
        if observed_account_id != to_account_id:
            raise RuntimeError(
                f"{provider} auth verification failed: expected installed account {to_account_id!r}, "
                f"observed {observed_account_id!r}"
            )
    except Exception:
        if switch_id is not None:
            try:
                observed_account_id = read_installed_account()
            except Exception:
                observed_account_id = object()
            if observed_account_id == to_account_id:
                usage_state.finalize_account_switch(switch_id, finalized_at=now_iso())
            elif observed_account_id == from_account_id:
                usage_state.cancel_account_switch(switch_id, cancelled_at=now_iso())
        raise
    if switch_id is not None:
        usage_state.finalize_account_switch(switch_id, finalized_at=now_iso())
    return {"switch_id": switch_id, "switched": switched}


def auth_json_digest(auth_json: str | None) -> str | None:
    if auth_json is None:
        return None
    return hashlib.sha256(auth_json.encode("utf-8")).hexdigest()


def fetched_auth_digest(auth_record: dict | None) -> str | None:
    auth_record = auth_record or {}
    return auth_json_digest(auth_record.get("auth_json")) or auth_record.get("digest")


def read_self_update_state(state_path: Path = SELF_UPDATE_STATE_PATH) -> dict:
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_self_update_state(state: dict, state_path: Path = SELF_UPDATE_STATE_PATH) -> dict:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    state_path.chmod(0o600)
    return state


def github_latest_sha(repo: str = DEFAULT_SELF_UPDATE_REPO, ref: str = DEFAULT_SELF_UPDATE_REF, timeout: int = 20) -> str:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/commits/{ref}",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "quota-reporter-self-update",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code not in {403, 429}:
            raise
        return github_latest_sha_from_atom(repo=repo, ref=ref, timeout=timeout)
    sha = payload.get("sha")
    if not sha:
        raise RuntimeError(f"GitHub response did not include a commit sha for {repo}@{ref}")
    return str(sha)


def github_latest_sha_from_atom(
    repo: str = DEFAULT_SELF_UPDATE_REPO,
    ref: str = DEFAULT_SELF_UPDATE_REF,
    timeout: int = 20,
) -> str:
    request = urllib.request.Request(
        f"https://github.com/{repo}/commits/{ref}.atom",
        headers={"User-Agent": "quota-reporter-self-update"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        root = ET.fromstring(response.read())
    namespace = {"atom": "http://www.w3.org/2005/Atom"}
    commit_id = root.findtext("atom:entry/atom:id", default="", namespaces=namespace)
    sha = commit_id.rsplit("/", 1)[-1]
    if len(sha) != 40 or any(character not in "0123456789abcdefABCDEF" for character in sha):
        raise RuntimeError(f"GitHub Atom feed did not include a commit sha for {repo}@{ref}")
    return sha.lower()


def download_github_tarball(repo: str, sha: str, destination: Path, timeout: int = 60) -> Path:
    archive_path = destination / "quota-report-hub.tar.gz"
    request = urllib.request.Request(
        f"https://codeload.github.com/{repo}/tar.gz/{sha}",
        headers={"User-Agent": "quota-reporter-self-update"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        archive_path.write_bytes(response.read())
    return archive_path


def unpack_skill_from_tarball(archive_path: Path, destination: Path) -> Path:
    # Extracted by hand rather than with extractall(filter="data"): that keyword only exists from
    # Python 3.9.17 / 3.12, and macOS ships /usr/bin/python3 as 3.9.6, where it raises TypeError and
    # leaves the machine unable to ever self-update (melody, 2026-10-20). Only plain files and
    # directories are accepted, which is the part of the "data" filter this archive needs.
    root = destination.resolve()
    with tarfile.open(archive_path, "r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            member_path = (destination / member.name).resolve()
            if root not in [member_path, *member_path.parents]:
                raise RuntimeError(f"Unsafe path in downloaded archive: {member.name}")
            if not (member.isfile() or member.isdir()):
                raise RuntimeError(f"Unsupported entry in downloaded archive: {member.name}")
        for member in members:
            target = destination / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.extractfile(member).read())
            target.chmod(member.mode & 0o755 | 0o600)
    candidates = sorted(destination.glob("*/skills/quota-reporter"))
    if not candidates:
        raise RuntimeError("Downloaded repository did not contain skills/quota-reporter")
    return candidates[0]


def copy_skill_tree(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        target = destination / item.name
        if item.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(item, target)
        else:
            shutil.copy2(item, target)


def self_update_skill(
    *,
    repo: str = DEFAULT_SELF_UPDATE_REPO,
    ref: str = DEFAULT_SELF_UPDATE_REF,
    skill_root: Path = SKILL_ROOT,
    state_path: Path = SELF_UPDATE_STATE_PATH,
    force: bool = False,
    now: Callable[[], str] = iso_now,
) -> dict:
    """Pull the skill tree forward to the tip of `ref`, and record what happened either way.

    The outcome is persisted, not just returned, because the only caller that used it ran before
    the guard did and threw the result away. A machine whose updater has been failing for weeks
    looked exactly like a machine that was already current -- and the field that would have told us
    apart lived in the very version it had not taken. Recording it here is what puts the failure in
    the heartbeat, so a stale client is visible from the hub instead of only from the machine.

    `force` skips the already-current shortcut. The recorded sha is a claim about what was copied,
    and a client the hub is refusing has already proved that claim wrong, so on a refusal we re-copy
    the tree rather than trusting the state file that said we were fine.
    """
    checked_at = now()
    state = read_self_update_state(state_path)
    try:
        latest_sha = github_latest_sha(repo=repo, ref=ref)
        current_sha = state.get("last_applied_sha")
        if current_sha == latest_sha and not force:
            write_self_update_state(
                {**state, "last_checked_at": checked_at, "last_ok": True, "last_error": None},
                state_path,
            )
            return {"ok": True, "updated": False, "reason": "already_current", "sha": latest_sha}

        with tempfile.TemporaryDirectory(prefix="quota-reporter-update-") as temp_dir:
            temp_path = Path(temp_dir)
            archive_path = download_github_tarball(repo, latest_sha, temp_path)
            downloaded_skill = unpack_skill_from_tarball(archive_path, temp_path)
            copy_skill_tree(downloaded_skill, skill_root)

        write_self_update_state(
            {
                "repo": repo,
                "ref": ref,
                "last_applied_sha": latest_sha,
                "skill_root": str(skill_root),
                "last_checked_at": checked_at,
                "last_ok": True,
                "last_error": None,
            },
            state_path,
        )
        return {"ok": True, "updated": True, "from_sha": current_sha, "to_sha": latest_sha}
    except Exception as error:
        message = str(error)[:SELF_UPDATE_ERROR_MAX_LENGTH]
        # Keep last_applied_sha untouched: it still describes the tree on disk. Only the freshness
        # of the check is news, and overwriting the sha here would make a failed update look like a
        # successful downgrade.
        try:
            write_self_update_state(
                {**state, "last_checked_at": checked_at, "last_ok": False, "last_error": message},
                state_path,
            )
        except Exception:
            pass
        return {"ok": False, "updated": False, "error": message}


def remaining_percent(payload: dict, window_key: str) -> float:
    window = (payload.get("windows") or {}).get(window_key) or {}
    value = window.get("remaining_percent")
    return float(value) if value is not None else -1.0


def is_hard_invalidated(payload: dict) -> bool:
    return payload.get("status") == "error" and payload.get("error") in {
        "auth invalidated (token_invalidated)",
        "auth failed (401 unauthorized)",
        "refresh_token_rejected",
        "claude auth invalid (authentication_error)",
        "claude auth email unavailable",
        CLAUDE_LOGGED_OUT_ERROR,
    }


# One guard cycle. Below this the deferral in maybe_replace_claude_auth cannot be retried before the
# token dies, so waiting for an in-place refresh that is not coming just buys an outage.
DEFER_MIN_ACCESS_TOKEN_SECONDS = 15 * 60


def current_auth_cannot_wait(
    payload: dict, known_auth_path: Path, *, claude_home=None, now: float | None = None
) -> bool:
    """True when keeping the current credential another cycle risks going dark.

    Either the access token was just refused, or it expires before the next guard run. The
    different-account deferral below is justified only while the current token still has life —
    its own comment says so — and routing a rejected AT-only token into refresh_current made that
    premise false: every cycle deferred, nothing refreshed, and the machine sat on a dead token for
    80 minutes before anything escalated.
    """
    if needs_fresh_access_token(payload):
        return True
    # A lapsed pool credential has no OAuth record left to read an expiry from, so the clock below
    # cannot see it -- but a logged-out CLI is the clearest case of a credential that cannot wait.
    if claude_logged_out_after_pool_fetch(payload, known_auth_path):
        return True
    seconds_left = local_access_token_seconds_left("claude", claude_home=claude_home, now=now)
    return seconds_left is not None and seconds_left < DEFER_MIN_ACCESS_TOKEN_SECONDS


def needs_fresh_access_token(payload: dict) -> bool:
    """An AT-only client whose access token was rejected. NOT hard invalidation: it has no refresh
    token to test, so it cannot know whether the credential died or the request was simply refused.
    The recovery is the same one a near-expiry AT gets — ask the hub, which holds the real RT, to
    refresh THIS account. Deliberately absent from is_hard_invalidated so a transient 401 can no
    longer mark a working account dead for every borrower."""
    return payload.get("status") == "error" and payload.get("error") == CLAUDE_AT_ONLY_TOKEN_REJECTED


def claude_logged_out_after_pool_fetch(payload: dict, known_auth_path: Path) -> bool:
    """A CLI that reports "logged out" while the credential on this machine came from the pool.

    A pool-fetched credential is access-token-only, so when its token lapses the CLI has nothing to
    refresh with and says it is logged out. That is the same condition `needs_fresh_access_token`
    describes -- not evidence that the account died, and not a person signing out -- and the cure
    is the same: ask the hub, which holds the refresh token, to renew THIS account. Treating it as
    a hard invalidation instead sends a plain replacement request, which excludes the current
    account; when that account is the only one in the pool (derek@, 2026-10-15) there is nothing to
    be handed and the machine stays logged out indefinitely."""
    if payload.get("status") != "error" or payload.get("error") != CLAUDE_LOGGED_OUT_ERROR:
        return False
    state = known_auth_state_for_source(read_known_auth_state(known_auth_path), "claude")
    return state.get("state_source") == "fetched_from_auth_pool"


def refresh_token_rejected(payload: dict) -> bool:
    if payload.get("error") == "refresh_token_rejected":
        return True
    usage_summary = payload.get("usage_summary") or {}
    token_refresh = usage_summary.get("token_refresh") or {}
    if token_refresh.get("status") == "auth_rejected":
        return True
    # Client reports can stay healthy on the last access token after the pool's refresh token has
    # already been refused. The server deliberately carries that worker verdict forward while the
    # row's top-level status/error continue to describe the still-working access token. Owner repair
    # must follow the pooled credential verdict, not wait for the access token to expire too.
    central_refresh = usage_summary.get("central_refresh") or {}
    if central_refresh.get("auth_rejected") is True:
        return True
    return (payload.get("refresh_validity") or {}).get("status") == "rejected"


def source_needs_replacement(payload: dict, threshold_percent: float, weekly_threshold_percent: float) -> bool:
    if not payload:
        return False
    if is_hard_invalidated(payload):
        return True
    # The provider can separately refuse inference because a workspace credit bucket is empty even
    # while the measured 5h/week subscription windows remain healthy. That account is unavailable
    # and a replacement can restore service, but this must not masquerade as synthetic 0% quota.
    if payload.get("error") == "codex workspace out of credits":
        return True
    # A lapsed plan is unavailability too: the probe only emits this when the response held nothing
    # but a window the hub cannot place, so it is not a lone upstream "free" label.
    if payload.get("error") == CODEX_FREE_PLAN_ERROR:
        return True
    if payload.get("status") != "ok":
        return False
    # A limit-hit probe reports no windows at all -- "unusable until T" travels as
    # exhausted_until. The payload here is this run's fresh probe result, so any exhausted_until
    # it carries is current by construction; no clock comparison needed.
    if payload.get("exhausted_until"):
        return True
    # Both sources use the same rule: each window the probe actually saw is held to its threshold,
    # and an absent window (Codex tiers without a 5h limit) simply does not constrain. Plus-tier
    # Codex accounts still meter a 5h window, so it must keep triggering rotation.
    five_hour_remaining = remaining_percent(payload, "5h")
    weekly_remaining = remaining_percent(payload, "1week")
    if five_hour_remaining < 0 and weekly_remaining < 0:
        return False
    if five_hour_remaining >= 0 and five_hour_remaining < threshold_percent:
        return True
    if weekly_remaining >= 0 and weekly_remaining < weekly_threshold_percent:
        return True
    return False


# Reasons a same-cycle auth-pool sync can report that still mean "the hub has no confirmed copy
# of the current account" -- a manual --switch-account must refuse rather than exclude an account
# id the hub cannot actually recognize as the caller's own.
_SYNC_REASONS_NOT_ON_HUB = {"missing_auth", "free_plan_excluded", "free_plan_removed_from_auth_pool", "upload_excluded"}


def current_account_confirmed_on_hub(sync_outcome: dict | None) -> bool:
    if not sync_outcome or sync_outcome.get("ok") is not True:
        return False
    return sync_outcome.get("reason") not in _SYNC_REASONS_NOT_ON_HUB


def quota_payload_has_window(payload: dict) -> bool:
    if not payload:
        return False
    for window_key in ("5h", "1week"):
        window = (payload.get("windows") or {}).get(window_key) or {}
        if window.get("remaining_percent") is not None:
            return True
    return False


def quota_payload_has_complete_windows(payload: dict) -> bool:
    if not payload:
        return False
    for window_key in ("5h", "1week"):
        window = (payload.get("windows") or {}).get(window_key) or {}
        if window.get("remaining_percent") is None or not window.get("reset_at"):
            return False
    return True


def quota_payload_has_complete_window(payload: dict, window_key: str) -> bool:
    if not payload:
        return False
    window = (payload.get("windows") or {}).get(window_key) or {}
    return window.get("remaining_percent") is not None and bool(window.get("reset_at"))


def quota_payload_should_report(payload: dict | None) -> bool:
    if not payload or not payload.get("account_id"):
        return False
    if is_hard_invalidated(payload):
        return True
    return payload.get("status") == "ok" and quota_payload_has_window(payload)


def quota_payload_is_reportable(source: str, payload: dict | None) -> bool:
    """Whether the hub would accept this payload as a quota report.

    Mirrors codexClientPayloadAccepted / ingestClientQuota in lib/quota-ingest.js -- posting a
    payload the hub will discard just burns a request. Accepted codex shapes: hard invalidation,
    complete weekly window, or exhausted_until. Workspace-credit exhaustion is an availability
    error, not quota; it travels through the heartbeat while quota_payload stays absent.
    """
    if source == "codex":
        if not payload or not payload.get("account_id"):
            return False
        return bool(
            is_hard_invalidated(payload)
            or (payload.get("status") == "ok" and quota_payload_has_complete_window(payload, "1week"))
            or (payload.get("status") == "ok" and bool(payload.get("exhausted_until")))
        )
    return quota_payload_should_report(payload)


def effective_usage_account_id(
    payload: dict | None,
    replacement: dict | None,
    *,
    require_resolved_identity_on_error: bool = False,
) -> str | None:
    """Return an account id that is safe to attach to newly collected usage.

    A failed probe may carry a diagnostic placeholder in ``account_id``. It is not an account
    identity and must not become a billing dimension. Codex retains its historical behavior of
    using the observed account through availability errors; Claude errors need an email-resolved
    identity, while successful probes keep the existing account-id contract.
    """
    if replacement and (replacement.get("replaced") or replacement.get("repair_installed")):
        return replacement.get("to_account_id") or None
    if not payload:
        return None
    if (
        require_resolved_identity_on_error
        and payload.get("status") != "ok"
        and not payload.get("email")
    ):
        return None
    return payload.get("account_id") or None


def scheduler_heartbeat_fault(warning: dict | None) -> dict | None:
    # The install command is the same on every machine and already shown in the local toast; what
    # the hub cannot get from anywhere else is the reason.
    if not warning:
        return None
    return {
        "scheduler": warning.get("scheduler"),
        "reason": warning.get("reason"),
        "error": warning.get("error"),
        "detail": warning.get("detail"),
        "launchd": warning.get("launchd"),
    }


def build_probe_heartbeat(source: str, payload: dict | None, scheduler_warning: dict | None = None) -> dict:
    """Liveness + probe outcome for this run, sent to the hub whether or not the quota is reportable.

    Without it a probe that fails every 15 minutes is invisible: the failing payload is never
    reported, so the hub sees the same silence it would see from a machine that is switched off.
    A probe that produced no usable quota counts as a failure here even when it did not raise --
    "codex rate limited but quota exhaustion was not confirmed" is exactly the state someone needs
    to be able to see.
    """
    probe_ok = bool(payload) and payload.get("status") == "ok"
    error = None
    if not probe_ok:
        error = (payload or {}).get("error") or "quota probe produced no usable payload"
    self_update_state = read_self_update_state()
    return {
        "reporter_name": (payload or {}).get("reporter_name") or reporter_name(),
        "hostname": (payload or {}).get("hostname") or socket.gethostname(),
        # What the hub files this machine under. The hostname above changes with the network.
        "reporter_id": reporter_installation_id(),
        "status": "ok" if probe_ok else "error",
        "error": error,
        "account_id": (payload or {}).get("account_id"),
        "client_version": CLIENT_VERSION,
        # The commit this guard actually runs. client_version is a string somebody has to remember to
        # bump; the self-updater's applied SHA is what is on disk.
        "client_sha": self_update_state.get("last_applied_sha"),
        # Whether the updater that is supposed to keep the two above current is working. Without
        # these a stale machine is indistinguishable from a current one that simply has not been
        # bumped, and the reason it is stuck stays on a laptop nobody is looking at.
        "self_update_ok": self_update_state.get("last_ok"),
        "self_update_checked_at": self_update_state.get("last_checked_at"),
        "self_update_error": self_update_state.get("last_error"),
        # Same as the quota report: the hub files this machine under the account its token belongs
        # to, not under the name its own identity record supplies.
        "access_token_fingerprint": (payload or {}).get("access_token_fingerprint"),
        # Which quota bucket this machine's codex actually read. A report about a bucket other than
        # the plan's carries no windows and so is refused by the ingest gate, which means the event
        # log never sees it -- the heartbeat is always kept, so this is where that observation
        # survives. It is the field that identified one machine reading GPT-5.3-Codex-Spark's bucket
        # for every account it touched, and it is how a new metered id would announce itself.
        "meter_limit_id": ((payload or {}).get("usage_summary") or {}).get("meter", {}).get("limit_id"),
        # Why the probe cannot name the account it runs, present only while it cannot. It rides the
        # heartbeat rather than the quota report because the facts that explain a missing identity
        # live on this machine and nowhere the hub can reach; the heartbeat is the one message sent
        # on every run whether or not the quota is reportable.
        "diagnostics": (payload or {}).get("diagnostics"),
        # Why this machine's 15-minute schedule is missing, present only while it is. A guard that is
        # not scheduled only runs when someone starts it by hand, so this is usually the one run in
        # weeks that can say so.
        "scheduler": scheduler_heartbeat_fault(scheduler_warning),
        "last_run_at": iso_now(),
    }


def load_account_policies(config: dict) -> tuple[frozenset, frozenset]:
    """Return the caller's upload exclusions and accounts reserved for them."""
    result = fetch_upload_exclusions(config["auth_pool_url"], config["auth_pool_user_token"])
    if result.get("ok") is not True:
        raise RuntimeError(f"upload exclusions unavailable: {result.get('error') or result.get('reason')}")
    exclusions = frozenset((item["source"], item["account_id"]) for item in result["exclusions"])
    owner_only = frozenset((item["source"], item["account_id"]) for item in result.get("owner_only_accounts", []))
    return exclusions, owner_only


def report_current_quota_to_auth_pool(
    config: dict,
    source: str,
    payload: dict | None,
    upload_exclusions: frozenset | None = frozenset(),
    scheduler_warning: dict | None = None,
) -> dict:
    if not config.get("auth_pool_url") or not config.get("auth_pool_user_token"):
        return {"ok": True, "reported": False, "reason": "missing_auth_pool_config"}
    heartbeat = build_probe_heartbeat(source, payload, scheduler_warning)
    excluded = account_upload_excluded(upload_exclusions, source, (payload or {}).get("account_id"))
    if excluded:
        # The heartbeat still goes: a machine that stopped being heard from would read as switched
        # off. It simply stops saying which account it was probing.
        heartbeat["account_id"] = None
        heartbeat["access_token_fingerprint"] = None
    reportable = not excluded and quota_payload_is_reportable(source, payload)
    quota_payload = without_sensitive_refresh_capture(payload) if reportable else None
    if quota_payload is not None:
        # Heartbeat-only: the quota report is stored verbatim as payload_json and is not the place for it.
        quota_payload.pop("diagnostics", None)
    result = post_auth_pool_quota(
        config["auth_pool_url"],
        config["auth_pool_user_token"],
        source=source,
        quota_payload=quota_payload,
        heartbeat=heartbeat,
    )
    notify_hub_notices(result)
    enforce_hub_upgrade_demand(result)
    if source == "claude":
        # The hub names the account behind the token this run measured through; writing it down is
        # how a machine that lost its token binding learns who it is again on the next probe.
        adopt_hub_token_identity(
            heartbeat.get("access_token_fingerprint"),
            (result.get("heartbeat") or {}).get("token_identity"),
        )
    if result.get("ok") is False:
        return {
            "ok": False,
            "reported": False,
            "reason": "post_auth_pool_quota_failed",
            "account_id": (quota_payload or {}).get("account_id"),
            "heartbeat": heartbeat,
            "result": result,
        }
    if not reportable:
        return {
            "ok": True,
            "reported": False,
            "reason": "quota_unavailable",
            "heartbeat": heartbeat,
            "result": result,
        }
    return {
        "ok": True,
        "reported": True,
        "account_id": quota_payload.get("account_id"),
        "heartbeat": heartbeat,
        "result": result,
    }


def guard_exception_result(reason: str, error: Exception) -> dict:
    return {
        "ok": False,
        "reason": reason,
        "error_type": type(error).__name__,
        "error": str(error),
    }


def source_probe_error_payload(source: str, error: Exception, auth_path: Path | None = None) -> dict:
    return {
        "source": source,
        "hostname": None,
        "reporter_name": None,
        "reported_at": None,
        "account_id": f"{source}-probe-failed",
        "email": None,
        "name": None,
        "plan_name": None,
        "auth_path": str(auth_path) if auth_path is not None else None,
        "auth_last_refresh": None,
        "windows": {"5h": None, "1week": None},
        "model_context_window": None,
        "status": "error",
        "error": f"{source} probe failed: {type(error).__name__}: {error}",
        "usage_summary": None,
    }


def run_guard_step(reason: str, callback) -> dict:
    try:
        return callback()
    except Exception as error:
        return guard_exception_result(reason, error)


def timed_guard_step(timings: dict, name: str, callback):
    started = time.perf_counter()
    try:
        return callback()
    finally:
        timings[name] = round(time.perf_counter() - started, 3)


def custom_provider_claude_payload(claude_home: Path, custom_provider: dict) -> dict:
    return {
        "source": "claude",
        "hostname": None,
        "reporter_name": None,
        "reported_at": None,
        "email": None,
        "name": None,
        "auth_path": str(claude_home),
        "auth_last_refresh": None,
        "windows": {"5h": None, "1week": None},
        "model_context_window": None,
        "account_id": "claude-custom-provider",
        "plan_name": None,
        "status": "error",
        "error": "claude active provider uses custom ANTHROPIC_* settings; cloud auth pool only supports direct Claude subscriptions",
        "usage_summary": {
            "custom_provider_env": {
                "settings_key": custom_provider["settings_key"],
                "keys": sorted(custom_provider["env"].keys()),
                "base_url": custom_provider["env"].get("ANTHROPIC_BASE_URL"),
            },
        },
    }


def replacement_toast_message(source: str, replacement: dict) -> str:
    display_name = replacement.get("to_email") or replacement.get("to_account_id") or "新账号"
    plan_name = replacement.get("to_plan_name")
    account_label = f"{display_name} ({plan_name})" if plan_name else str(display_name)
    app_name = "Codex" if source == "codex" else "Claude Code" if source == "claude" else source
    if source == "claude":
        return (
            f"Claude Code 已切换到 {account_label}，新建终端会话后生效。"
            "Claude App 的登录账号不会同步切换。"
        )
    return f"{app_name} 已切换到 {account_label}。请退出当前 {app_name} 会话并重新打开，新会话才会使用这个账号。"


def applescript_string(value: str) -> str:
    """Build an AppleScript string literal.

    osascript reads -e arguments as UTF-8, and AppleScript string literals accept
    literal non-ASCII characters but NOT JSON-style \\uXXXX escapes. Using json.dumps
    here silently produces invalid AppleScript for any non-ASCII text (e.g. Chinese),
    so the dialog/notification fails to parse and never appears.
    """
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" in text:
        return " & return & ".join('"' + part + '"' for part in text.split("\n"))
    return '"' + text + '"'


def show_desktop_notification(title: str, message: str) -> bool:
    system = platform.system().lower()
    try:
        if system == "darwin":
            subprocess.run(
                ["osascript", "-e", f'display notification {applescript_string(message)} with title {applescript_string(title)}'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return True
        if system == "linux" and shutil.which("notify-send"):
            subprocess.run(
                ["notify-send", title, message],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return True
        if system == "windows":
            powershell = shutil.which("powershell") or shutil.which("powershell.exe") or shutil.which("pwsh")
            if powershell:
                script = (
                    "$wshell = New-Object -ComObject WScript.Shell; "
                    f"$wshell.Popup({json.dumps(message)}, 8, {json.dumps(title)}, 64) | Out-Null"
                )
                subprocess.run(
                    [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                return True
    except Exception:
        return False
    return False


def read_hub_notice_state(state_path: Path = HUB_NOTICE_STATE_PATH) -> dict:
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def notify_hub_notices(
    result: dict,
    *,
    now: float | None = None,
    state_path: Path = HUB_NOTICE_STATE_PATH,
) -> dict:
    """Show hub-side notices as a desktop toast, at most once per code per repeat window.

    The guard runs every 15 minutes. A toast on every run would train people to dismiss it without
    reading, which is the opposite of what a warning is for -- so each distinct notice code is shown
    once per HUB_NOTICE_REPEAT_SECONDS. The hub decides what to say; the client only decides how
    often to say it.
    """
    notices = result.get("notices") if isinstance(result, dict) else None
    if not isinstance(notices, list) or not notices:
        return {"shown": [], "reason": "no_notices"}

    current = time.time() if now is None else now
    state = read_hub_notice_state(state_path)
    shown: list[str] = []
    for notice in notices:
        if not isinstance(notice, dict):
            continue
        code = str(notice.get("code") or "").strip()
        message = str(notice.get("message") or "").strip()
        if not code or not message:
            continue
        # The hub decides how often each notice repeats: urgency is a policy judgement, and a client
        # that picks its own cadence cannot be re-tuned without shipping a release.
        repeat_seconds = notice.get("repeat_seconds")
        if not isinstance(repeat_seconds, (int, float)) or repeat_seconds <= 0:
            repeat_seconds = HUB_NOTICE_REPEAT_SECONDS
        last_shown = state.get(code)
        if isinstance(last_shown, (int, float)) and current - last_shown < repeat_seconds:
            continue
        if show_desktop_notification(str(notice.get("title") or "额度守护"), message):
            shown.append(code)
        # Record the attempt either way: a platform without a working notifier must not retry
        # every 15 minutes forever.
        state[code] = current

    if shown or state:
        try:
            write_self_update_state(state, state_path)
        except Exception:
            pass
    return {"shown": shown}


# Every refusal the hub can raise against an out-of-date client. The hub sends the reason on the
# response it refused and the code on the notice that explains it; the client acts on either, so a
# refusal on a path that carries no notices still triggers the update.
HUB_UPGRADE_DEMAND = "reporter_upgrade_required"


def hub_demands_upgrade(result: object) -> bool:
    """Did this hub response refuse us for running an out-of-date client?"""
    if not isinstance(result, dict):
        return False
    if str(result.get("reason") or "") == HUB_UPGRADE_DEMAND:
        return True
    notices = result.get("notices")
    if isinstance(notices, list):
        if any(isinstance(item, dict) and str(item.get("code") or "") == HUB_UPGRADE_DEMAND for item in notices):
            return True
    # fetch-best and the quota endpoint both wrap the hub's answer one level down.
    return hub_demands_upgrade(result.get("result")) if "result" in result else False


def enforce_hub_upgrade_demand(
    result: object,
    *,
    updater: Callable[..., dict] = self_update_skill,
    state_path: Path = SELF_UPDATE_STATE_PATH,
    now: float | None = None,
) -> dict:
    """Take the update the hub just refused us over, and say so out loud if we cannot.

    A refusal the client only logs is a refusal nobody acts on: the machine keeps running the same
    stale code and keeps being refused every fifteen minutes. So the demand drives the updater
    directly, with force -- the recorded sha claimed we were current and the hub has just proved
    otherwise. If the update fails the machine cannot fix itself, and the only person who can is
    sitting in front of it, so that is where the message goes.

    A refused machine is refused on every path in the run, so the force is rate limited: a full
    tarball download per hub response, four times a run, every fifteen minutes, is how a fleet
    exhausts GitHub's unauthenticated rate limit -- which is one of the ways an updater comes to be
    failing in the first place. Outside the window the ordinary check still runs: it costs one API
    call when the tree is already current, and it is what applies an update the hub has not yet
    started refusing us over.
    """
    if not hub_demands_upgrade(result):
        return {"demanded": False}
    current = time.time() if now is None else now
    state = read_self_update_state(state_path)
    last_forced = state.get("last_forced_at")
    force = not (
        isinstance(last_forced, (int, float)) and current - last_forced < SELF_UPDATE_FORCE_INTERVAL_SECONDS
    )
    if force:
        try:
            write_self_update_state({**state, "last_forced_at": current}, state_path)
        except Exception:
            pass
    outcome = updater(force=force)
    if outcome.get("ok"):
        return {"demanded": True, "updated": bool(outcome.get("updated")), "self_update": outcome}
    show_desktop_notification(
        "额度守护需要升级",
        "Hub 已拒绝这台机器的上报和 auth 申请，因为它运行的版本过旧，而自动升级失败："
        f"{str(outcome.get('error') or 'unknown error')[:120]}。"
        "请手动重新执行一次安装脚本。",
    )
    return {"demanded": True, "updated": False, "self_update": outcome}


def maybe_start_usage_repair(state, *, now: float | None = None) -> dict:
    """Start the one-time history repair, once, in a process that outlives this run.

    Every machine that takes this version has months of usage on the hub that its old collector
    got wrong, and the raw logs it would need to correct them are sitting on its own disk. Nobody
    is going to run a script on every laptop in the company, so the client does it itself the first
    time it runs new enough code to be trusted with the answer.

    Detached rather than inline because re-reading several gigabytes takes minutes and the guard's
    entire cycle budget is ten seconds; blocking here would make every machine look hung, and
    skipping the collector to make room would lose live usage to fix old usage. The marker that
    says "done" is written by the child after the upload lands, so a machine that is closed
    mid-repair simply starts over -- the batch ids are deterministic, so the chunks that already
    landed are refused as duplicates rather than counted twice.
    """
    try:
        if token_usage_repair.repair_completed(state):
            return {"started": False, "reason": "already_repaired"}
        # One attempt per interval, not per run. A repair that keeps failing -- no network, a
        # half-migrated hub -- must not have a fresh multi-gigabyte parse launched at it every
        # fifteen minutes on somebody's laptop.
        current = time.time() if now is None else now
        last = state.meta(USAGE_REPAIR_ATTEMPT_KEY)
        if last is not None and current - float(last) < USAGE_REPAIR_RETRY_SECONDS:
            return {"started": False, "reason": "attempted_recently"}
        state.set_meta(USAGE_REPAIR_ATTEMPT_KEY, str(current))
    except Exception as error:
        return {"started": False, "reason": "state_unreadable", "error": str(error)[:200]}

    try:
        subprocess.Popen(
            [sys.executable, str(SKILL_ROOT / "scripts" / "token_usage_repair.py")],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(Path.home()),
        )
    except Exception as error:
        return {"started": False, "reason": "spawn_failed", "error": str(error)[:200]}
    return {"started": True}


def read_probe_failure_state(state_path: Path = PROBE_FAILURE_STATE_PATH) -> dict:
    if not state_path.exists():
        return {}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return state if isinstance(state, dict) else {}


def notify_probe_failures(
    quota_report_result: dict,
    *,
    now: float | None = None,
    state_path: Path = PROBE_FAILURE_STATE_PATH,
) -> dict:
    """Tell the machine's owner when its quota probe has been failing run after run.

    The hub-side heartbeat makes this visible to whoever watches the dashboard; this makes it
    visible to the one person who can actually fix it. Same anti-nag rule as the hub notices: once
    per repeat window, plus a single toast when it recovers so the warning is not left dangling.
    """
    current = time.time() if now is None else now
    state = read_probe_failure_state(state_path)
    shown: list[str] = []
    touched = False
    for source, result in sorted((quota_report_result or {}).items()):
        heartbeat = (result or {}).get("heartbeat")
        if not isinstance(heartbeat, dict):
            continue
        touched = True
        entry = state.get(source) if isinstance(state.get(source), dict) else {}
        if heartbeat.get("status") == "ok":
            if entry.get("notified_at"):
                if show_desktop_notification("额度守护", f"{source} 额度探测已恢复正常。"):
                    shown.append(f"{source}:recovered")
            state[source] = {"consecutive": 0}
            continue
        consecutive = int(entry.get("consecutive") or 0) + 1
        notified_at = entry.get("notified_at")
        should_notify = consecutive >= PROBE_FAILURE_NOTIFY_THRESHOLD and (
            not isinstance(notified_at, (int, float))
            or current - notified_at >= PROBE_FAILURE_REPEAT_SECONDS
        )
        if should_notify:
            message = (
                f"{source} 额度探测已连续 {consecutive} 次失败，额度守护无法判断额度、也不会自动换号。\n"
                f"原因：{heartbeat.get('error') or '未知错误'}"
            )
            show_desktop_notification("额度守护", message)
            shown.append(f"{source}:failing")
            notified_at = current
        state[source] = {"consecutive": consecutive, "notified_at": notified_at}
    # No heartbeats to judge (no auth-pool config, or the run never got that far) means there is
    # nothing to remember -- don't create or rewrite the state file just to store an empty object.
    if touched:
        try:
            write_self_update_state(state, state_path)
        except Exception:
            pass
    return {"shown": shown, "state": state}


def notify_replacement_success(source: str, replacement: dict) -> dict:
    if not replacement.get("replaced"):
        return {"shown": False, "reason": "not_replaced"}
    message = replacement_toast_message(source, replacement)
    shown = show_desktop_notification("额度守护", message)
    return {"shown": shown, "message": message}


def scheduler_install_command(config: dict | None = None) -> str:
    config = config or {}
    command = [sys.executable or "python3", str(Path(__file__).with_name("install_quota_guard.py"))]
    if config.get("auth_pool_url"):
        command.extend(["--auth-pool-url", str(config["auth_pool_url"])])
    email = str(config.get("auth_pool_user_email") or "").strip()
    if email and not email.startswith("your.name@"):
        command.extend(["--email", email])
    return shlex.join(command)


def check_scheduler_registration(config: dict | None = None) -> dict:
    system = platform.system()
    install_command = scheduler_install_command(config)
    if system == "Darwin":
        uid = str(os.getuid())
        service = f"gui/{uid}/{SCHEDULER_LABEL}"
        if not LAUNCH_AGENT_PLIST_PATH.exists():
            return {
                "ok": False,
                "scheduler": "launchd",
                "reason": "plist_missing",
                "label": SCHEDULER_LABEL,
                "plist_path": str(LAUNCH_AGENT_PLIST_PATH),
                "install_command": install_command,
            }
        result = subprocess.run(["launchctl", "print", service], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            return {
                "ok": False,
                "scheduler": "launchd",
                "reason": "not_registered",
                "label": SCHEDULER_LABEL,
                "service": service,
                "plist_path": str(LAUNCH_AGENT_PLIST_PATH),
                "detail": (result.stderr or result.stdout or "").strip()[-1000:],
                "install_command": install_command,
            }
        return {
            "ok": True,
            "scheduler": "launchd",
            "label": SCHEDULER_LABEL,
            "service": service,
            "plist_path": str(LAUNCH_AGENT_PLIST_PATH),
        }

    if system == "Linux":
        result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
        managed_lines = [line for line in result.stdout.splitlines() if CRON_MARKER in line] if result.returncode == 0 else []
        if len(managed_lines) < 2:
            return {
                "ok": False,
                "scheduler": "cron",
                "reason": "not_registered",
                "detail": (result.stderr or result.stdout or "").strip()[-1000:],
                "install_command": install_command,
            }
        return {"ok": True, "scheduler": "cron", "entries": managed_lines}

    if system == "Windows":
        powershell_path = shutil.which("powershell") or shutil.which("powershell.exe") or shutil.which("pwsh") or shutil.which("pwsh.exe")
        if powershell_path is None:
            return {
                "ok": False,
                "scheduler": "task_scheduler",
                "reason": "powershell_missing",
                "task_name": WINDOWS_TASK_NAME,
                "install_command": install_command,
            }
        result = subprocess.run(
            [
                powershell_path,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                f"Get-ScheduledTask -TaskName {json.dumps(WINDOWS_TASK_NAME)} | Select-Object -ExpandProperty TaskName",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or WINDOWS_TASK_NAME not in result.stdout:
            return {
                "ok": False,
                "scheduler": "task_scheduler",
                "reason": "not_registered",
                "task_name": WINDOWS_TASK_NAME,
                "detail": (result.stderr or result.stdout or "").strip()[-1000:],
                "install_command": install_command,
            }
        return {"ok": True, "scheduler": "task_scheduler", "task_name": WINDOWS_TASK_NAME}

    return {"ok": True, "scheduler": "unsupported", "reason": f"unsupported_platform:{system}"}


def install_scheduler_registration(config: dict | None = None) -> dict:
    system = platform.system()
    python_path = sys.executable or "python3"
    worker_script = Path(__file__).resolve()
    if system == "Darwin":
        write_plist(python_path, worker_script)
        load_launch_agent()
        return {
            "ok": True,
            "scheduler": "launchd",
            "label": SCHEDULER_LABEL,
            "plist_path": str(LAUNCH_AGENT_PLIST_PATH),
        }
    if system == "Linux":
        install_linux_crontab(python_path, worker_script)
        return {"ok": True, "scheduler": "cron"}
    if system == "Windows":
        result = install_windows_task_scheduler(python_path, worker_script)
        return {"ok": True, **result}
    return {"ok": True, "scheduler": "unsupported", "reason": f"unsupported_platform:{system}"}


def ensure_scheduler_registration(config: dict | None = None) -> dict:
    initial = check_scheduler_registration(config)
    if initial.get("ok") is not False:
        return initial

    try:
        install_result = install_scheduler_registration(config)
        verified = check_scheduler_registration(config)
        if verified.get("ok") is not False:
            return {
                **verified,
                "installed": True,
                "initial_check": initial,
                "install_result": install_result,
            }
        return {
            **verified,
            "ok": False,
            "reason": verified.get("reason") or "install_verification_failed",
            "initial_check": initial,
            "install_result": install_result,
            "install_command": verified.get("install_command") or initial.get("install_command") or scheduler_install_command(config),
        }
    except Exception as error:
        failure = {
            "ok": False,
            "scheduler": initial.get("scheduler"),
            "reason": "install_failed",
            "initial_check": initial,
            "error": str(error),
            "install_command": initial.get("install_command") or scheduler_install_command(config),
        }
        if platform.system() == "Darwin":
            failure["launchd"] = launchd_install_failure_facts()
        return failure


def launchd_install_failure_facts() -> dict:
    """What can be checked without root about why `launchctl bootstrap` refused the job.

    Its own answer is `5: Input/output error` for every cause, so these name the candidates instead:
    a label in the user domain's disabled list, or a plist launchd cannot parse. When both read clean
    the remaining known cause is the job's executable switched off under System Settings → Login
    Items → Allow in the Background, which no unprivileged command reports.
    """
    uid = str(os.getuid())
    disabled = subprocess.run(["launchctl", "print-disabled", f"gui/{uid}"], capture_output=True, text=True, check=False)
    service_disabled = None
    if disabled.returncode == 0:
        # Absent from the list means never disabled. Older macOS prints true/false for the state.
        service_disabled = False
        for line in disabled.stdout.splitlines():
            if f'"{SCHEDULER_LABEL}"' in line and "=>" in line:
                service_disabled = line.split("=>", 1)[1].strip() in {"disabled", "true"}
    lint = subprocess.run(["plutil", "-lint", str(LAUNCH_AGENT_PLIST_PATH)], capture_output=True, text=True, check=False)
    plist_valid = lint.returncode == 0
    return {
        "service_disabled": service_disabled,
        "plist_valid": plist_valid,
        "plist_lint": None if plist_valid else (lint.stdout or lint.stderr or "").strip()[-500:],
    }


def scheduler_warning_message(warning: dict) -> str:
    scheduler = warning.get("scheduler") or "scheduler"
    reason = warning.get("reason") or "not_registered"
    command = warning.get("install_command") or scheduler_install_command({})
    return (
        f"未检测到 quota_guard 的 15 分钟定时任务（{scheduler}: {reason}）。"
        f"请让 agent 运行安装命令修复：{command}"
    )


def _desktop_shortcut_path() -> Path | None:
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Desktop" / DESKTOP_SHORTCUT_NAME_DARWIN
    if system == "Windows":
        return Path.home() / "Desktop" / DESKTOP_SHORTCUT_NAME_WINDOWS
    return None


def _normalize_shortcut_contents(value: str) -> str:
    return (value or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def _desktop_shortcut_contents() -> str:
    script_path = Path(__file__).resolve()
    if platform.system() == "Darwin":
        return "\n".join(
            [
                "#!/bin/sh",
                f"exec {shlex.quote(sys.executable)} {shlex.quote(str(script_path))} --force \"$@\"",
                "",
            ]
        )
    return ""


def _desktop_shortcut_windows_launcher() -> str:
    return "\n".join(
        [
            "@echo off",
            f'"{sys.executable}" "{Path(__file__).resolve()}" --force',
            "",
        ]
    )


def _write_windows_shortcut(
    shortcut_path: Path,
    powershell_path: str,
    existed: bool,
) -> dict | None:
    runner_path = shortcut_path.with_suffix(".bat")
    runner_existed = runner_path.exists()
    try:
        runner_path.write_text(_normalize_shortcut_contents(_desktop_shortcut_windows_launcher()), encoding="utf-8")
    except Exception as error:
        return {
            "ok": False,
            "platform": platform.system(),
            "shortcut_name": shortcut_path.name,
            "shortcut_path": str(shortcut_path),
            "reason": "shortcut_runner_write_failed",
            "error": str(error)[:200],
        }

    ps_script = tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8")
    installer_path = Path(ps_script.name)
    installer_content = "\n".join(
        [
            "param(",
            "  [Parameter(Mandatory = $true)][string]$ShortcutPath,",
            "  [Parameter(Mandatory = $true)][string]$RunnerPath,",
            "  [Parameter(Mandatory = $true)][string]$IconPath",
            ")",
            "",
            "$ErrorActionPreference = 'Stop'",
            "$wsh = New-Object -ComObject WScript.Shell",
            "$shortcut = $wsh.CreateShortcut($ShortcutPath)",
            "$shortcut.TargetPath = $env:ComSpec",
            '$shortcut.Arguments = "/c `"{0}`"" -f $RunnerPath',
            "$shortcut.WorkingDirectory = [System.IO.Path]::GetDirectoryName($RunnerPath)",
            "$shortcut.WindowStyle = 1",
            '$shortcut.IconLocation = "$IconPath,0"',
            "$shortcut.Description = '刷新code账号: run quota_guard manually'",
            "$shortcut.Save()",
        ]
    )

    try:
        ps_script.write(installer_content)
        ps_script.flush()
    finally:
        ps_script.close()

    try:
        subprocess.run(
            [
                powershell_path,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(installer_path),
                "-ShortcutPath",
                str(shortcut_path),
                "-RunnerPath",
                str(runner_path),
                "-IconPath",
                str(sys.executable),
            ],
            check=True,
        )
    except Exception as error:
        return {
            "ok": False,
            "platform": platform.system(),
            "shortcut_name": shortcut_path.name,
            "shortcut_path": str(shortcut_path),
            "reason": "shortcut_link_failed",
            "error": str(error)[:200],
        }
    finally:
        try:
            installer_path.unlink(missing_ok=True)
        except Exception:
            pass

    return {
        "ok": True,
        "platform": platform.system(),
        "shortcut_name": shortcut_path.name,
        "shortcut_path": str(shortcut_path),
        "runner_path": str(runner_path),
        "updated": existed or runner_existed,
        "created": not existed,
    }


def ensure_desktop_shortcut() -> dict:
    shortcut_path = _desktop_shortcut_path()
    if shortcut_path is None:
        return {"ok": True, "reason": "unsupported_platform", "platform": platform.system()}

    existed = shortcut_path.exists()

    try:
        shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception as error:
        return {
            "ok": False,
            "platform": platform.system(),
            "shortcut_name": shortcut_path.name,
            "reason": "desktop_dir_create_failed",
            "error": str(error)[:200],
        }
    if not shortcut_path.parent.is_dir():
        return {
            "ok": False,
            "platform": platform.system(),
            "shortcut_name": shortcut_path.name,
            "reason": "desktop_not_directory",
            "path": str(shortcut_path.parent),
        }

    if platform.system() == "Darwin":
        desired = _normalize_shortcut_contents(_desktop_shortcut_contents())
        existing = _normalize_shortcut_contents(shortcut_path.read_text(encoding="utf-8")) if shortcut_path.exists() else None
        if existing != desired:
            try:
                shortcut_path.write_text(desired, encoding="utf-8")
            except Exception as error:
                return {
                    "ok": False,
                    "platform": platform.system(),
                    "shortcut_name": shortcut_path.name,
                    "shortcut_path": str(shortcut_path),
                    "reason": "shortcut_write_failed",
                    "error": str(error)[:200],
                }
            shortcut_path.chmod(0o755)
        return {
            "ok": True,
            "platform": platform.system(),
            "shortcut_name": shortcut_path.name,
            "shortcut_path": str(shortcut_path),
            "updated": existing is not None and existing != desired,
            "created": not existed,
        }

    if platform.system() == "Windows":
        powershell_path = (
            shutil.which("powershell")
            or shutil.which("powershell.exe")
            or shutil.which("pwsh")
            or shutil.which("pwsh.exe")
        )
        if powershell_path is None:
            return {
                "ok": False,
                "platform": platform.system(),
                "shortcut_name": shortcut_path.name,
                "shortcut_path": str(shortcut_path),
                "reason": "shortcut_no_powershell",
                "error": "PowerShell command not found",
            }
        shortcut_result = _write_windows_shortcut(
            shortcut_path=shortcut_path,
            powershell_path=powershell_path,
            existed=existed,
        )
        if shortcut_result is None or shortcut_result.get("ok") is False:
            return shortcut_result or {
                "ok": False,
                "platform": platform.system(),
                "shortcut_name": shortcut_path.name,
                "shortcut_path": str(shortcut_path),
                "reason": "shortcut_write_failed",
            }
        return shortcut_result

    return {
        "ok": False,
        "platform": platform.system(),
        "shortcut_name": shortcut_path.name,
        "reason": "unsupported_platform",
        "details": f"{platform.system()} desktop shortcut not implemented",
    }


def notify_scheduler_warning(warning: dict) -> dict:
    if not warning or warning.get("ok") is not False:
        return {"shown": False, "reason": "scheduler_ok"}
    message = scheduler_warning_message(warning)
    shown = show_desktop_notification("额度守护：定时任务未安装", message)
    return {"shown": shown, "message": message, "reason": "shown" if shown else "notify_failed"}


def codex_binary_for_app_server_restart() -> str | None:
    return discover_codex_executable()


def unmanaged_codex_app_server_pids() -> list[int]:
    processes = unmanaged_codex_app_server_processes()
    if processes:
        return [process["pid"] for process in processes]

    if platform.system().lower() == "windows":
        return []
    result = subprocess.run(
        ["ps", "-eo", "pid=,args="],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []

    current_pid = os.getpid()
    current_uid = current_process_uid()
    pids = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        fields = parse_codex_app_server_pid_row(stripped)
        if fields is None:
            continue
        pid_text, uid_text, args = fields
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid == current_pid:
            continue
        if uid_text is not None and uid_text != str(current_uid):
            continue
        if " be-child ssh " in args or "/bin/bash -c" in args or " grep " in f" {args} ":
            continue
        if not is_current_home_codex_app_server(args):
            continue
        pids.append(pid)
    return pids


def parse_codex_app_server_pid_row(stripped: str) -> tuple[str, str | None, str] | None:
    parts = stripped.split(None, 2)
    if len(parts) < 2:
        return None
    if len(parts) == 2:
        return parts[0], None, parts[1]
    pid_text, maybe_uid_text, rest = parts
    if maybe_uid_text.isdigit():
        return pid_text, maybe_uid_text, rest
    return pid_text, None, f"{maybe_uid_text} {rest}"


def parse_codex_app_server_process_row(stripped: str) -> tuple[str, str, str | None, str] | None:
    parts = stripped.split(None, 3)
    if len(parts) < 3:
        return None
    if len(parts) == 3:
        return parts[0], parts[1], None, parts[2]
    pid_text, etimes_text, maybe_uid_text, rest = parts
    if maybe_uid_text.isdigit():
        return pid_text, etimes_text, maybe_uid_text, rest
    return pid_text, etimes_text, None, f"{maybe_uid_text} {rest}"


def parse_ps_elapsed_seconds(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        pass

    day_count = 0
    time_value = value
    if "-" in value:
        day_text, time_value = value.split("-", 1)
        try:
            day_count = int(day_text)
        except ValueError:
            return None

    time_parts = time_value.split(":")
    try:
        numbers = [int(part) for part in time_parts]
    except ValueError:
        return None
    if len(numbers) == 2:
        hours = 0
        minutes, seconds = numbers
    elif len(numbers) == 3:
        hours, minutes, seconds = numbers
    else:
        return None
    return day_count * 86400 + hours * 3600 + minutes * 60 + seconds


def current_process_uid() -> int | None:
    getuid = getattr(os, "getuid", None)
    return getuid() if callable(getuid) else None


def is_codex_app_server_command(args: str) -> bool:
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    try:
        app_server_index = tokens.index("app-server")
    except ValueError:
        return False
    next_arg = tokens[app_server_index + 1] if app_server_index + 1 < len(tokens) else None
    return next_arg not in {"proxy", "daemon"}


def is_current_home_codex_app_server(args: str) -> bool:
    if not is_codex_app_server_command(args):
        return False
    try:
        current_home = str(Path.home())
    except Exception:
        return False
    current_home = current_home.rstrip(os.sep)
    if not current_home:
        return False
    return f"{current_home}{os.sep}" in args


def is_current_users_bundled_codex_app_server(args: str) -> bool:
    """Recognize an app-server launched by this user's ChatGPT/Codex app bundle."""
    if not is_codex_app_server_command(args):
        return False
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    try:
        app_server_index = tokens.index("app-server")
    except ValueError:
        return False
    # The app can be named ChatGPT.app or Codex.app across releases. Its stable identity is the
    # bundled `Contents/Resources/codex` executable, and the caller already filtered by uid.
    return any(token.endswith("/Contents/Resources/codex") for token in tokens[:app_server_index])


def is_current_home_codex_app_server_listener(args: str) -> bool:
    return is_current_home_codex_app_server(args)


def unmanaged_codex_app_server_processes() -> list[dict]:
    if platform.system().lower() == "windows":
        return []

    ps_command = ["ps", "-eo", "pid=,etime=,uid=,args="] if platform.system().lower() == "darwin" else ["ps", "-eo", "pid=,etimes=,uid=,args="]
    try:
        result = subprocess.run(
            ps_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []

    current_pid = os.getpid()
    current_uid = current_process_uid()
    now = time.time()
    processes = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        fields = parse_codex_app_server_process_row(stripped)
        if fields is None:
            continue
        pid_text, etimes_text, uid_text, args = fields
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        etimes = parse_ps_elapsed_seconds(etimes_text)
        if etimes is None:
            continue
        if pid == current_pid:
            continue
        if uid_text is not None and uid_text != str(current_uid):
            continue
        if " be-child ssh " in args or "/bin/bash -c" in args or " grep " in f" {args} ":
            continue
        if not (is_current_home_codex_app_server(args) or is_current_users_bundled_codex_app_server(args)):
            continue
        processes.append(
            {
                "pid": pid,
                "started_at_epoch": now - etimes,
                "etimes_seconds": etimes,
                "args": args,
            }
        )
    return processes


def local_codex_disk_refresh_token_state(codex_auth_path: Path) -> str:
    """Whether auth.json could hand a real refresh token to the next Codex that starts.

    "none" when it is absent or AT-only; "real" when it carries one; "unreadable" otherwise, which is
    never treated as "none".
    """
    if not codex_auth_path.exists():
        return "none"
    try:
        return "none" if auth_json_is_stripped("codex", codex_auth_path.read_text(encoding="utf-8")) else "real"
    except OSError:
        return "unreadable"


def local_codex_process_pids() -> list[int] | None:
    """This user's running Codex processes of any kind: Desktop app-server, TUI, `codex exec`.

    Any of them may hold the refresh token it read before the guard stripped auth.json, and rotate it
    on its own schedule. None means the inventory could not be read, which is never evidence that
    nothing is running.
    """
    if platform.system().lower() == "windows":
        return None
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,uid=,comm="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    current_uid = str(current_process_uid())
    pids = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3 or parts[1] != current_uid:
            continue
        if Path(parts[2]).name != "codex":
            continue
        try:
            pids.append(int(parts[0]))
        except ValueError:
            continue
    return pids


def stale_codex_app_server_for_auth(codex_auth_path: Path, processes: list[dict] | None = None) -> dict:
    if not codex_auth_path.exists():
        if processes is None:
            processes = unmanaged_codex_app_server_processes()
        if processes:
            return {
                "stale": True,
                "reason": "auth_missing_app_server_running",
                "processes": processes,
            }
        return {"stale": False, "reason": "auth_missing"}

    try:
        auth_mtime = codex_auth_path.stat().st_mtime
    except OSError as error:
        return {"stale": False, "reason": "auth_stat_failed", "error": str(error)}

    stale_processes = []
    if processes is None:
        processes = unmanaged_codex_app_server_processes()
    for process in processes:
        started_at = process.get("started_at_epoch")
        if started_at is None:
            continue
        if float(started_at) + 1.0 < auth_mtime:
            stale_processes.append(process)

    if not stale_processes:
        return {"stale": False, "reason": "no_stale_app_server", "auth_mtime_epoch": auth_mtime}

    return {
        "stale": True,
        "reason": "app_server_started_before_auth",
        "auth_mtime_epoch": auth_mtime,
        "processes": stale_processes,
    }


def codex_app_server_activity(
    snapshot_path: Path = CODEX_ACTIVITY_SNAPSHOT_PATH,
    *,
    now_epoch: float | None = None,
) -> dict:
    """Read the redacted Desktop exporter snapshot; unknown always blocks maintenance."""
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {"status": "unknown", "reason": "snapshot_unavailable"}
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != 1:
        return {"status": "unknown", "reason": "snapshot_schema_invalid"}
    if snapshot.get("source") != "codex_desktop_app_tools":
        return {"status": "unknown", "reason": "snapshot_source_invalid"}
    observed_ms = snapshot.get("observed_at_ms")
    if not isinstance(observed_ms, (int, float)):
        return {"status": "unknown", "reason": "snapshot_time_invalid"}
    now = time.time() if now_epoch is None else now_epoch
    age_seconds = now - (float(observed_ms) / 1000.0)
    if age_seconds < 0 or age_seconds > CODEX_ACTIVITY_MAX_AGE_SECONDS:
        return {"status": "unknown", "reason": "snapshot_stale"}
    status = snapshot.get("status")
    active_count = snapshot.get("active_thread_count")
    app_server_pid = snapshot.get("app_server_pid")
    if app_server_pid is not None and (
        isinstance(app_server_pid, bool) or not isinstance(app_server_pid, int) or app_server_pid <= 0
    ):
        return {"status": "unknown", "reason": "snapshot_app_server_pid_invalid"}
    if status == "active" and isinstance(active_count, int) and active_count > 0:
        result = {"status": "active", "reason": "active_threads", "active_thread_count": active_count}
        if app_server_pid is not None:
            result["app_server_pid"] = app_server_pid
        return result
    if status == "idle" and active_count == 0:
        result = {"status": "idle", "reason": "fresh_snapshot"}
        if app_server_pid is not None:
            result["app_server_pid"] = app_server_pid
        return result
    return {"status": "unknown", "reason": "snapshot_state_invalid"}


def current_codex_app_server(activity: dict, processes: list[dict]) -> dict:
    """Resolve the one app-server represented by the activity exporter.

    A process listing proves only that app-servers exist; it cannot identify which one owns the
    Desktop session whose activity snapshot we are reading. The exporter therefore has to bind its
    snapshot to a PID. Missing or stale identity is deliberately unknown, even when only one
    process happens to be visible, so maintenance never targets a guessed server.
    """
    if activity.get("status") not in {"idle", "active"}:
        return {"status": "unknown", "reason": "activity_not_usable"}
    pid = activity.get("app_server_pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return {"status": "unknown", "reason": "app_server_identity_missing"}
    matches = [process for process in processes if process.get("pid") == pid]
    if not matches:
        return {"status": "unknown", "reason": "app_server_pid_not_running", "pid": pid}
    if len(matches) != 1:
        return {"status": "unknown", "reason": "app_server_identity_ambiguous", "pid": pid}
    return {
        "status": "known",
        "reason": "activity_pid_match",
        "pid": pid,
        "process": matches[0],
        "activity": activity,
    }


def guard_codex_app_server_processes() -> list[dict]:
    """Read the process inventory once for a guard cycle."""
    return unmanaged_codex_app_server_processes()


def codex_rotating_upload_preflight(codex_auth_path: Path, restart_enabled: bool = True) -> dict:
    """Allow custody upload without authorizing a Hub-side RT rotation.

    `sync_current_codex_auth_pool` now asks the Hub for a pending handoff, so a live app-server
    is a reason to block *refresh*, never a reason to discard a newly minted RT that the Hub needs
    to hold. The later activity gate controls the restart and handoff completion.
    """
    if not codex_auth_path.exists():
        return {"allowed": True, "reason": "missing_auth"}
    try:
        auth_json_text = codex_auth_path.read_text(encoding="utf-8")
    except OSError as error:
        return {"allowed": False, "reason": "auth_read_failed", "error": str(error)}
    if auth_json_is_stripped("codex", auth_json_text):
        return {"allowed": True, "reason": "local_auth_is_at_only"}
    processes = unmanaged_codex_app_server_processes()
    return {
        "allowed": True,
        "reason": "deferred_refresh_handoff",
        "processes": processes,
        "restart_enabled": restart_enabled,
    }


def restart_codex_app_server() -> dict:
    codex_bin = codex_binary_for_app_server_restart()
    if not codex_bin:
        return {"ok": False, "restarted": False, "reason": "codex_binary_not_found"}

    command = [codex_bin, "app-server", "daemon", "restart"]
    env = dict(os.environ)
    env["PATH"] = runtime_cli_path(env.get("PATH"))
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "restarted": False,
            "reason": "restart_timeout",
            "command": command,
        }
    except Exception as error:
        return {
            "ok": False,
            "restarted": False,
            "reason": "restart_failed",
            "error": str(error),
            "command": command,
        }

    if result.returncode != 0:
        combined_output = f"{result.stdout}\n{result.stderr}"
        if (
            "not managed by codex app-server daemon" in combined_output
            or "managed standalone Codex install not found" in combined_output
        ):
            return {
                "ok": False,
                "restarted": False,
                "reason": "unmanaged_app_server_not_restarted",
                "daemon_restart": {
                    "returncode": result.returncode,
                    "stdout": result.stdout.strip()[-1000:],
                    "stderr": result.stderr.strip()[-1000:],
                },
                "command": command,
            }
        return {
            "ok": False,
            "restarted": False,
            "reason": "restart_command_failed",
            "returncode": result.returncode,
            "stdout": result.stdout.strip()[-1000:],
            "stderr": result.stderr.strip()[-1000:],
            "command": command,
        }
    return {
        "ok": True,
        "restarted": True,
        "command": command,
        "stdout": result.stdout.strip()[-1000:],
        "stderr": result.stderr.strip()[-1000:],
    }


def retire_idle_unmanaged_codex_app_servers(processes: list[dict] | None = None) -> dict:
    """Stop only the exact local app-server processes after the activity gate proved them idle.

    Desktop-owned app-servers are intentionally not registered with the standalone daemon, so its
    restart command cannot clear their in-memory RT. This function is never a liveness heuristic:
    the caller has already required a fresh explicit `idle` snapshot. SIGTERM gives an idle server
    its normal shutdown path, and the original PIDs must be gone before a pending Hub handoff can
    be completed.
    """
    if processes is None:
        processes = unmanaged_codex_app_server_processes()
    pids = [process["pid"] for process in processes]
    if not pids:
        return {"ok": True, "retired": True, "reason": "no_unmanaged_app_server"}

    failed = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as error:
            failed.append({"pid": pid, "error": str(error)})
    if failed:
        return {
            "ok": False,
            "retired": False,
            "reason": "unmanaged_app_server_termination_failed",
            "failed": failed,
        }

    # A successful signal delivery is not proof that the process no longer owns the old RT. Keep
    # this short: it is a maintenance tail only after confirmed idleness, and the next guard cycle
    # remains fail-closed if a graceful shutdown takes longer.
    deadline = time.monotonic() + 2.0
    remaining = list(pids)
    while remaining and time.monotonic() < deadline:
        next_remaining = []
        for pid in remaining:
            try:
                os.kill(pid, 0)
                next_remaining.append(pid)
            except ProcessLookupError:
                pass
            except OSError:
                # Permission and unexpected OS errors do not establish a safe handoff.
                next_remaining.append(pid)
        remaining = next_remaining
        if remaining:
            time.sleep(0.05)

    if remaining:
        return {
            "ok": False,
            "retired": False,
            "reason": "unmanaged_app_server_still_running",
            "remaining_pids": remaining,
        }
    return {"ok": True, "retired": True, "reason": "idle_unmanaged_app_server_terminated"}


def restart_or_retire_idle_codex_app_server(processes: list[dict] | None = None) -> dict:
    """Prefer the supported daemon restart; retire a Desktop-owned server only after idle proof."""
    restarted = restart_codex_app_server()
    if restarted.get("reason") != "unmanaged_app_server_not_restarted":
        return restarted
    retired = retire_idle_unmanaged_codex_app_servers(processes)
    retired["daemon_restart"] = restarted
    return retired


def uploaded_invalidated_auths(status_payload: dict) -> list[dict]:
    viewer_email = status_payload.get("viewer_email")
    if not viewer_email:
        return []

    rows = list(status_payload.get("items") or []) + list(status_payload.get("archived_invalidated_items") or [])
    selected = []
    seen = set()
    for row in rows:
        if row.get("uploader_email") != viewer_email:
            continue
        if not refresh_token_rejected(row):
            continue
        key = (row.get("source"), row.get("account_id"))
        if key in seen:
            continue
        seen.add(key)
        selected.append(row)
    return selected


def invalidated_auths_message(rows: list[dict]) -> str:
    labels = []
    for row in rows[:5]:
        account = row.get("email") or row.get("account_id") or "未知账号"
        plan = row.get("plan_name")
        source = str(row.get("source") or "auth").upper()
        label = f"{source} {account}"
        if plan:
            label = f"{label} ({plan})"
        labels.append(label)
    extra = len(rows) - len(labels)
    suffix = f"，另有 {extra} 个账号" if extra > 0 else ""
    return "你上传的 auth 已失效：" + "；".join(labels) + suffix + "。请重新登录这些账号，然后再运行一次 quota_guard.py。"


INVALIDATED_NOTIFY_STATE_PATH = Path.home() / ".agents" / "auth" / "invalidated-notify-state.json"
INVALIDATED_NOTIFY_REPEAT_SECONDS = 24 * 60 * 60
RELOGIN_COMMANDS = {"claude": "claude auth login", "codex": "codex login"}
RELOGIN_REPEAT_SECONDS = 24 * 60 * 60


def read_invalidated_notify_state(path: Path = INVALIDATED_NOTIFY_STATE_PATH) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_invalidated_notify_state(state: dict, path: Path = INVALIDATED_NOTIFY_STATE_PATH) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def gui_session_active() -> bool:
    if platform.system().lower() != "darwin":
        return False
    try:
        owner = subprocess.run(["stat", "-f", "%Su", "/dev/console"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return False
    return bool(owner) and owner not in ("root", "_windowserver", "loginwindow")


def launch_owner_relogin(source: str) -> dict:
    command = RELOGIN_COMMANDS.get(source)
    if not command:
        return {"launched": False, "reason": "unknown_source"}
    if platform.system().lower() != "darwin":
        return {"launched": False, "reason": "unsupported_platform"}
    safe = command.replace("\\", "\\\\").replace('"', '\\"')
    script = f'tell application "Terminal"\ndo script "{safe}"\nactivate\nend tell'
    try:
        result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15, check=False)
    except Exception as error:
        return {"launched": False, "reason": "launch_failed", "error": str(error)}
    if result.returncode != 0:
        return {"launched": False, "reason": "osascript_failed", "error": (result.stderr or "").strip()[:200]}
    return {"launched": True, "command": command}


def maybe_auto_relogin_owner_auths(
    config: dict,
    accounts: list[dict],
    now_ts: float,
    state_path: Path = INVALIDATED_NOTIFY_STATE_PATH,
) -> dict:
    if not config.get("auto_relogin_owner_auth"):
        return {"enabled": False}
    sources = sorted({
        a.get("source")
        for a in accounts
        if a.get("source") in RELOGIN_COMMANDS and a.get("source") != "codex"
    })
    if not sources:
        return {"enabled": True, "reason": "no_relogin_sources"}
    if not gui_session_active():
        return {"enabled": True, "reason": "no_gui_session", "sources": sources}
    state = read_invalidated_notify_state(state_path)
    relogin_at = dict(state.get("relogin_at") or {})
    results = {}
    changed = False
    for source in sources:
        if (now_ts - float(relogin_at.get(source) or 0)) < RELOGIN_REPEAT_SECONDS:
            results[source] = {"launched": False, "reason": "recently_relaunched"}
            continue
        res = launch_owner_relogin(source)
        results[source] = res
        if res.get("launched"):
            relogin_at[source] = now_ts
            changed = True
    if changed:
        state = read_invalidated_notify_state(state_path)
        state["relogin_at"] = relogin_at
        write_invalidated_notify_state(state, state_path)
    return {"enabled": True, "results": results}


def notify_uploaded_invalidated_auths(
    config: dict,
    now: float | None = None,
    state_path: Path = INVALIDATED_NOTIFY_STATE_PATH,
) -> dict:
    if not config.get("auth_pool_url") or not config.get("auth_pool_user_token"):
        return {"shown": False, "reason": "missing_auth_pool_config"}
    try:
        status_payload = fetch_auth_pool_status(config["auth_pool_url"], config["auth_pool_user_token"])
    except Exception as error:
        return {"shown": False, "reason": "status_fetch_failed", "error": str(error)}

    rows = [
        row
        for row in uploaded_invalidated_auths(status_payload)
        if str(row.get("source") or "") != "codex"
    ]
    if not rows:
        return {"shown": False, "reason": "no_uploaded_invalidated_auths", "count": 0}

    accounts = [
        {
            "source": row.get("source"),
            "account_id": row.get("account_id"),
            "email": row.get("email"),
            "plan_name": row.get("plan_name"),
            "error": row.get("error"),
        }
        for row in rows
    ]
    message = invalidated_auths_message(rows)
    now_ts = time.time() if now is None else now
    relogin = maybe_auto_relogin_owner_auths(config, accounts, now_ts, state_path)

    # Non-intrusive system notification (not a modal dialog), at most once per 24h
    # REGARDLESS of which auths are invalidated. The cloud-side invalidated set can
    # flap between probes, so keying the cooldown on the set (not just time) would
    # post a banner far more than once a day. Pure time window = one reminder/day.
    state = read_invalidated_notify_state(state_path)
    if (now_ts - float(state.get("notified_at") or 0)) < INVALIDATED_NOTIFY_REPEAT_SECONDS:
        return {
            "shown": False,
            "reason": "recently_notified",
            "count": len(rows),
            "accounts": accounts,
            "message": message,
            "relogin": relogin,
        }

    shown = show_desktop_notification("额度守护：需要重新登录", message)
    if shown:
        state["notified_at"] = now_ts  # preserve relogin_at the helper may have just written
        write_invalidated_notify_state(state, state_path)
    return {
        "shown": shown,
        "reason": "shown" if shown else "notify_failed",
        "count": len(rows),
        "accounts": accounts,
        "message": message,
        "relogin": relogin,
    }


def maybe_replace_codex_auth(
    config: dict,
    current_codex_payload: dict | None,
    codex_auth_path: Path,
    known_auth_path: Path,
    threshold_percent: float,
    weekly_threshold_percent: float,
    usage_state: TokenUsageState | None = None,
    force_switch: bool = False,
    force_fetch: bool = False,
    current_account_synced: bool = False,
    upload_exclusions: frozenset | None = frozenset(),
    owner_only_accounts: frozenset = frozenset(),
) -> dict:
    current_account_id = current_codex_payload.get("account_id") if current_codex_payload else None
    current_quota = {
        "five_h_remaining_percent": remaining_percent(current_codex_payload or {}, "5h"),
        "one_week_remaining_percent": remaining_percent(current_codex_payload or {}, "1week"),
    }
    owner_repair = None if force_switch else pending_codex_owner_repair(codex_auth_path, known_auth_path)
    if owner_repair is not None:
        return {
            "ok": True,
            "replaced": False,
            "repair_required": True,
            "repair_pending": True,
            "reason": "owner_relogin_required",
            "triggered_by": ["codex"],
            "account_id": current_account_id,
            "repair_account_id": owner_repair.get("account_id"),
            "repair_email": owner_repair.get("email"),
            "repair_plan_name": owner_repair.get("plan_name"),
        }
    auth_missing = current_codex_payload is None and not codex_auth_path.exists()
    refresh_current = False
    if force_switch:
        # A manual switch only makes sense against an account the hub can already recognize as
        # the caller's own -- otherwise there is nothing to exclude and nothing to prove the
        # fetched replacement is actually a different account.
        if current_account_id is None or not current_account_synced:
            return {"ok": True, "replaced": False, "reason": "current_account_not_on_hub", "triggered_by": []}
        needs_replacement = True
        exclude_account_ids: list[str] = [current_account_id]
    else:
        # Quota-low (or invalidated) triggers a normal replacement; a healthy-but-near-expiry
        # fetched AT-only auth instead asks the hub to refresh the SAME account's access token.
        needs_replacement = auth_missing or source_needs_replacement(
            current_codex_payload, threshold_percent, weekly_threshold_percent,
        )
        exclude_account_ids = []

    fetch_options = dict(
        source="codex",
        # An excluded account is not named to the hub, not even to ask for a replacement: the
        # quota numbers are all it needs to pick a better account.
        current_account_id=None if account_upload_excluded(upload_exclusions, "codex", current_account_id) else current_account_id,
        current_quota=current_quota,
        exclude_account_ids=exclude_account_ids,
        requester_id=current_codex_payload.get("reporter_name") if current_codex_payload else None,
    )
    result = None
    if not force_switch and ("codex", current_account_id) not in owner_only_accounts and any(
        source == "codex" for source, _ in owner_only_accounts
    ):
        known = known_auth_state_for_source(read_known_auth_state(known_auth_path), "codex")
        using_pool = known.get("state_source") == "fetched_from_auth_pool" and known.get("account_id") == current_account_id
        if auth_missing or using_pool:
            recovery = fetch_best_auth(
                config["auth_pool_url"], config["auth_pool_user_token"], owner_only=True, **fetch_options,
            )
            # An older hub may ignore the request flag during a rollback. Only the advertised
            # private accounts can replace a healthy shared account on this path.
            candidate = (recovery.get("replacement") or {}).get("account_id")
            if ("codex", candidate) in owner_only_accounts and candidate != current_account_id:
                result = recovery

    if result is None:
        if not needs_replacement:
            refresh_current = fetched_auth_near_expiry("codex", known_auth_path, codex_auth_path=codex_auth_path)
            if not refresh_current:
                return {"ok": True, "replaced": False, "reason": "healthy", "triggered_by": []}
        result = fetch_best_auth(
            config["auth_pool_url"], config["auth_pool_user_token"],
            force=force_fetch, refresh_current=refresh_current, **fetch_options,
        )
    notify_hub_notices(result)
    enforce_hub_upgrade_demand(result)
    replacement = result.get("replacement")
    repair_auth = result.get("repair_auth")
    if replacement is None and repair_auth is not None:
        # The hub authenticates this request and only hands back an invalidated auth whose original
        # uploader is that same user. Install it once so the owner lands on the account they must
        # repair, then pin the exact digest in known-auth state. Later guard cycles keep it selected
        # despite the expected 401; an explicit login changes the digest and releases the pin.
        fetched_account_id = repair_auth.get("account_id")
        repair_installed = fetched_account_id != current_account_id
        if repair_installed:
            def write_repair_auth():
                codex_auth_path.parent.mkdir(parents=True, exist_ok=True)
                codex_auth_path.write_text(repair_auth["auth_json"], encoding="utf-8")
                codex_auth_path.chmod(0o600)

            install_auth_with_usage_boundary(
                provider="codex",
                from_account_id=current_account_id,
                to_account_id=fetched_account_id,
                usage_state=usage_state,
                write_auth=write_repair_auth,
                read_installed_account=lambda: fetched_account_id
                if codex_auth_path.read_text(encoding="utf-8") == repair_auth["auth_json"]
                else auth_metadata(codex_auth_path).get("account_id"),
            )

        metadata = auth_metadata(codex_auth_path)
        known_auth = write_known_auth_state(
            source="codex",
            metadata=metadata,
            known_auth_path=known_auth_path,
            last_uploaded_digest=metadata["digest"],
            last_uploaded_account_id=metadata["account_id"],
            last_uploaded_auth_last_refresh=metadata["auth_last_refresh"],
            state_source="repair_auth_from_auth_pool",
        )
        return {
            "ok": True,
            "replaced": False,
            "repair": True,
            "repair_required": True,
            "repair_installed": repair_installed,
            "repair_pending": True,
            "reason": "owner_relogin_required",
            "triggered_by": ["codex"],
            "account_id": metadata.get("account_id"),
            "repair_account_id": fetched_account_id,
            "repair_email": repair_auth.get("email"),
            "repair_plan_name": repair_auth.get("plan_name"),
            "from_account_id": current_account_id,
            "to_account_id": metadata.get("account_id"),
            "latest_report": repair_auth.get("latest_report"),
            "known_auth": known_auth,
        }
    if replacement is None:
        return {
            "ok": True,
            "replaced": False,
            "reason": result.get("reason") or "no_better_auth_available",
            "triggered_by": ["codex"],
        }

    # refresh_current means this account is healthy and only needs a fresh access token for the
    # SAME account. If the hub fell through to a DIFFERENT account, do not swap a healthy owned
    # account onto a borrowed one — keep current and retry next cycle. Quota-low/invalid accounts
    # take the source_needs_replacement path (refresh_current=False) and are still replaced.
    if refresh_current and replacement.get("account_id") != current_account_id:
        return {
            "ok": True,
            "replaced": False,
            "reason": "kept_current_refresh_deferred",
            "triggered_by": ["codex"],
            "account_id": current_account_id,
        }

    fetched_account_id = replacement.get("account_id")
    current_digest = None
    if codex_auth_path.exists():
        try:
            current_digest = auth_metadata(codex_auth_path).get("digest")
        except Exception:
            current_digest = None

    replacement_digest = fetched_auth_digest(replacement)
    if fetched_account_id == current_account_id and replacement_digest == current_digest:
        return {
            "ok": True,
            "replaced": False,
            "auth_fetched": True,
            "reason": "best_auth_already_installed",
            "triggered_by": ["codex"],
            "account_id": fetched_account_id,
        }

    def write_replacement_auth():
        codex_auth_path.parent.mkdir(parents=True, exist_ok=True)
        codex_auth_path.write_text(replacement["auth_json"], encoding="utf-8")
        codex_auth_path.chmod(0o600)

    install_auth_with_usage_boundary(
        provider="codex",
        from_account_id=current_account_id,
        to_account_id=fetched_account_id,
        usage_state=usage_state,
        write_auth=write_replacement_auth,
        read_installed_account=lambda: fetched_account_id
        if codex_auth_path.read_text(encoding="utf-8") == replacement["auth_json"]
        else auth_metadata(codex_auth_path).get("account_id"),
    )
    metadata = auth_metadata(codex_auth_path)
    known_auth = write_known_auth_state(
        source="codex",
        metadata=metadata,
        known_auth_path=known_auth_path,
        last_uploaded_digest=metadata["digest"],
        last_uploaded_account_id=metadata["account_id"],
        last_uploaded_auth_last_refresh=metadata["auth_last_refresh"],
        state_source="fetched_from_auth_pool",
    )
    if fetched_account_id == current_account_id:
        return {
            "ok": True,
            "replaced": False,
            "auth_refreshed": True,
            "reason": "same_account_auth_refreshed",
            "triggered_by": ["codex"],
            "account_id": fetched_account_id,
            "known_auth": known_auth,
        }

    return {
        "ok": True,
        "replaced": True,
        "triggered_by": ["codex"],
        "from_account_id": current_account_id,
        "to_account_id": fetched_account_id,
        "to_email": replacement.get("email"),
        "to_plan_name": replacement.get("plan_name"),
        "latest_report": replacement.get("latest_report"),
        "known_auth": known_auth,
    }


def maybe_replace_claude_auth(
    config: dict,
    current_claude_payload: dict | None,
    claude_home: Path,
    known_auth_path: Path,
    threshold_percent: float,
    weekly_threshold_percent: float,
    usage_state: TokenUsageState | None = None,
    force_switch: bool = False,
    current_account_synced: bool = False,
    upload_exclusions: frozenset | None = frozenset(),
) -> dict:
    custom_provider = detect_claude_custom_provider_env(claude_home)
    if custom_provider is not None:
        return {
            "ok": True,
            "replaced": False,
            "reason": "unsupported_custom_provider",
            "triggered_by": [],
        }
    # No health gate here, deliberately -- the Codex path has none either, and a failed probe is
    # exactly when a fetch matters most. A hub-fetched Claude credential is AT-only
    # (SYSTEM_DESIGN.md 9), so once its access token dies this machine cannot refresh its own way
    # out; gating the only call to /api/auth/fetch-best on a healthy probe made every
    # hard-invalidated Claude state unrecoverable and made the Claude strings in
    # is_hard_invalidated dead code -- the machine stayed blind for as long as it took a human to
    # re-login. source_needs_replacement is the rotation rule for both sources; let it decide.
    payload = current_claude_payload or {}
    # Only an email-derived id names a real pool account. The probe's failure placeholders
    # ("claude-auth-unavailable" and friends) name none, and claiming to hold one would have the hub
    # reason about -- and hand back a repair_auth for -- an account that does not exist.
    current_account_id = payload.get("account_id") if payload.get("email") else None
    current_quota = {
        "five_h_remaining_percent": remaining_percent(payload, "5h"),
        "one_week_remaining_percent": remaining_percent(payload, "1week"),
    }
    if force_switch:
        # Same precondition as Codex: only exclude and switch away from an account the hub already
        # recognizes as the caller's own.
        if current_account_id is None or not current_account_synced:
            return {"ok": True, "replaced": False, "reason": "current_account_not_on_hub", "triggered_by": []}
        refresh_current = False
        exclude_account_ids: list[str] = [current_account_id]
    else:
        # Quota-low (or invalidated) triggers a normal replacement; a healthy-but-near-expiry
        # fetched AT-only auth instead asks the hub to refresh the SAME account's access token.
        refresh_current = False
        # A rejected or lapsed AT-only token wants the same treatment as a near-expiry one: a fresh AT
        # for THIS account, not somebody else's credential. refresh_current also engages the
        # different-account guard below, so a hub that cannot refresh in place is declined rather
        # than swapping a healthy owned account onto a borrowed one. A lapsed one shows up as a
        # logged-out CLI, which source_needs_replacement would otherwise read as a dead credential.
        at_only_token_lapsed = needs_fresh_access_token(payload) or claude_logged_out_after_pool_fetch(
            payload, known_auth_path
        )
        if at_only_token_lapsed or not source_needs_replacement(payload, threshold_percent, weekly_threshold_percent):
            if at_only_token_lapsed or fetched_auth_near_expiry("claude", known_auth_path, claude_home=claude_home):
                refresh_current = True
            else:
                # A probe that failed for a reason other than a dead credential (no binary, a timeout)
                # is no evidence the account is unhealthy, and borrowing someone else's on it would be
                # wrong -- but it is not "healthy" either, and the run log has to say which it was.
                return {
                    "ok": True,
                    "replaced": False,
                    "reason": "healthy" if payload.get("status") == "ok" else "probe_unavailable",
                    "triggered_by": [],
                }
        exclude_account_ids = []

    result = fetch_best_auth(
        config["auth_pool_url"],
        config["auth_pool_user_token"],
        source="claude",
        current_account_id=None if account_upload_excluded(upload_exclusions, "claude", current_account_id) else current_account_id,
        current_quota=current_quota,
        exclude_account_ids=exclude_account_ids,
        requester_id=payload.get("reporter_name"),
        refresh_current=refresh_current,
    )
    notify_hub_notices(result)
    enforce_hub_upgrade_demand(result)
    replacement = result.get("replacement")
    repair_auth = result.get("repair_auth")
    if replacement is None and repair_auth is not None:
        # The hub handed back this user's own invalidated Claude auth — install it so the
        # owner lands on their own dead account and re-logs in, instead of borrowing.
        try:
            repair_blob = json.loads(repair_auth["auth_json"])
        except Exception:
            return {"ok": True, "replaced": False, "reason": "repair_auth_unparseable", "triggered_by": ["claude"]}
        repair_credentials = repair_blob.get("credentials")
        # Write EVERY store, cache included. read_claude_oauth_credentials prefers the encrypted
        # token cache on darwin, so a keychain-or-file-only install is shadowed by whatever the
        # cache still holds: the write succeeds, nothing changes, and the guard reinstalls the same
        # credential every cycle. (The guard wrote the token cache nowhere before this.)
        def write_repair_credentials():
            installed = install_claude_credentials(repair_credentials, claude_home)
            if not installed.get("installed"):
                raise RuntimeError(f"Claude Code credential installation failed: {installed.get('reason')}")

        repair_account_id = repair_auth.get("account_id")
        install_auth_with_usage_boundary(
            provider="claude",
            from_account_id=current_account_id,
            to_account_id=repair_account_id,
            usage_state=usage_state,
            write_auth=write_repair_credentials,
            read_installed_account=lambda: repair_account_id
            if read_claude_oauth_credentials(claude_home)[0] == repair_credentials
            else current_account_id,
        )
        metadata = claude_auth_blob_metadata(repair_auth["auth_json"])
        known_auth = write_known_auth_state(
            source="claude",
            metadata=metadata,
            known_auth_path=known_auth_path,
            last_uploaded_digest=metadata["digest"],
            last_uploaded_account_id=metadata["account_id"],
            last_uploaded_auth_last_refresh=metadata["auth_last_refresh"],
            access_token_fingerprint=access_token_fingerprint(repair_credentials, "claude"),
            state_source="repair_auth_from_auth_pool",
        )
        return {
            "ok": True,
            "replaced": True,
            "repair": True,
            "triggered_by": ["claude"],
            "from_account_id": current_account_id,
            "to_account_id": repair_auth.get("account_id"),
            "to_email": repair_auth.get("email"),
            "to_plan_name": repair_auth.get("plan_name"),
            "known_auth": known_auth,
        }
    if replacement is None:
        return {"ok": True, "replaced": False, "reason": result.get("reason") or "no_better_auth_available", "triggered_by": ["claude"]}

    # refresh_current means this account is healthy and only needs a fresh access token for the
    # SAME account. If the hub couldn't refresh it and fell through to a DIFFERENT account, do NOT
    # swap a healthy owned account onto a borrowed one — keep the current account and retry next
    # cycle (its AT still has life; the worker keeps the pooled copy fresh). Genuinely quota-low or
    # invalidated accounts take the source_needs_replacement path (refresh_current=False) and are
    # still replaced/repaired. This prevents endless "switched to <pool account>" churn on a machine
    # whose own healthy account is host-managed (e.g. Claude Desktop) and can't be refreshed in place.
    if (
        refresh_current
        and replacement.get("account_id") != current_account_id
        and not current_auth_cannot_wait(payload, known_auth_path, claude_home=claude_home)
    ):
        return {"ok": True, "replaced": False, "reason": "kept_current_refresh_deferred", "triggered_by": ["claude"], "account_id": current_account_id}

    blob = json.loads(replacement["auth_json"])
    replacement_credentials = blob["credentials"]
    # Write every store, cache included. The keychain-first note this comment used to carry was one
    # layer out of date: modern Claude Code keeps its OAuth record in the encrypted token cache and
    # read_claude_oauth_credentials reads that FIRST, so a keychain+file install is shadowed by the
    # cache and the replacement never takes effect.
    def write_replacement_credentials():
        installed = install_claude_credentials(replacement_credentials, claude_home)
        if not installed.get("installed"):
            raise RuntimeError(f"Claude Code credential installation failed: {installed.get('reason')}")

    replacement_account_id = replacement.get("account_id")
    install_auth_with_usage_boundary(
        provider="claude",
        from_account_id=current_account_id,
        to_account_id=replacement_account_id,
        usage_state=usage_state,
        write_auth=write_replacement_credentials,
        read_installed_account=lambda: replacement_account_id
        if read_claude_oauth_credentials(claude_home)[0] == replacement_credentials
        else current_account_id,
    )
    metadata = claude_auth_blob_metadata(replacement["auth_json"])
    known_auth = write_known_auth_state(
        source="claude",
        metadata=metadata,
        known_auth_path=known_auth_path,
        last_uploaded_digest=metadata["digest"],
        last_uploaded_account_id=metadata["account_id"],
        last_uploaded_auth_last_refresh=metadata["auth_last_refresh"],
        access_token_fingerprint=access_token_fingerprint(replacement_credentials, "claude"),
        state_source="fetched_from_auth_pool",
    )
    if replacement.get("account_id") == current_account_id:
        return {
            "ok": True,
            "replaced": False,
            "auth_refreshed": True,
            "reason": "same_account_auth_refreshed",
            "triggered_by": ["claude"],
            "account_id": replacement.get("account_id"),
            "known_auth": known_auth,
        }

    return {
        "ok": True,
        "replaced": True,
        "triggered_by": ["claude"],
        "from_account_id": current_account_id,
        "to_account_id": replacement.get("account_id"),
        "to_email": replacement.get("email"),
        "to_plan_name": replacement.get("plan_name"),
        "latest_report": replacement.get("latest_report"),
        "known_auth": known_auth,
    }


def format_percent(value) -> str:
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if number.is_integer():
        return f"{int(number)}%"
    return f"{number:.1f}%"


def format_quota_window(payload: dict | None, window_key: str) -> str:
    window = ((payload or {}).get("windows") or {}).get(window_key)
    if not window:
        return "n/a"
    remaining = window.get("remaining_percent")
    if remaining is None:
        return "n/a"
    text = format_percent(remaining)
    reset_at = window.get("reset_at")
    try:
        is_zero = float(remaining) <= 0.0
    except (TypeError, ValueError):
        is_zero = False
    return f"{text} -> {reset_at}" if is_zero and reset_at else text


def format_quota_report(result: dict | None) -> str:
    if not result:
        return AUTH_POOL_MISSING_CONFIG_TEXT
    if result.get("reported"):
        return "quota reported"
    reason = result.get("reason")
    if reason == "missing_auth_pool_config":
        return AUTH_POOL_MISSING_CONFIG_TEXT
    if result.get("ok") is False:
        return f"quota report failed ({reason or 'error'})"
    return f"quota not reported ({reason})" if reason else "quota not reported"


def format_replacement(result: dict | None) -> str:
    if not result:
        return "replacement skipped"
    if result.get("repair_required"):
        target = result.get("repair_email") or result.get("repair_account_id")
        return f"repair required -> {target}" if target else "repair required"
    if result.get("replaced"):
        target = result.get("to_email") or result.get("to_account_id") or "new auth"
        return f"replaced -> {target}"
    if result.get("auth_refreshed"):
        target = result.get("account_id") or "current auth"
        return f"auth refreshed -> {target}"
    reason = result.get("reason")
    if result.get("ok") is False:
        return f"replacement failed ({reason or 'error'})"
    return f"replacement {reason}" if reason else "replacement skipped"


def format_source_summary(source_label: str, payload: dict | None, quota_report: dict | None, replacement: dict | None) -> str:
    status = (payload or {}).get("status") or "unknown"
    account = (payload or {}).get("account_id") or (payload or {}).get("email") or "unknown"
    parts = [
        f"{source_label}: {status} {account}",
        f"5H {format_quota_window(payload, '5h')}",
        f"1week {format_quota_window(payload, '1week')}",
        format_quota_report(quota_report),
        format_replacement(replacement),
    ]
    error = (payload or {}).get("error")
    if error:
        parts.append(f"error {error}")
    return " | ".join(parts)


def format_strip_warning(result: dict) -> str:
    """Surface a Phase-4 strip that did not take. Silence here is how the upload -> strip ->
    Claude Code rewrites a real RT -> upload loop stayed invisible: every cycle looked like a
    clean "uploaded" while the machine kept rotating the pooled token family."""
    strip = result.get("local_refresh_token_stripped") or {}
    if not strip or strip.get("stripped"):
        return ""
    stores = ", ".join(strip.get("unstripped_stores") or [])
    return f" [local RT still live: {stores or strip.get('reason') or 'unknown'}]"


def format_auth_pool_sync(sync_result: dict | None) -> str:
    sync_result = sync_result or {}
    parts = []
    for source in ("codex", "claude"):
        result = sync_result.get(source)
        if not result:
            parts.append(f"{source} {AUTH_POOL_MISSING_CONFIG_TEXT}")
            continue
        if result.get("uploaded"):
            parts.append(f"{source} uploaded{format_strip_warning(result)}")
        elif result.get("ok") is False:
            # "failed" with no reason is unreadable in the log — carry the reason and, when the
            # failure came from an HTTP call, the nested error with it.
            reason = result.get("reason") or "unknown"
            detail = (result.get("entry") or result.get("delete_result") or {}).get("error")
            parts.append(f"{source} failed ({reason}{': ' + str(detail)[:120] if detail else ''})")
        elif result.get("reason") == "missing_auth_pool_config":
            parts.append(f"{source} {AUTH_POOL_MISSING_CONFIG_TEXT}")
        else:
            parts.append(f"{source} {result.get('reason') or 'ok'}{format_strip_warning(result)}")
    return "; ".join(parts)


def format_guard_summary(result: dict) -> str:
    status = "OK" if result.get("ok") else "ERROR"
    timings = result.get("timings") or {}
    total_seconds = timings.get("process_total") or timings.get("total")
    header = f"Quota guard: {status}"
    if total_seconds is not None:
        header += f" ({total_seconds}s)"

    app_server = result.get("codex_app_server") or {}
    app_server_status = "restarted" if app_server.get("restarted") else "not restarted"
    app_server_reason = app_server.get("reason")
    self_update = result.get("self_update") or {}
    if self_update.get("ok") is False:
        self_update_error = str(self_update.get("error") or "unknown error")[:300]
        self_update_text = f"failed ({self_update_error})"
    else:
        self_update_text = "updated" if self_update.get("updated") else self_update.get("reason") or "ok"
    errors = result.get("errors") or {}

    lines = [
        header,
        format_source_summary("Codex", result.get("codex"), (result.get("quota_report") or {}).get("codex"), (result.get("replacement") or {}).get("codex")),
        format_source_summary("Claude", result.get("claude"), (result.get("quota_report") or {}).get("claude"), (result.get("replacement") or {}).get("claude")),
        f"Auth pool: {format_auth_pool_sync(result.get('auth_pool_sync'))}",
        f"Codex app-server: {app_server_status}" + (f" ({app_server_reason})" if app_server_reason else ""),
        f"Self update: {self_update_text}",
    ]

    invalidated = (result.get("notifications") or {}).get("uploaded_invalidated_auths") or {}
    if invalidated.get("count"):
        labels = []
        for account in (invalidated.get("accounts") or [])[:5]:
            name = account.get("email") or account.get("account_id") or "unknown account"
            source_label = str(account.get("source") or "auth").upper()
            plan = account.get("plan_name")
            labels.append(f"{source_label} {name}" + (f" ({plan})" if plan else ""))
        extra = invalidated["count"] - len(labels)
        suffix = f", +{extra} more" if extra > 0 else ""
        note = "" if invalidated.get("shown") else f" [{invalidated.get('reason')}]"
        lines.append("Login required (re-login then rerun): " + "; ".join(labels) + suffix + note)

    warnings = result.get("warnings") or {}
    if warnings:
        warning_labels = []
        scheduler = warnings.get("scheduler")
        if scheduler:
            warning_labels.append(f"scheduler {scheduler.get('reason') or 'warning'}")
        for key in sorted(k for k in warnings.keys() if k != "scheduler"):
            warning = warnings.get(key) or {}
            warning_labels.append(f"{key} {warning.get('reason') or 'warning'}")
        lines.append("Warnings: " + ", ".join(warning_labels))

    lines.append("Errors: " + (", ".join(sorted(errors.keys())) if errors else "none"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run one local quota-guard cycle: probe current Codex and Claude state, upload auths, "
            "and fetch a better same-source auth when the current quota falls below threshold."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--auth-pool-url",
        help="Hub base URL. If omitted, falls back to ~/.agents/auth/quota-reporter.json.",
    )
    parser.add_argument(
        "--auth-pool-user-token",
        help="Personal auth-pool token. If omitted, falls back to ~/.agents/auth/quota-reporter.json.",
    )
    parser.add_argument(
        "--codex-auth-path",
        type=Path,
        default=SOURCE_AUTH_PATH,
        help="Local Codex auth.json path to probe, upload, and replace when a better Codex auth is fetched.",
    )
    parser.add_argument(
        "--claude-home",
        type=Path,
        default=CLAUDE_HOME,
        help="Claude home directory containing .credentials.json, settings.json, and statusline snapshots.",
    )
    parser.add_argument(
        "--known-auth-path",
        type=Path,
        default=KNOWN_AUTH_PATH,
        help="State file that remembers the last uploaded auth metadata for each source.",
    )
    parser.add_argument(
        "--seed",
        choices=["claude"],
        default=None,
        help="One-shot: seed the pool from this source's CLI login (upload its real refresh token, then "
        "verify it is healthy in the hub) instead of running the full guard cycle. If the CLI lane is not "
        "logged in, prints how to `<cli> login` once.",
    )
    parser.add_argument(
        "--threshold-percent",
        type=float,
        default=20.0,
        help="Rotate to a better same-source auth when the current 5H remaining quota is below this percentage.",
    )
    parser.add_argument(
        "--weekly-threshold-percent",
        type=float,
        default=5.0,
        help="Rotate to a better same-source auth when the current 1week remaining quota is below this percentage.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the full guard result JSON. This is not a dry-run; uploads and replacements still occur.",
    )
    parser.add_argument(
        "--print-only",
        action="store_true",
        dest="json_output",
        help="Deprecated alias for --json.",
    )
    parser.add_argument(
        "--no-toast",
        action="store_true",
        help="Do not show a desktop notification after a successful auth replacement.",
    )
    parser.add_argument(
        "--no-restart-codex-app-server",
        action="store_true",
        help="Do not request a managed Codex app-server daemon restart after writing Codex auth.json.",
    )
    parser.add_argument(
        "--skip-self-update",
        action="store_true",
        help="Skip the startup check that updates this installed skill from GitHub before running the guard.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ask the hub to skip its rationing wait for the Codex fetch this cycle makes. It does not "
        "make the cycle fetch when it would not have: a healthy, unexpiring account is still left alone. "
        "The desktop refresh shortcut passes it; the scheduled guard never does.",
    )
    parser.add_argument(
        "--switch-account",
        choices=["codex", "claude"],
        default=None,
        help="Force this cycle to fetch and install a DIFFERENT same-source auth from the pool for the "
        "given source, regardless of the current quota threshold (e.g. when the current account looks "
        "healthy but is failing for another reason, such as a model-capacity error). Requires the "
        "current account to already be synced to the hub this cycle; otherwise the guard reports "
        "current_account_not_on_hub and leaves the local auth untouched. Still requires the pool to "
        "hold a healthy, different account to hand back.",
    )
    return parser


def without_sensitive_refresh_capture(payload: dict | None) -> dict | None:
    if payload is None:
        return None
    sanitized = copy.deepcopy(payload)
    refresh_capture = sanitized.get("refresh_capture")
    if isinstance(refresh_capture, dict):
        refresh_capture.pop("refreshed_auth_json", None)
    return sanitized


def persist_refreshed_codex_auth(codex_auth_path: Path, payload: dict | None) -> dict:
    refresh_capture = (payload or {}).get("refresh_capture") or {}
    delta = refresh_capture.get("delta") or {}
    refreshed_metadata = refresh_capture.get("refreshed_metadata") or {}
    refreshed_auth_json = refresh_capture.get("refreshed_auth_json")
    if not (delta.get("refreshed") and refreshed_auth_json and refreshed_metadata):
        return {"written": False, "reason": "not_refreshed"}

    current_account_id = (payload or {}).get("account_id")
    refreshed_account_id = refreshed_metadata.get("account_id")
    if current_account_id != refreshed_account_id:
        return {"written": False, "reason": "account_changed"}

    codex_auth_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(codex_auth_path.parent),
        prefix=f".{codex_auth_path.name}.",
        delete=False,
    ) as temp_file:
        temp_file.write(refreshed_auth_json)
        temp_file.flush()
        os.fsync(temp_file.fileno())
        temp_path = Path(temp_file.name)
    temp_path.chmod(0o600)
    os.replace(temp_path, codex_auth_path)
    codex_auth_path.chmod(0o600)

    for key in ("provider_account_id", "email", "name", "plan_name", "auth_last_refresh", "auth_path"):
        if key in refreshed_metadata:
            payload[key] = refreshed_metadata[key]
    payload["local_auth_refresh"] = {
        "written": True,
        "auth_last_refresh": refreshed_metadata.get("auth_last_refresh"),
        "digest": refreshed_metadata.get("digest"),
    }
    return payload["local_auth_refresh"]


def current_codex_payload(codex_auth_path: Path) -> dict | None:
    if not codex_auth_path.exists():
        return None
    payload = probe_codex(codex_auth_path, capture_refreshed_auth=True)
    persist_refreshed_codex_auth(codex_auth_path, payload)
    return without_sensitive_refresh_capture(payload)


def run_guard(args: argparse.Namespace) -> dict:
    timings = {}
    total_started = time.perf_counter()
    guard_errors = {}
    try:
        config = timed_guard_step(timings, "load_config", lambda: load_config(args))
    except Exception as error:
        config = {}
        guard_errors["config"] = guard_exception_result("load_config_failed", error)
    try:
        threshold_percent = float(config.get("threshold_percent", args.threshold_percent))
        weekly_threshold_percent = float(config.get("weekly_threshold_percent", args.weekly_threshold_percent))
    except Exception as error:
        threshold_percent = args.threshold_percent
        weekly_threshold_percent = args.weekly_threshold_percent
        guard_errors["config_thresholds"] = guard_exception_result("load_config_thresholds_failed", error)
    try:
        timed_guard_step(timings, "trim_logs", lambda: [trim_guard_log(path) for path in (LOG_PATH, ERROR_LOG_PATH)])
    except Exception as error:
        guard_errors["trim_logs"] = guard_exception_result("trim_logs_failed", error)

    usage_state = None
    usage_state_path = args.known_auth_path.parent / "token-usage.sqlite3"
    try:
        usage_state = timed_guard_step(
            timings,
            "token_usage_state",
            lambda: TokenUsageState(usage_state_path),
        )
    except Exception as error:
        guard_errors["token_usage"] = guard_exception_result("token_usage_state_failed", error)

    warnings = {}
    desktop_shortcut_check = run_guard_step(
        "desktop_shortcut_check_failed",
        lambda: timed_guard_step(
            timings,
            "desktop_shortcut_check",
            lambda: ensure_desktop_shortcut(),
        ),
    )
    if desktop_shortcut_check.get("ok") is False:
        warnings["desktop_shortcut"] = desktop_shortcut_check
    scheduler_check = run_guard_step(
        "scheduler_check_failed",
        lambda: timed_guard_step(timings, "scheduler_check", lambda: ensure_scheduler_registration(config)),
    )
    if scheduler_check.get("ok") is False:
        warnings["scheduler"] = scheduler_check

    try:
        codex_payload = timed_guard_step(timings, "codex_probe", lambda: current_codex_payload(args.codex_auth_path))
    except Exception as error:
        codex_payload = source_probe_error_payload("codex", error, args.codex_auth_path)
        guard_errors["codex_probe"] = guard_exception_result("codex_probe_failed", error)

    claude_custom_provider = detect_claude_custom_provider_env(args.claude_home)
    try:
        if claude_custom_provider is not None:
            claude_payload = timed_guard_step(
                timings,
                "claude_probe",
                lambda: custom_provider_claude_payload(args.claude_home, claude_custom_provider),
            )
        else:
            claude_payload = timed_guard_step(timings, "claude_probe", lambda: probe_claude(args.claude_home))
    except Exception as error:
        claude_payload = source_probe_error_payload("claude", error, args.claude_home)
        guard_errors["claude_probe"] = guard_exception_result("claude_probe_failed", error)

    # Read once per cycle, before anything is sent. None means the list could not be read, and every
    # hub-bound step then treats every account as excluded (account_upload_excluded) -- that cycle
    # sends no credential, quota identity or usage rather than risk sending a private account's.
    upload_exclusions = None
    owner_only_accounts = frozenset()
    if config.get("auth_pool_url") and config.get("auth_pool_user_token"):
        try:
            upload_exclusions, owner_only_accounts = timed_guard_step(
                timings, "upload_exclusions", lambda: load_account_policies(config),
            )
        except Exception as error:
            guard_errors["upload_exclusions"] = guard_exception_result("upload_exclusions_failed", error)

    sync_result = {}
    quota_report_result = {}
    if config.get("auth_pool_url") and config.get("auth_pool_user_token"):
        # Bundled whether or not it is reportable quota: the hub's ingest applies its own gate, and the
        # probe is also the only witness the hub has that a deferred upload's access token works
        # (uploadSupersedesRefreshVerdict). An account whose workspace is out of credits still
        # authenticated and was metered -- hr@stardust.ai on 2026-09-22 -- and withholding that probe
        # left its owner told to re-login a credential they had just re-logged in.
        codex_upload_quota = without_sensitive_refresh_capture(codex_payload)
        codex_upload_preflight = codex_rotating_upload_preflight(
            args.codex_auth_path,
            restart_enabled=not getattr(args, "no_restart_codex_app_server", False),
        )
        if not codex_upload_preflight.get("allowed"):
            sync_result["codex"] = {
                "ok": False,
                "uploaded": False,
                "reason": codex_upload_preflight["reason"],
                "app_server": codex_upload_preflight,
            }
            timings["codex_auth_pool_sync"] = 0.0
        else:
            sync_result["codex"] = run_guard_step(
                "codex_auth_pool_sync_failed",
                lambda: timed_guard_step(
                    timings,
                    "codex_auth_pool_sync",
                    lambda: sync_current_codex_auth_pool(
                        config["auth_pool_url"],
                        config["auth_pool_user_token"],
                        auth_path=args.codex_auth_path,
                        known_auth_path=args.known_auth_path,
                        quota_payload=codex_upload_quota,
                        upload_exclusions=upload_exclusions,
                    ),
                ),
            )
        quota_report_result["codex"] = run_guard_step(
            "codex_quota_report_failed",
            lambda: timed_guard_step(
                timings,
                "codex_quota_report",
                lambda: report_current_quota_to_auth_pool(
                    config, "codex", codex_payload, upload_exclusions, scheduler_warning=warnings.get("scheduler")
                ),
            ),
        )
        quota_report_result["claude"] = run_guard_step(
            "claude_quota_report_failed",
            lambda: timed_guard_step(
                timings,
                "claude_quota_report",
                lambda: report_current_quota_to_auth_pool(
                    config, "claude", claude_payload, upload_exclusions, scheduler_warning=warnings.get("scheduler")
                ),
            ),
        )
        if claude_custom_provider is not None:
            sync_result["claude"] = {"ok": True, "uploaded": False, "reason": claude_payload.get("error")}
            timings["claude_auth_pool_sync"] = 0.0
        else:
            sync_result["claude"] = run_guard_step(
                "claude_auth_pool_sync_failed",
                lambda: timed_guard_step(
                    timings,
                    "claude_auth_pool_sync",
                    lambda: sync_current_claude_auth_pool(
                        config["auth_pool_url"],
                        config["auth_pool_user_token"],
                        claude_home=args.claude_home,
                        known_auth_path=args.known_auth_path,
                        probed_payload=claude_payload,
                        quota_payload=without_sensitive_refresh_capture(claude_payload),
                        upload_exclusions=upload_exclusions,
                    ),
                ),
            )
            # A strip only rewrites the stores; the running app keeps its refresh token in memory and
            # writes it back later (measured: stores stayed clean 2h52m, then the app restored a real
            # RT and re-minted). Only a restart clears that, and only while no session would die with
            # it — there is no `app-server daemon restart` on the claude side. Opt-in, and it declines
            # unless the strip has already landed.
            claude_app_restart = run_guard_step(
                "claude_app_restart_failed",
                lambda: restart_claude_app_if_idle(
                    args.claude_home,
                    enabled=bool(config.get("restart_claude_app_when_idle")),
                ),
            )

    codex_replacement = run_guard_step(
        "codex_replacement_failed",
        lambda: timed_guard_step(
            timings,
            "codex_replacement",
            lambda: maybe_replace_codex_auth(
                config,
                codex_payload,
                args.codex_auth_path,
                args.known_auth_path,
                threshold_percent,
                weekly_threshold_percent,
                usage_state,
                force_switch=getattr(args, "switch_account", None) == "codex",
                force_fetch=getattr(args, "force", False),
                current_account_synced=current_account_confirmed_on_hub(sync_result.get("codex")),
                upload_exclusions=upload_exclusions,
                owner_only_accounts=owner_only_accounts,
            ),
        ),
    )
    claude_replacement = run_guard_step(
        "claude_replacement_failed",
        lambda: timed_guard_step(
            timings,
            "claude_replacement",
            lambda: maybe_replace_claude_auth(
                config,
                claude_payload,
                args.claude_home,
                args.known_auth_path,
                threshold_percent,
                weekly_threshold_percent,
                usage_state,
                force_switch=getattr(args, "switch_account", None) == "claude",
                current_account_synced=current_account_confirmed_on_hub(sync_result.get("claude")),
                upload_exclusions=upload_exclusions,
            ),
        ),
    )
    claude_desktop_seed = run_guard_step(
        "claude_desktop_seed_failed",
        lambda: timed_guard_step(
            timings, "claude_desktop_seed", lambda: seed_claude_desktop_from_pool_credential(args.claude_home)
        ),
    )
    codex_auth_changed = bool(
        (codex_payload or {}).get("local_auth_refresh", {}).get("written")
        or sync_result.get("codex", {}).get("refreshed_auth_installed", {}).get("installed")
        or sync_result.get("codex", {}).get("local_refresh_token_stripped", {}).get("stripped")
        or codex_replacement.get("replaced")
        or codex_replacement.get("auth_refreshed")
        or codex_replacement.get("repair_installed")
    )
    codex_app_server = {"restarted": False, "reason": "codex_auth_unchanged"}
    codex_activity = codex_app_server_activity()
    codex_processes = guard_codex_app_server_processes()
    codex_identity = current_codex_app_server(codex_activity, codex_processes)
    if (
        codex_replacement.get("replaced")
        or codex_replacement.get("auth_refreshed")
        or codex_replacement.get("auth_fetched")
    ) and not getattr(args, "no_restart_codex_app_server", False):
        # An explicit fetch must take effect in the daemon, even when the Desktop activity
        # exporter is absent. The daemon command targets this user's managed server.
        codex_app_server = timed_guard_step(timings, "codex_app_server", restart_codex_app_server)
        codex_app_server["trigger"] = "codex_fetch"
    elif codex_activity.get("status") != "idle":
        # A PID only proves an app-server exists; this exporter proves whether it hosts work. No
        # snapshot is deliberately not evidence of idleness, so an upgrade cannot interrupt a task
        # merely because the plugin has not yet started.
        codex_app_server = {
            "restarted": False,
            "reason": "active_codex_agents" if codex_activity.get("status") == "active" else "codex_activity_unknown",
            "activity": codex_activity,
            "app_server_identity": codex_identity,
        }
        timings["codex_app_server"] = 0.0
    elif (
        codex_identity.get("status") != "known"
        and (codex_processes or codex_activity.get("app_server_pid") is not None)
    ):
        # Multiple local app-servers are common when the Desktop app and a standalone daemon have
        # both been opened. An idle snapshot without its exporter-bound PID cannot tell us which
        # one owns the current session, so no restart or retirement is safe.
        codex_app_server = {
            "restarted": False,
            "reason": "codex_app_server_identity_unknown",
            "activity": codex_activity,
            "app_server_identity": codex_identity,
        }
        timings["codex_app_server"] = 0.0
    elif codex_auth_changed:
        if getattr(args, "no_restart_codex_app_server", False):
            codex_app_server = {
                "restarted": False,
                "reason": "disabled",
                "trigger": "codex_auth_changed",
                "app_server_identity": codex_identity,
            }
            timings["codex_app_server"] = 0.0
        else:
            target_processes = [codex_identity["process"]] if codex_identity.get("status") == "known" else None
            codex_app_server = timed_guard_step(
                timings,
                "codex_app_server",
                lambda: restart_or_retire_idle_codex_app_server(target_processes),
            )
            codex_app_server["trigger"] = "codex_auth_changed"
            codex_app_server["app_server_identity"] = codex_identity
    else:
        stale_check = (
            stale_codex_app_server_for_auth(args.codex_auth_path, codex_processes)
            if codex_processes
            else stale_codex_app_server_for_auth(args.codex_auth_path)
        )
        if stale_check.get("reason") == "app_server_started_before_auth":
            if getattr(args, "no_restart_codex_app_server", False):
                codex_app_server = {
                    "restarted": False,
                    "reason": "disabled",
                    "trigger": "auth_newer_than_app_server",
                    "app_server_identity": codex_identity,
                }
                timings["codex_app_server"] = 0.0
            else:
                target_processes = [codex_identity["process"]] if codex_identity.get("status") == "known" else None
                codex_app_server = timed_guard_step(
                    timings,
                    "codex_app_server",
                    lambda: restart_or_retire_idle_codex_app_server(target_processes),
                )
                codex_app_server["trigger"] = "auth_newer_than_app_server"
                codex_app_server["app_server_identity"] = codex_identity
            codex_app_server["stale_check"] = stale_check
        else:
            timings["codex_app_server"] = 0.0

    codex_refresh_handoff = {"completed": False, "reason": "not_pending"}
    pending_handoff = known_codex_refresh_handoff(args.known_auth_path)
    if pending_handoff:
        # The handoff exists so the hub never rotates a refresh token some local Codex still holds.
        # Two things prove nothing does: this cycle restarted or retired the app-server, or no Codex
        # process is running and auth.json has no real refresh token for the next one to read. The
        # first needs the Desktop activity exporter, which no machine but one ever ran -- 15 of 22
        # pooled codex accounts sat pending for up to a week (2026-09-23), the hub unable to refresh
        # them and their owners' Codex rotating them underneath the pool. The second needs only the
        # process table and the file; the file condition is what makes a Codex launched a second
        # later harmless.
        disk_refresh_token = local_codex_disk_refresh_token_state(args.codex_auth_path)
        local_codex_pids = (
            []
            if codex_app_server.get("restarted") or codex_app_server.get("retired")
            else local_codex_process_pids()
        )
        if disk_refresh_token != "none" and not (codex_app_server.get("restarted") or codex_app_server.get("retired")):
            codex_refresh_handoff = {"completed": False, "reason": f"local_disk_refresh_token_{disk_refresh_token}"}
        elif local_codex_pids is None:
            codex_refresh_handoff = {"completed": False, "reason": "local_codex_inventory_unavailable"}
        elif local_codex_pids:
            codex_refresh_handoff = {"completed": False, "reason": "local_codex_running", "pids": local_codex_pids}
        elif not pending_handoff.get("account_id"):
            codex_refresh_handoff = {"completed": False, "reason": "pending_account_missing"}
        else:
            completed = run_guard_step(
                "codex_refresh_handoff_completion_failed",
                lambda: complete_codex_refresh_handoff(
                    config["auth_pool_url"], config["auth_pool_user_token"], pending_handoff["account_id"],
                ),
            )
            if completed.get("ok"):
                set_known_codex_refresh_handoff(args.known_auth_path, False)
                codex_refresh_handoff = {"completed": True, "account_id": pending_handoff["account_id"]}
            else:
                codex_refresh_handoff = {"completed": False, "reason": "hub_completion_failed"}

    if usage_state is None:
        token_usage = guard_errors["token_usage"]
        timings["token_usage"] = 0.0
    else:
        effective_codex_account_id = effective_usage_account_id(
            codex_payload,
            codex_replacement,
        )
        effective_claude_account_id = effective_usage_account_id(
            claude_payload,
            claude_replacement,
            require_resolved_identity_on_error=True,
        )
        token_usage = run_guard_step(
            "token_usage_collection_failed",
            lambda: timed_guard_step(
                timings,
                "token_usage",
                lambda: collect_and_report_token_usage(
                    config=config,
                    codex_account_id=effective_codex_account_id,
                    claude_account_id=effective_claude_account_id,
                    state=usage_state,
                    upload_exclusions=upload_exclusions,
                ),
            ),
        )
        if token_usage.get("ok") is False:
            guard_errors["token_usage"] = token_usage
        token_usage["repair"] = maybe_start_usage_repair(usage_state)
        # The usage upload is the one write path a report-only machine always exercises, so a
        # version refusal here has to drive the updater exactly as one on quota or fetch does.
        notify_hub_notices(token_usage)
        enforce_hub_upgrade_demand(token_usage)
        try:
            usage_state.close()
        except Exception as error:
            guard_errors["token_usage_state_close"] = guard_exception_result(
                "token_usage_state_close_failed", error
            )

    notifications = {}
    if not getattr(args, "no_toast", False):
        def notify_all():
            if warnings.get("scheduler"):
                notifications["scheduler"] = notify_scheduler_warning(warnings["scheduler"])
            notifications["probe_failures"] = notify_probe_failures(quota_report_result)
            notifications["codex"] = notify_replacement_success("codex", codex_replacement)
            notifications["claude"] = notify_replacement_success("claude", claude_replacement)
            notifications["uploaded_invalidated_auths"] = notify_uploaded_invalidated_auths(config)
        timed_guard_step(timings, "notifications", notify_all)
    else:
        timings["notifications"] = 0.0

    timings["total"] = round(time.perf_counter() - total_started, 3)

    return {
        "ok": True,
        "threshold_percent": threshold_percent,
        "weekly_threshold_percent": weekly_threshold_percent,
        "codex": codex_payload,
        "claude": claude_payload,
        "auth_pool_sync": sync_result,
        "quota_report": quota_report_result,
        "replacement": {
            "codex": codex_replacement,
            "claude": claude_replacement,
        },
        "claude_desktop_seed": claude_desktop_seed,
        "codex_app_server": codex_app_server,
        "codex_refresh_handoff": codex_refresh_handoff,
        "token_usage": token_usage,
        "notifications": notifications,
        "warnings": warnings,
        "errors": guard_errors,
        "timings": timings,
    }


def pooled_items_for_source(config: dict, source: str) -> dict:
    """Fetch the hub /api/status and return this source's pool entries with their status — used to
    verify a seed actually landed healthy in the pool."""
    try:
        status = fetch_auth_pool_status(config["auth_pool_url"], config["auth_pool_user_token"])
    except Exception as error:
        return {"ok": False, "error": str(error), "items": []}
    items = [
        {
            "account_id": i.get("account_id"),
            "status": i.get("status"),
            "error": i.get("error"),
            "uploader_email": i.get("uploader_email"),
        }
        for i in (status.get("items") or [])
        if i.get("source") == source
    ]
    return {"ok": True, "items": items}


def run_seed(args, source: str) -> int:
    """One-shot: seed the pool from a source's CLI login, then verify it came up healthy in the hub.
    Exit code: 0 = a healthy account is pooled, 1 = needs attention (login / RT-dead), 2 = misconfigured."""
    try:
        config = load_config(args)
    except Exception as error:
        print(f"seed {source}: could not load config: {error}")
        return 2
    if not config.get("auth_pool_url") or not config.get("auth_pool_user_token"):
        print(f"seed {source}: no auth pool configured — run the installer first.")
        return 2

    state = cli_auth_seed_state(source, claude_home=args.claude_home)
    print(f"seed {source}: local CLI auth = {state.get('state')}")
    if state.get("state") == SEED_STATE_NOT_LOGGED_IN:
        for line in seed_guidance_lines(state):
            print(line)
        return 1

    # ready_to_seed -> uploads the real RT (guard then auto-strips it to AT-only); already_pooled -> a
    # no-op upload. Either way, then verify the account is healthy in the hub.
    sync = sync_current_claude_auth_pool(
        config["auth_pool_url"], config["auth_pool_user_token"],
        claude_home=args.claude_home, known_auth_path=args.known_auth_path,
    )
    print(f"seed {source}: sync uploaded={sync.get('uploaded')} reason={sync.get('reason')}")

    health = pooled_items_for_source(config, source)
    if not health.get("ok"):
        print(f"seed {source}: could not verify hub status: {health.get('error')}")
        return 1
    mine = [i for i in health["items"] if i.get("uploader_email") == config.get("auth_pool_user_email")] or health["items"]
    healthy = False
    for i in mine:
        flag = "ok" if i.get("status") == "ok" else f"ERROR ({i.get('error') or 'n/a'})"
        print(f"  hub: {source} {i.get('account_id')} -> {flag}")
        healthy = healthy or i.get("status") == "ok"
    if healthy:
        print(f"seed {source}: DONE — a {source} account is healthy in the pool.")
        return 0
    print(f"seed {source}: uploaded, but no {source} account is healthy in the hub yet "
          f"(give the worker a cycle; if it stays RT-dead, the refresh token is revoked — re-login once).")
    return 1


def main() -> None:
    args = build_parser().parse_args()
    if getattr(args, "seed", None):
        sys.exit(run_seed(args, args.seed))
    process_started = time.perf_counter()
    self_update_started = time.perf_counter()
    # Reported, not swallowed: a config that cannot be read fails again, visibly, in run_guard.
    hub_move = run_guard_step("hub_move_failed", lambda: {"ok": True, "moved": move_config_off_retired_hub()})
    try:
        startup_config = load_config(args)
    except Exception:
        startup_config = {}
    self_update = (
        {"ok": True, "updated": False, "reason": "skipped"}
        if args.skip_self_update or startup_config.get("disable_self_update") is True
        else self_update_skill()
    )
    self_update_elapsed = round(time.perf_counter() - self_update_started, 3)
    if self_update.get("updated"):
        os.chdir(Path.home())
    result = run_guard(args)
    result["self_update"] = self_update
    result["hub_move"] = hub_move
    result.setdefault("timings", {})["self_update"] = self_update_elapsed
    result["timings"]["process_total"] = round(time.perf_counter() - process_started, 3)
    if args.json_output:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_guard_summary(result))


if __name__ == "__main__":
    main()
