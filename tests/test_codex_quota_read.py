import io
import json
import sys
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills/quota-reporter/scripts"))
import codex_quota_read as quota
import quota_guard


AUTH = {"tokens": {"account_id": "workspace-1", "access_token": "synthetic-token"}}
META = {"account_id": "user@example.com", "provider_account_id": "workspace-1", "access_token_fingerprint": "fingerprint", "email": "user@example.com", "name": None, "plan_name": "Pro", "auth_last_refresh": None, "auth_path": "/synthetic/auth.json"}
USAGE = {"account_id": "workspace-1", "plan_type": "pro", "rate_limit": {"allowed": True, "limit_reached": False, "primary_window": {"used_percent": 2, "limit_window_seconds": 604800, "reset_at": 1900000000}, "secondary_window": None}}


def read_usage(body=USAGE, error=None):
    with mock.patch.object(quota, "auth_metadata", return_value=META), mock.patch.object(quota, "read_json", return_value=AUTH), mock.patch.object(quota, "access_token_fingerprint", return_value="fingerprint"), mock.patch.object(quota, "open_usage", side_effect=error or [io.BytesIO(json.dumps(body).encode())]):
        return quota.probe_codex_quota(Path("/synthetic/auth.json"))


def test_reads_quota_without_starting_a_model():
    result = read_usage()
    assert result["status"] == "ok"
    assert result["windows"]["1week"]["remaining_percent"] == 98
    assert result["windows"]["5h"] is None
    assert result["usage_summary"]["probe_kind"] == "quota_only"


def test_wrong_account_and_missing_window_are_not_successes():
    assert read_usage({**USAGE, "account_id": "different"})["status"] == "error"
    assert read_usage({**USAGE, "rate_limit": {"allowed": True}})["status"] == "error"


def test_free_plan_without_a_weekly_window_remains_an_actionable_error():
    result = read_usage({**USAGE, "plan_type": "free", "rate_limit": {"allowed": True}})
    assert result["error"] == quota.CODEX_FREE_PLAN_ERROR
    assert quota_guard.source_needs_replacement(result, 20, 5)


def test_five_hour_and_weekly_windows_are_not_confused():
    data = {**USAGE, "rate_limit": {**USAGE["rate_limit"], "secondary_window": {"used_percent": 83, "limit_window_seconds": 18000, "reset_at": 1900000000}}}
    result = read_usage(data)
    assert result["windows"]["5h"]["remaining_percent"] == 17
    assert result["windows"]["1week"]["remaining_percent"] == 98
    assert quota_guard.source_needs_replacement(result, 20, 5)


def test_unstarted_weekly_window_without_reset_is_valid_local_quota():
    window = {"used_percent": 0, "limit_window_seconds": 604800, "reset_at": None}
    result = read_usage({**USAGE, "rate_limit": {**USAGE["rate_limit"], "primary_window": window}})
    assert result["status"] == "ok"
    assert result["windows"]["1week"]["remaining_percent"] == 100
    assert result["windows"]["1week"]["reset_at"] is None
    assert not quota_guard.source_needs_replacement(result, 20, 5)


def test_http_401_is_structured_and_never_exposes_response_body():
    error = urllib.error.HTTPError("https://example.invalid", 401, "synthetic secret", {}, None)
    result = read_usage(error=error)
    assert result["status"] == "error"
    assert result["error"] == quota.CODEX_ACCESS_TOKEN_REJECTED
    assert "synthetic secret" not in json.dumps(result)


def test_network_error_is_unknown_not_invalid_auth():
    result = read_usage(error=urllib.error.URLError("network down"))
    assert result["error"] == "codex quota request unavailable"
    assert result["windows"]["1week"] is None


def test_backend_disallows_included_usage_even_with_remaining_weekly_quota():
    result = read_usage({**USAGE, "rate_limit": {**USAGE["rate_limit"], "allowed": False}})
    assert result["error"] == quota.CODEX_USAGE_UNAVAILABLE
    assert quota_guard.source_needs_replacement(result, 20, 5)


def test_local_guard_uses_quota_read_without_model_exec(tmp_path):
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    payload = {"status": "ok", "access_token_fingerprint": "same", "provider_account_id": "workspace"}
    with mock.patch.object(quota_guard, "probe_codex_quota", return_value=payload) as probe, mock.patch.object(quota_guard, "auth_metadata", return_value=payload):
        assert quota_guard.current_codex_payload(auth) == payload
        probe.assert_called_once_with(auth)


def test_guard_discards_a_reading_if_the_local_credential_changed(tmp_path):
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    payload = {"status": "ok", "access_token_fingerprint": "old", "provider_account_id": "workspace", "windows": USAGE}
    current = {"access_token_fingerprint": "new", "provider_account_id": "workspace"}
    with mock.patch.object(quota_guard, "probe_codex_quota", return_value=payload), mock.patch.object(quota_guard, "auth_metadata", return_value=current):
        result = quota_guard.current_codex_payload(auth)
    assert result["status"] == "error"
    assert not quota_guard.source_needs_replacement(result, 20, 5)


def test_rejected_access_token_asks_hub_for_a_replacement(tmp_path):
    payload = {"account_id": "user@example.com", "status": "error", "error": quota.CODEX_ACCESS_TOKEN_REJECTED, "windows": {}}
    config = {"auth_pool_url": "https://example.invalid", "auth_pool_user_token": "synthetic"}
    with mock.patch.object(quota_guard, "fetch_best_auth", return_value={"reason": "no_better_auth_available"}) as fetch:
        quota_guard.maybe_replace_codex_auth(config, payload, tmp_path / "auth.json", tmp_path / "known.json", 20, 5)
    assert fetch.call_args.kwargs["refresh_current"] is False


def test_rejected_access_token_notice_does_not_claim_auto_switch_is_disabled(tmp_path):
    report = {"codex": {"heartbeat": {"status": "error", "error": quota.CODEX_ACCESS_TOKEN_REJECTED}}}
    with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
        for i in range(3):
            quota_guard.notify_probe_failures(report, now=1000 + i, state_path=tmp_path / "failure.json")
    assert notify.called
    assert "不会自动换号" not in notify.call_args.args[1]


def test_hub_ignored_quota_is_not_reported_as_success():
    config = {"auth_pool_url": "https://example.invalid", "auth_pool_user_token": "synthetic"}
    payload = {"source": "codex", "account_id": "user@example.com", "status": "ok",
               "windows": {"5h": None, "1week": {"remaining_percent": 98, "reset_at": "2030-01-01T00:00:00Z"}}}
    with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True, "ignored": True, "reason": "quota_unavailable"}):
        result = quota_guard.report_current_quota_to_auth_pool(config, "codex", payload)
    assert result["reported"] is False
    assert result["reason"] == "quota_unavailable"


def test_blocked_account_says_why_until_when_and_why_no_switch():
    limits = {
        "allowed": False,
        "primary_window": {"used_percent": 100, "limit_window_seconds": 18000, "reset_at": 4_000_000_000},
        "secondary_window": {"used_percent": 39, "limit_window_seconds": 604800, "reset_at": 4_000_500_000},
    }
    payload = read_usage({**USAGE, "rate_limit": limits})
    refused = {"reason": "fair_share_cap", "notices": [{"code": "fair_share_cap", "message": "超出公平额度说明"}]}
    replacement = {"ok": True, "replaced": False, "reason": refused["reason"], "notice": quota_guard.refusal_notice(refused)}
    line = quota_guard.format_source_summary("Codex", payload, {"ok": True, "reported": False}, replacement)
    assert "5 小时额度已用完" in line and "恢复" in line
    assert "没换号：超出公平额度说明" in line
    assert "n/a" not in line and "ordinary usage" not in line
