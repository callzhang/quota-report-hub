import sys
import subprocess
import tarfile
import tempfile
import types
import unittest
import warnings
import io
import contextlib
import importlib.util
import os
import time
import base64
import hashlib
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from base64 import urlsafe_b64encode
from pathlib import Path
from unittest import mock
import json


SCRIPT_DIR = Path(__file__).resolve().parent.parent / "skills" / "quota-reporter" / "scripts"
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

import quota_guard  # noqa: E402
import quota_reporters  # noqa: E402
import install_quota_guard  # noqa: E402
import claude_statusline_probe  # noqa: E402
from quota_reporters import (
    CODEX_FREE_PLAN_ERROR,
    build_claude_auth_blob,
    codex_auth_refresh_delta,
    codex_probe_env,
    codex_usage_limit_exhausted,
    codex_usage_limit_reset_from_rate_limits,
    codex_usage_limit_reset_at,
    detect_claude_custom_provider_env,
    discover_claude_executable,
    parse_claude_auth_status_text,
    parse_claude_rate_limit_headers,
    parse_claude_statusline_rate_limits,
    persist_auth_pool_token_upgrade,
    post_auth_pool_entry,
    probe_codex,
    probe_claude,
    read_claude_keychain_credentials,
    run_claude_status,
    summarize_codex_exec_error,
    summarize_claude_stats,
    write_known_auth_state,
)  # noqa: E402

try:
    CLAUDE_CLOUD_PROBE_SPEC = importlib.util.spec_from_file_location(
        "probe_claude_auth_blob",
        REPO_ROOT / "scripts" / "probe_claude_auth_blob.py",
    )
    probe_claude_auth_blob = importlib.util.module_from_spec(CLAUDE_CLOUD_PROBE_SPEC)
    assert CLAUDE_CLOUD_PROBE_SPEC.loader is not None
    CLAUDE_CLOUD_PROBE_SPEC.loader.exec_module(probe_claude_auth_blob)
except ModuleNotFoundError:
    probe_claude_auth_blob = None

# The probe module imports without pexpect (default usage mode shells out instead). Only the plan-B
# TUI tests need the real thing.
CLAUDE_TUI_PROBE_UNAVAILABLE = probe_claude_auth_blob is None or probe_claude_auth_blob.pexpect is None


class ReporterScriptsTest(unittest.TestCase):
    def setUp(self):
        # probe_claude asks the provider whether the installed token may do inference. Tests never
        # reach the network; the ones about that check patch this with the answer they need.
        self.inference_probe_guard = mock.patch.object(
            quota_reporters,
            "probe_claude_inference_access",
            return_value={"checked": True, "status_code": 200, "lacks_inference": False},
        )
        self.inference_probe_guard.start()
        self.addCleanup(self.inference_probe_guard.stop)
        self.codex_restart_binary_guard = mock.patch.object(
            quota_guard,
            "codex_binary_for_app_server_restart",
            return_value=None,
        )
        self.codex_restart_binary_guard.start()
        self.addCleanup(self.codex_restart_binary_guard.stop)
        self.codex_activity_guard = mock.patch.object(
            quota_guard,
            "codex_app_server_activity",
            return_value={"status": "idle", "reason": "fresh_snapshot"},
        )
        self.codex_activity_guard.start()
        self.addCleanup(self.codex_activity_guard.stop)
        self.codex_processes_guard = mock.patch.object(
            quota_guard,
            "guard_codex_app_server_processes",
            return_value=[],
        )
        self.codex_processes_guard.start()
        self.addCleanup(self.codex_processes_guard.stop)
        self.token_usage_state = mock.Mock()
        self.token_usage_state_guard = mock.patch.object(
            quota_guard,
            "TokenUsageState",
            return_value=self.token_usage_state,
            create=True,
        )
        self.token_usage_collector_guard = mock.patch.object(
            quota_guard,
            "collect_and_report_token_usage",
            return_value={
                "ok": True,
                "reported": False,
                "rows": 0,
                "total_tokens": 0,
                "bytes_read": 0,
                "backfill_complete": True,
                "retry": False,
                "warnings": {"files": 0, "parse": 0},
                "elapsed_seconds": 0.0,
            },
            create=True,
        )
        self.token_usage_state_guard.start()
        self.token_usage_collector = self.token_usage_collector_guard.start()
        self.addCleanup(self.token_usage_collector_guard.stop)
        self.addCleanup(self.token_usage_state_guard.stop)

    def test_auth_install_records_exact_switch_boundary_before_write(self):
        events = []
        usage_state = mock.Mock()
        usage_state.prepare_account_switch.side_effect = lambda **kwargs: events.append(
            ("prepare", kwargs)
        ) or 17
        usage_state.finalize_account_switch.side_effect = lambda switch_id, **kwargs: events.append(
            ("finalize", switch_id, kwargs)
        ) or True

        result = quota_guard.install_auth_with_usage_boundary(
            provider="codex",
            from_account_id="old-account",
            to_account_id="new-account",
            usage_state=usage_state,
            write_auth=lambda: events.append(("write",)),
            read_installed_account=lambda: events.append(("read",)) or "new-account",
            now_iso=lambda: "2026-08-18T03:04:05.000Z",
        )

        self.assertEqual(result["switch_id"], 17)
        self.assertEqual([event[0] for event in events], ["prepare", "write", "read", "finalize"])
        self.assertEqual(events[0][1]["prepared_at"], "2026-08-18T03:04:05.000Z")
        self.assertEqual(events[-1][2]["finalized_at"], "2026-08-18T03:04:05.000Z")

    def test_auth_install_does_not_record_same_account_refresh(self):
        usage_state = mock.Mock()

        quota_guard.install_auth_with_usage_boundary(
            provider="claude",
            from_account_id="same-account",
            to_account_id="same-account",
            usage_state=usage_state,
            write_auth=lambda: None,
            read_installed_account=lambda: "same-account",
            now_iso=lambda: "2026-08-18T03:04:05.000Z",
        )

        usage_state.prepare_account_switch.assert_not_called()
        usage_state.finalize_account_switch.assert_not_called()

    def test_auth_install_reconciles_failed_write_from_readback(self):
        now_iso = lambda: "2026-08-18T03:04:05.000Z"
        for observed, expected_method in (("new-account", "finalize_account_switch"), ("old-account", "cancel_account_switch")):
            usage_state = mock.Mock()
            usage_state.prepare_account_switch.return_value = 23

            with self.assertRaisesRegex(RuntimeError, "write failed"):
                quota_guard.install_auth_with_usage_boundary(
                    provider="codex",
                    from_account_id="old-account",
                    to_account_id="new-account",
                    usage_state=usage_state,
                    write_auth=lambda: (_ for _ in ()).throw(RuntimeError("write failed")),
                    read_installed_account=lambda observed=observed: observed,
                    now_iso=now_iso,
                )

            getattr(usage_state, expected_method).assert_called_once()

        usage_state = mock.Mock()
        usage_state.prepare_account_switch.return_value = 29
        with self.assertRaisesRegex(RuntimeError, "write failed"):
            quota_guard.install_auth_with_usage_boundary(
                provider="codex",
                from_account_id="old-account",
                to_account_id="new-account",
                usage_state=usage_state,
                write_auth=lambda: (_ for _ in ()).throw(RuntimeError("write failed")),
                read_installed_account=lambda: "third-account",
                now_iso=now_iso,
            )
        usage_state.finalize_account_switch.assert_not_called()
        usage_state.cancel_account_switch.assert_not_called()

    def test_run_guard_collects_after_replacement_and_app_restart_before_notifications(self):
        args = mock.Mock(
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=False,
            no_restart_codex_app_server=False,
        )
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        events = []
        self.token_usage_collector.side_effect = lambda **kwargs: events.append(
            ("collect", kwargs)
        ) or {
            "ok": True,
            "reported": True,
            "rows": 2,
            "total_tokens": 123,
            "bytes_read": 456,
            "backfill_complete": True,
            "retry": False,
            "warnings": {"files": 0, "parse": 0},
            "elapsed_seconds": 0.01,
        }

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(quota_guard, "load_config", return_value=config))
            stack.enter_context(mock.patch.object(quota_guard, "ensure_scheduler_registration", return_value={"ok": True}))
            stack.enter_context(mock.patch.object(
                quota_guard,
                "current_codex_payload",
                return_value={
                    "account_id": "codex-old",
                    "status": "error",
                    "error": "codex workspace out of credits",
                    "windows": {"5h": None, "1week": None},
                },
            ))
            stack.enter_context(mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None))
            stack.enter_context(mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-current", "status": "ok"}))
            sync_codex = stack.enter_context(mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True}))
            stack.enter_context(mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True}))
            stack.enter_context(mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True}))
            replace_codex = stack.enter_context(mock.patch.object(
                quota_guard,
                "maybe_replace_codex_auth",
                side_effect=lambda *call_args, **call_kwargs: events.append(("replace_codex", call_args)) or {
                    "ok": True,
                    "replaced": True,
                    "from_account_id": "codex-old",
                    "to_account_id": "codex-new",
                },
            ))
            stack.enter_context(mock.patch.object(
                quota_guard,
                "maybe_replace_claude_auth",
                side_effect=lambda *call_args, **call_kwargs: events.append(("replace_claude", call_args)) or {
                    "ok": True,
                    "replaced": False,
                    "reason": "healthy",
                },
            ))
            stack.enter_context(mock.patch.object(
                quota_guard,
                "restart_codex_app_server",
                side_effect=lambda: events.append(("restart",)) or {"ok": True, "restarted": True},
            ))
            stack.enter_context(mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}))
            stack.enter_context(mock.patch.object(quota_guard, "notify_replacement_success", side_effect=lambda *args: events.append(("notify",)) or {"shown": False}))
            stack.enter_context(mock.patch.object(quota_guard, "notify_uploaded_invalidated_auths", return_value={"shown": False}))
            result = quota_guard.run_guard(args)

        event_names = [event[0] for event in events]
        self.assertLess(event_names.index("replace_codex"), event_names.index("restart"))
        self.assertLess(event_names.index("restart"), event_names.index("collect"))
        self.assertLess(event_names.index("collect"), event_names.index("notify"))
        self.assertIs(replace_codex.call_args.args[6], self.token_usage_state)
        # Bundled as the upload's access-token witness; the hub's ingest gate refuses it as quota
        # (tests/upload-codex-handoff-verdict.test.mjs pins that it lands no windows).
        self.assertEqual(sync_codex.call_args.kwargs["quota_payload"]["error"], "codex workspace out of credits")
        self.assertFalse(quota_guard.quota_payload_is_reportable("codex", sync_codex.call_args.kwargs["quota_payload"]))
        collector_args = self.token_usage_collector.call_args.kwargs
        self.assertEqual(collector_args["codex_account_id"], "codex-new")
        self.assertEqual(collector_args["claude_account_id"], "claude-current")
        self.assertIs(collector_args["state"], self.token_usage_state)
        self.token_usage_state.close.assert_called_once()
        self.assertEqual(result["token_usage"]["total_tokens"], 123)

    def test_run_guard_does_not_attribute_failed_claude_probe_to_placeholder_account(self):
        args = mock.Mock(
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=True,
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(quota_guard, "load_config", return_value={}))
            stack.enter_context(mock.patch.object(quota_guard, "ensure_scheduler_registration", return_value={"ok": True}))
            stack.enter_context(mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "codex-a", "status": "ok"}))
            stack.enter_context(mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None))
            stack.enter_context(mock.patch.object(
                quota_guard,
                "probe_claude",
                return_value={"account_id": "claude-auth-unavailable", "status": "error", "error": "claude is logged out"},
            ))
            stack.enter_context(mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False}))
            stack.enter_context(mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False}))
            stack.enter_context(mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}))
            stack.enter_context(mock.patch.object(quota_guard, "maybe_start_usage_repair", return_value={"started": False}))
            quota_guard.run_guard(args)

        collector_args = self.token_usage_collector.call_args.kwargs
        self.assertIsNone(collector_args["claude_account_id"])

    def test_run_guard_keeps_email_verified_claude_identity_during_probe_error(self):
        account_id = quota_guard.effective_usage_account_id(
            {"account_id": "claude-owner@example.com", "email": "owner@example.com", "status": "error"},
            {"replaced": False},
            require_resolved_identity_on_error=True,
        )

        self.assertEqual(account_id, "claude-owner@example.com")

    def test_run_guard_isolates_token_usage_failure(self):
        self.token_usage_collector.side_effect = RuntimeError("collector exploded")
        args = mock.Mock(
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=True,
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(quota_guard, "load_config", return_value={}))
            stack.enter_context(mock.patch.object(quota_guard, "ensure_scheduler_registration", return_value={"ok": True}))
            stack.enter_context(mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "codex-a", "status": "ok"}))
            stack.enter_context(mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None))
            stack.enter_context(mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}))
            stack.enter_context(mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False}))
            stack.enter_context(mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False}))
            stack.enter_context(mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}))
            result = quota_guard.run_guard(args)

        self.assertTrue(result["ok"])
        self.assertEqual(result["errors"]["token_usage"]["reason"], "token_usage_collection_failed")
        self.assertEqual(result["replacement"]["codex"]["replaced"], False)

    def test_all_auth_install_paths_use_usage_boundaries(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        low_quota = {
            "account_id": "old-account",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 1}, "1week": {"remaining_percent": 1}},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            codex_blob = json.dumps({"tokens": {"account_id": "new-codex"}})
            claude_blob = json.dumps({
                "schema": "claude_credentials_v1",
                "account_id": "new-claude",
                "credentials": {"claudeAiOauth": {"accessToken": "new-token"}},
            })
            scenarios = (
                ("codex", "replacement", {"replacement": {"account_id": "new-codex", "auth_json": codex_blob}}),
                ("codex", "repair", {"replacement": None, "repair_auth": {"account_id": "new-codex", "auth_json": codex_blob}}),
                ("claude", "replacement", {"replacement": {"account_id": "new-claude", "auth_json": claude_blob}}),
                ("claude", "repair", {"replacement": None, "repair_auth": {"account_id": "new-claude", "auth_json": claude_blob}}),
            )
            for provider, path_kind, fetched in scenarios:
                with self.subTest(provider=provider, path=path_kind):
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.object(quota_guard, "fetch_best_auth", return_value=fetched))
                        stack.enter_context(mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None))
                        boundary = stack.enter_context(mock.patch.object(
                            quota_guard,
                            "install_auth_with_usage_boundary",
                            return_value={"switch_id": 1, "switched": True},
                        ))
                        stack.enter_context(mock.patch.object(
                            quota_guard,
                            "auth_metadata",
                            return_value={"digest": "d", "account_id": "new-codex", "auth_last_refresh": None},
                        ))
                        stack.enter_context(mock.patch.object(
                            quota_guard,
                            "claude_auth_blob_metadata",
                            return_value={"digest": "d", "account_id": "new-claude", "auth_last_refresh": None},
                        ))
                        stack.enter_context(mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "d"}))
                        if provider == "codex":
                            result = quota_guard.maybe_replace_codex_auth(
                                config,
                                low_quota,
                                base / f"{path_kind}-auth.json",
                                base / "known.json",
                                20.0,
                                5.0,
                                self.token_usage_state,
                            )
                        else:
                            result = quota_guard.maybe_replace_claude_auth(
                                config,
                                low_quota,
                                base / f"{path_kind}-claude",
                                base / "known.json",
                                20.0,
                                5.0,
                                self.token_usage_state,
                            )

                    if provider == "codex" and path_kind == "repair":
                        self.assertFalse(result["replaced"])
                        self.assertTrue(result["repair_installed"])
                    else:
                        self.assertTrue(result["replaced"])
                    boundary.assert_called_once()
                    self.assertEqual(boundary.call_args.kwargs["provider"], provider)
                    self.assertIs(boundary.call_args.kwargs["usage_state"], self.token_usage_state)

    def test_codex_auth_refresh_delta_requires_same_account(self):
        delta = codex_auth_refresh_delta(
            {"account_id": "acct-1", "auth_last_refresh": "2026-04-22T00:00:00Z", "digest": "a"},
            {"account_id": "acct-2", "auth_last_refresh": "2026-04-22T01:00:00Z", "digest": "b"},
        )

        self.assertFalse(delta["same_account"])
        self.assertTrue(delta["account_changed"])
        self.assertFalse(delta["refreshed"])

    def test_probe_codex_can_capture_same_account_refresh_from_temp_auth(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            payload = {
                "last_refresh": "2026-04-22T00:00:00Z",
                "tokens": {
                    "account_id": "acct-1",
                    "access_token": "access",
                    "refresh_token": "refresh",
                    "id_token": self._jwt(
                        {
                            "email": "a@example.com",
                            "name": "A",
                            "https://api.openai.com/auth": {"chatgpt_plan_type": "prolite"},
                        }
                    ),
                },
            }
            auth_path.write_text(json.dumps(payload), encoding="utf-8")

            def fake_run(args, env=None, capture_output=None, text=None, check=None, **kwargs):
                temp_auth_path = Path(env["CODEX_HOME"]) / "auth.json"
                refreshed = json.loads(temp_auth_path.read_text(encoding="utf-8"))
                refreshed["last_refresh"] = "2026-04-22T01:00:00Z"
                refreshed["tokens"]["refresh_token"] = "refresh-2"
                temp_auth_path.write_text(json.dumps(refreshed), encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch("quota_reporters.subprocess.run", side_effect=fake_run):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 272000},
                            "rate_limits": {
                                "plan_type": "prolite",
                                "primary": {"used_percent": 5, "window_minutes": 300},
                                "secondary": {"used_percent": 10, "window_minutes": 10080},
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path, capture_refreshed_auth=True)

        self.assertTrue(report["refresh_capture"]["delta"]["refreshed"])
        self.assertEqual(
            report["refresh_capture"]["refreshed_metadata"]["auth_last_refresh"],
            "2026-04-22T01:00:00Z",
        )
        self.assertIn("\"refresh_token\": \"refresh-2\"", report["refresh_capture"]["refreshed_auth_json"])

    def test_persist_auth_pool_token_upgrade_updates_local_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "quota-reporter.json"
            config_path.write_text(
                json.dumps(
                    {
                        "auth_pool_url": "https://quota-report-hub.vercel.app",
                        "auth_pool_user_email": "old@stardust.ai",
                        "auth_pool_user_token": "old-token",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.CONFIG_PATH", config_path):
                result = persist_auth_pool_token_upgrade(
                    {
                        "auth_pool_user_token": "new-token",
                        "token_upgrade": {
                            "email": "derek@stardust.ai",
                            "reason": "legacy_token_upgraded",
                        },
                    }
                )

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["updated"])
            self.assertEqual(saved["auth_pool_user_token"], "new-token")
            self.assertEqual(saved["auth_pool_user_email"], "derek@stardust.ai")

    def test_read_auth_pool_response_redacts_token_after_persisting_upgrade(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "quota-reporter.json"
            config_path.write_text(
                json.dumps(
                    {
                        "auth_pool_url": "https://quota-report-hub.vercel.app",
                        "auth_pool_user_email": "old@stardust.ai",
                        "auth_pool_user_token": "old-token",
                    }
                ),
                encoding="utf-8",
            )
            response = io.BytesIO(
                json.dumps(
                    {
                        "ok": True,
                        "auth_pool_user_token": "new-token",
                        "token_upgrade": {
                            "email": "derek@stardust.ai",
                            "reason": "signed_token_reissued",
                        },
                    }
                ).encode("utf-8")
            )

            with mock.patch("quota_reporters.CONFIG_PATH", config_path):
                payload = quota_reporters.read_auth_pool_response(response)

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["auth_pool_user_token"], "new-token")
            self.assertNotIn("auth_pool_user_token", payload)
            self.assertEqual(payload["local_token_upgrade"]["reason"], "signed_token_reissued")

    def test_auth_pool_token_invalidated_requests_email_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "quota-reporter.json"
            state_path = Path(temp_dir) / "token-invalidated-email.json"
            config_path.write_text(
                json.dumps(
                    {
                        "auth_pool_url": "https://quota-report-hub.vercel.app",
                        "auth_pool_user_email": "derek@stardust.ai",
                        "auth_pool_user_token": "expired-token",
                    }
                ),
                encoding="utf-8",
            )
            error = urllib.error.HTTPError(
                "https://quota-report-hub.vercel.app/api/status",
                401,
                "Unauthorized",
                {},
                io.BytesIO(
                    b'{"ok":false,"error":"token_invalidated","reason":"token_invalidated","message":"Token invalid or expired"}'
                ),
            )

            with mock.patch("quota_reporters.CONFIG_PATH", config_path):
                with mock.patch("quota_reporters.TOKEN_INVALIDATED_EMAIL_STATE_PATH", state_path):
                    with mock.patch.object(
                        quota_reporters,
                        "request_auth_pool_token",
                        return_value={"ok": True, "email": "derek@stardust.ai"},
                    ) as request_token:
                        first = quota_reporters.read_auth_pool_http_error(
                            error,
                            auth_pool_url="https://quota-report-hub.vercel.app",
                            auth_pool_user_token="expired-token",
                        )
                        second_error = urllib.error.HTTPError(
                            "https://quota-report-hub.vercel.app/api/status",
                            401,
                            "Unauthorized",
                            {},
                            io.BytesIO(
                                b'{"ok":false,"error":"token_invalidated","reason":"token_invalidated","message":"Token invalid or expired"}'
                            ),
                        )
                        second = quota_reporters.read_auth_pool_http_error(
                            second_error,
                            auth_pool_url="https://quota-report-hub.vercel.app",
                            auth_pool_user_token="expired-token",
                        )

            request_token.assert_called_once_with("https://quota-report-hub.vercel.app", "derek@stardust.ai")
            self.assertTrue(first["token_reissue_email"]["requested"])
            self.assertFalse(second["token_reissue_email"]["requested"])
            self.assertEqual(second["token_reissue_email"]["reason"], "already_requested")

    def test_probe_codex_uses_stable_cache_root_instead_of_tmp(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "prolite"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )
            seen = {}

            def fake_run(args, env=None, capture_output=None, text=None, check=None, **kwargs):
                seen["code_home"] = env["CODEX_HOME"]
                seen["workdir"] = args[args.index("-C") + 1]
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch("quota_reporters.subprocess.run", side_effect=fake_run):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 272000},
                            "rate_limits": {
                                "plan_type": "prolite",
                                "primary": {"used_percent": 5, "window_minutes": 300},
                                "secondary": {"used_percent": 10, "window_minutes": 10080},
                            },
                        }
                    },
                ):
                    probe_codex(auth_path)

        self.assertNotIn("/tmp/", seen["code_home"])
        self.assertTrue(seen["workdir"].endswith("/workspace"))

    def test_probe_codex_uses_common_cli_candidate_when_path_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            fake_codex = base / "bin" / "codex"
            fake_codex.parent.mkdir(parents=True)
            fake_codex.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_codex.chmod(0o755)
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt({"email": "a@example.com"}),
                        },
                    }
                ),
                encoding="utf-8",
            )
            seen = {}

            def fake_run(args, env=None, capture_output=None, text=None, check=None, **kwargs):
                seen["args"] = args
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch("quota_reporters.common_cli_binary_candidates", return_value=[fake_codex]):
                with mock.patch("quota_reporters.shutil.which", return_value=None):
                    with mock.patch("quota_reporters.codex_probe_temp_root", return_value=base):
                        with mock.patch("quota_reporters.subprocess.run", side_effect=fake_run):
                            with mock.patch(
                                "quota_reporters.latest_token_count_event",
                                return_value={
                                    "payload": {
                                        "info": {"model_context_window": 272000},
                                        "rate_limits": {
                                            "plan_type": "prolite",
                                            "primary": {"used_percent": 5, "window_minutes": 300},
                                            "secondary": {"used_percent": 10, "window_minutes": 10080},
                                        },
                                    }
                                },
                            ):
                                probe_codex(auth_path)

        self.assertEqual(seen["args"][0], str(fake_codex))

    def test_probe_codex_reports_missing_binary_cleanly(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt({"email": "a@example.com"}),
                        },
                    }
                ),
                encoding="utf-8",
            )
            payload = probe_codex(auth_path, codex_bin="/definitely/missing/codex")

        self.assertEqual(payload["account_id"], "codex-missing-binary")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "codex command not found")
        self.assertIsNone(payload["windows"]["5h"])
        self.assertIsNone(payload["windows"]["1week"])

    def test_discover_claude_finds_the_cli_the_desktop_app_downloads_newest_version_first(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            root = base / "claude-code"
            for version in ("2.1.99", "2.1.304"):
                binary = root / version / "abc123" / "claude.app" / "Contents" / "MacOS" / "claude"
                binary.parent.mkdir(parents=True)
                binary.write_text("#!/bin/sh\n", encoding="utf-8")

            with mock.patch.object(quota_reporters, "COMMON_CLI_DIRS", (base / "empty",)):
                with mock.patch.object(quota_reporters, "CLAUDE_DESKTOP_CLI_ROOT", root):
                    with mock.patch("quota_reporters.shutil.which", return_value=None):
                        found = quota_reporters.discover_claude_executable()

        # 2.1.99 sorts after 2.1.304 as text; the version must be compared as numbers.
        self.assertEqual(found, str(root / "2.1.304" / "abc123" / "claude.app" / "Contents" / "MacOS" / "claude"))

    def _codex_probe_auth(self, temp_dir: str) -> Path:
        auth_path = Path(temp_dir) / "auth.json"
        auth_path.write_text(
            json.dumps(
                {
                    "last_refresh": "2026-04-22T00:00:00Z",
                    "tokens": {
                        "account_id": "acct-1",
                        "access_token": "access",
                        "refresh_token": "refresh",
                        "id_token": self._jwt({"email": "a@example.com"}),
                    },
                }
            ),
            encoding="utf-8",
        )
        return auth_path

    def test_probe_codex_closes_stdin_and_caps_the_exec(self):
        # Regression for 2026-09-09: `codex exec` waits for stdin to close before it starts, so with
        # an inherited stdin that never hits EOF (an agent, a pipeline) and no cap the probe sat for
        # 2h35m. Under launchd stdin is /dev/null, which is why the scheduled runs never showed it.
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = self._codex_probe_auth(temp_dir)
            seen = {}

            def fake_run(args, **kwargs):
                seen.update(kwargs)
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch("quota_reporters.subprocess.run", side_effect=fake_run):
                with mock.patch("quota_reporters.latest_token_count_event", return_value=None):
                    probe_codex(auth_path, codex_bin=sys.executable)

        self.assertIs(seen.get("stdin"), subprocess.DEVNULL)
        self.assertEqual(seen.get("timeout"), quota_reporters.CODEX_EXEC_TIMEOUT_SECONDS)

    def test_probe_codex_reports_a_stalled_exec_as_an_error_reading(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = self._codex_probe_auth(temp_dir)
            homes = []

            def fake_run(args, env=None, **kwargs):
                homes.append(Path(env["CODEX_HOME"]))
                raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))

            with mock.patch("quota_reporters.subprocess.run", side_effect=fake_run):
                payload = probe_codex(auth_path, codex_bin=sys.executable)

        self.assertEqual(payload["status"], "error")
        self.assertEqual(
            payload["error"], f"codex exec timed out after {quota_reporters.CODEX_EXEC_TIMEOUT_SECONDS}s"
        )
        self.assertIsNone(payload["windows"]["5h"])
        self.assertIsNone(payload["windows"]["1week"])
        # The stall must not leak the throwaway CODEX_HOME either.
        self.assertFalse(homes[0].exists())

    def test_probe_codex_sweeps_stale_homes_but_not_a_live_one(self):
        # Regression for the 88 leaked homes of 2026-06..07: a guard killed mid-probe (launchd SIGTERM on
        # reinstall or logout) never reaches the `finally` that removes its CODEX_HOME, so the copied
        # auth.json stayed behind for months. Each probe now sweeps homes older than a live probe can be.
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = self._codex_probe_auth(temp_dir)
            stale = base / "quota-report-dead"
            stale.mkdir()
            (stale / "auth.json").write_text("{}", encoding="utf-8")
            old = time.time() - quota_reporters.STALE_PROBE_HOME_SECONDS - 60
            os.utime(stale, (old, old))
            live = base / "quota-report-live"
            live.mkdir()
            (live / "auth.json").write_text("{}", encoding="utf-8")
            unrelated = base / "something-else"
            unrelated.mkdir()
            os.utime(unrelated, (old, old))

            with mock.patch("quota_reporters.codex_probe_temp_root", return_value=base):
                with mock.patch(
                    "quota_reporters.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
                ):
                    with mock.patch("quota_reporters.latest_token_count_event", return_value=None):
                        probe_codex(auth_path, codex_bin=sys.executable)

            self.assertFalse(stale.exists(), "a home older than any live probe must be swept")
            self.assertTrue(live.exists(), "a home a live probe may still be using must be left alone")
            self.assertTrue(unrelated.exists(), "only probe homes are swept")
            # And the probe's own home is gone with it, as before.
            self.assertEqual([p.name for p in base.glob("quota-report-*")], ["quota-report-live"])

    def test_codex_probe_env_strips_provider_auth_overrides(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            codex_home = Path(temp_dir) / "codex-home"
            with mock.patch.dict(
                "os.environ",
                {
                    "PATH": "/usr/bin",
                    "OPENAI_API_KEY": "sk-wrong",
                    "OPENAI_BASE_URL": "https://wrong.example",
                    "CODEX_ACCESS_TOKEN": "wrong-token",
                    "ANTHROPIC_API_KEY": "anthropic-wrong",
                },
                clear=True,
            ):
                env = codex_probe_env(codex_home)

        self.assertTrue(env["PATH"].startswith("/usr/bin"))
        self.assertIn("/opt/homebrew/bin", env["PATH"])
        self.assertIn("/usr/local/bin", env["PATH"])
        self.assertEqual(env["CODEX_HOME"], str(codex_home))
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("OPENAI_BASE_URL", env)
        self.assertNotIn("CODEX_ACCESS_TOKEN", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_probe_codex_ignores_user_config_and_rules(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "prolite"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )
            seen = {}

            def fake_run(args, env=None, capture_output=None, text=None, check=None, **kwargs):
                seen["args"] = args
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch("quota_reporters.subprocess.run", side_effect=fake_run):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 272000},
                            "rate_limits": {
                                "plan_type": "prolite",
                                "primary": {"used_percent": 5, "window_minutes": 300},
                                "secondary": {"used_percent": 10, "window_minutes": 10080},
                            },
                        }
                    },
                ):
                    probe_codex(auth_path)

        self.assertIn("--ignore-user-config", seen["args"])
        self.assertIn("--ignore-rules", seen["args"])

    def test_probe_codex_maps_available_window_by_duration_when_secondary_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "pro"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 258400},
                            "rate_limits": {
                                "plan_type": "pro",
                                "primary": {"used_percent": 30, "window_minutes": 10080, "resets_in_seconds": 3600},
                                "secondary": None,
                                "credits": {"has_credits": False, "balance": "0", "unlimited": False},
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "ok")
        self.assertIsNone(report.get("error"))
        self.assertIsNone(report["windows"]["5h"])
        self.assertEqual(report["windows"]["1week"]["remaining_percent"], 70.0)
        self.assertEqual(report["windows"]["1week"]["reset_in_seconds"], 3600)

    def test_access_token_fingerprint_matches_the_hub_over_both_blob_shapes(self):
        # The hub names a token by sha256 of the token itself (lib/fetch-best.js
        # accessTokenFingerprint). If the two sides ever disagree about which field to hash, every
        # report resolves to "a token the pool never held" and attribution silently stops working.
        codex_blob = {"tokens": {"access_token": "CODEX_AT", "refresh_token": "r"}}
        claude_blob = {"claudeAiOauth": {"accessToken": "CLAUDE_AT", "refreshToken": "r"}}
        self.assertEqual(
            quota_reporters.access_token_fingerprint(codex_blob, "codex"),
            hashlib.sha256(b"CODEX_AT").hexdigest(),
        )
        self.assertEqual(
            quota_reporters.access_token_fingerprint(claude_blob, "claude"),
            hashlib.sha256(b"CLAUDE_AT").hexdigest(),
        )
        # A blob read with the other source's key path has no token, not a wrong one.
        self.assertIsNone(quota_reporters.access_token_fingerprint(codex_blob, "claude"))
        self.assertIsNone(quota_reporters.access_token_fingerprint(claude_blob, "codex"))
        self.assertIsNone(quota_reporters.access_token_fingerprint(None, "codex"))

    def test_probe_codex_reports_which_token_and_which_meter_produced_the_numbers(self):
        # Before this, a codex report asserted "I am account X, X is N% used" and carried nothing
        # the hub could check it against: no token fingerprint (so attributeByToken never ran for
        # codex) and no meter identity (so "same credential, two different readings" was
        # undiagnosable). Both are read from data already in hand.
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-09-04T13:50:35.460Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "POOLED_AT",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "pro"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 258400},
                            "rate_limits": {
                                "limit_id": "codex",
                                "limit_name": None,
                                "individual_limit": None,
                                "plan_type": "pro",
                                "primary": {"used_percent": 32, "window_minutes": 10080, "resets_in_seconds": 214971},
                                "secondary": None,
                                "credits": {"has_credits": False, "balance": "0", "unlimited": False},
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["access_token_fingerprint"], hashlib.sha256(b"POOLED_AT").hexdigest())
        self.assertEqual(
            report["usage_summary"]["meter"],
            {"limit_id": "codex", "limit_name": None, "individual_limit": None},
        )

    def test_probe_codex_refuses_to_report_another_buckets_numbers_as_plan_quota(self):
        # Codex meters several buckets from one request and the CLI writes only one of them into the
        # rollout. A premium model's bucket is barely consumed (ceshi's usage screen: plan 36% left,
        # GPT-5.3-Codex-Spark 99% left), so accepting it as plan quota does not merely add noise --
        # it advertises a nearly-spent account as full and gets it handed out. The reading is still
        # reported, with no windows, so the observation survives without being usable as quota.
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-09-07T21:40:45.007Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "POOLED_AT",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "algorithm@stardust.ai",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "pro"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 258400},
                            "rate_limits": {
                                "limit_id": "codex_bengalfox",
                                "limit_name": "GPT-5.3-Codex-Spark",
                                "individual_limit": None,
                                "plan_type": "pro",
                                "primary": {"used_percent": 0, "window_minutes": 300, "resets_in_seconds": 18000},
                                "secondary": {"used_percent": 1, "window_minutes": 10080, "resets_in_seconds": 604800},
                                "credits": {"has_credits": False, "balance": "0", "unlimited": False},
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "ok", "another bucket is not a probe failure")
        self.assertIsNone(report.get("error"))
        self.assertIsNone(report["windows"]["5h"])
        self.assertIsNone(report["windows"]["1week"], "1% used on Spark must not read as 99% of plan quota left")
        self.assertEqual(report["usage_summary"]["meter"]["limit_id"], "codex_bengalfox")
        self.assertEqual(report["usage_summary"]["meter"]["limit_name"], "GPT-5.3-Codex-Spark")

    def test_codex_meter_is_plan_quota_only_for_the_plan_bucket(self):
        self.assertTrue(quota_reporters.codex_meter_is_plan_quota(None), "pre-limit_id responses")
        self.assertTrue(quota_reporters.codex_meter_is_plan_quota({"limit_id": None}))
        self.assertTrue(quota_reporters.codex_meter_is_plan_quota({"limit_id": "codex"}))
        self.assertFalse(quota_reporters.codex_meter_is_plan_quota({"limit_id": "codex_bengalfox"}))
        # `premium` is the tier named on a 429, not a bucket. It reaches the probe with no windows
        # either way, so classifying it here as "not plan quota" costs nothing and the exhaustion
        # path that reads the 429 text is untouched.
        self.assertFalse(quota_reporters.codex_meter_is_plan_quota({"limit_id": "premium"}))

    def test_probe_codex_reports_usage_limit_as_exhausted_until(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "prolite"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr=(
                    "ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage "
                    "or try again at Apr 28th, 2026 7:19 PM."
                ),
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": None,
                            "rate_limits": {
                                "plan_type": None,
                                "primary": None,
                                "secondary": None,
                                "credits": {
                                    "has_credits": False,
                                    "unlimited": False,
                                    "balance": "0",
                                },
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "ok")
        self.assertIsNone(report["error"])
        self.assertIsNone(report["windows"]["5h"])
        self.assertIsNone(report["windows"]["1week"])
        self.assertIsNotNone(report["exhausted_until"])
        self.assertEqual(report["exhausted_until"], report["usage_summary"]["next_retry_at"])
        self.assertEqual(report["usage_summary"]["credits"]["balance"], "0")
        # Can't pin a literal here: codex_usage_limit_reset_at localizes "Apr 28th, 2026 7:19 PM"
        # against the machine's local timezone (datetime.now().astimezone().tzinfo) before
        # converting to UTC, so the exact instant shifts with the runner's TZ (e.g. local ->
        # 2026-04-29T02:19:00Z, but Asia/Tokyo -> 2026-04-28T10:19:00Z, verified directly).
        self.assertTrue(report["exhausted_until"].endswith("Z"))

    def test_probe_codex_does_not_create_zero_windows_without_reset_time(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "prolite"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr="ERROR: You've hit your usage limit.",
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": None,
                            "rate_limits": {
                                "plan_type": None,
                                "primary": None,
                                "secondary": None,
                                "credits": {
                                    "has_credits": False,
                                    "unlimited": False,
                                    "balance": "0",
                                },
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "error")
        self.assertEqual(report["error"], "codex usage limit reached but reset time was not found")
        self.assertIsNone(report["windows"]["5h"])
        self.assertIsNone(report["windows"]["1week"])
        self.assertIsNone(report["usage_summary"]["next_retry_at"])
        self.assertIsNone(report.get("exhausted_until"))

    def test_probe_codex_reports_structured_reset_as_exhausted_until(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr="ERROR: You've hit your usage limit.",
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 272000},
                            "rate_limits": {
                                "plan_type": "team",
                                "primary": {
                                    "used_percent": 100,
                                    "window_minutes": 300,
                                    "resets_in_seconds": 900,
                                },
                                "secondary": None,
                                "credits": {"has_credits": False, "unlimited": False, "balance": None},
                                "rate_limit_reached_type": "primary",
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "ok")
        # Unlike the other exhaustion tests, this fixture's primary block carries a genuine
        # used_percent measurement, so the 5h window is real (not fabricated) and must survive;
        # only the unmeasured 1week window collapses to None.
        self.assertIsNotNone(report["windows"]["5h"])
        self.assertEqual(report["windows"]["5h"]["remaining_percent"], 0.0)
        self.assertIsNone(report["windows"]["1week"])
        self.assertIsNotNone(report["exhausted_until"])
        self.assertEqual(report["exhausted_until"], report["usage_summary"]["next_retry_at"])

    def test_probe_codex_reports_rate_limited_exhaustion_as_exhausted_until(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr="Error: rate limited. Please try again later.",
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 272000},
                            "rate_limits": {
                                "plan_type": "team",
                                "primary": {
                                    "remaining_percent": 0,
                                    "window_minutes": 300,
                                    "resets_at": "2026-04-22T16:30:00Z",
                                },
                                "secondary": None,
                                "credits": {"has_credits": False, "unlimited": False, "balance": None},
                                "rate_limit_reached_type": "rate_limited",
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "ok")
        self.assertIsNone(report["windows"]["5h"])
        self.assertIsNone(report["windows"]["1week"])
        self.assertEqual(report["exhausted_until"], "2026-04-22T16:30:00Z")
        self.assertEqual(report["usage_summary"]["rate_limit_reached_type"], "rate_limited")
        self.assertEqual(report["usage_summary"]["next_retry_at"], "2026-04-22T16:30:00Z")

    def test_probe_codex_does_not_map_transient_rate_limited_to_zero_remaining_windows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr="Error: rate limited. Please try again later.",
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 272000},
                            "rate_limits": {
                                "plan_type": "team",
                                "primary": {
                                    "remaining_percent": 23,
                                    "window_minutes": 300,
                                    "resets_at": "2026-04-22T16:30:00Z",
                                },
                                "secondary": None,
                                "credits": {"has_credits": False, "unlimited": False, "balance": None},
                                "rate_limit_reached_type": "rate_limited",
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "error")
        self.assertEqual(report["error"], "codex rate limited but quota exhaustion was not confirmed")
        self.assertIsNone(report["windows"]["5h"])
        self.assertIsNone(report["windows"]["1week"])

    def test_probe_codex_reports_partial_missing_window_usage_limit_as_exhausted_until(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "a@example.com",
                                    "name": "A",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "prolite"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr="ERROR: You've hit your usage limit, or try again at 4:26 PM.",
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": {"model_context_window": 272000},
                            "rate_limits": {
                                "plan_type": None,
                                "primary": {"used_percent": 100, "window_minutes": 300},
                                "secondary": None,
                                "credits": {
                                    "has_credits": False,
                                    "unlimited": False,
                                    "balance": None,
                                },
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "ok")
        self.assertIsNone(report["error"])
        # Same as the structured-reset case: primary carries a genuine used_percent measurement,
        # so the 5h window is real even though it lacks its own reset time; 1week stays None.
        self.assertIsNotNone(report["windows"]["5h"])
        self.assertEqual(report["windows"]["5h"]["remaining_percent"], 0.0)
        self.assertIsNone(report["windows"]["1week"])
        self.assertIsNotNone(report["exhausted_until"])
        self.assertEqual(report["exhausted_until"], report["usage_summary"]["next_retry_at"])

    def test_probe_codex_does_not_treat_creditless_team_account_as_zero_remaining_without_usage_limit_signal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "team@example.com",
                                    "name": "Team User",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr="Visit https://chatgpt.com/codex/settings/usage for up-to-date information.",
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": None,
                            "rate_limits": {
                                "plan_type": "team",
                                "primary": None,
                                "secondary": None,
                                "credits": {
                                    "has_credits": False,
                                    "unlimited": False,
                                    "balance": None,
                                },
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "error")
        self.assertEqual(report["error"], "codex returned no quota window of a duration this hub models")
        self.assertIsNone(report["windows"]["5h"])
        self.assertIsNone(report["windows"]["1week"])

    def test_probe_codex_names_which_step_of_the_quota_read_failed(self):
        # One message for three different failures is undiagnosable by construction: it says a probe
        # failed without saying where. starbench@stardust.ai reported it six times on 2026-09-07/08
        # and nothing in the row could distinguish "codex sent no rate limits" from "codex sent a
        # window of a duration this hub does not model". The third case now also carries the shapes
        # it saw, which is the only one whose answer was in data already being discarded.
        def probe_with(rate_limits, info={"model_context_window": 258400}):
            with tempfile.TemporaryDirectory() as temp_dir:
                auth_path = Path(temp_dir) / "auth.json"
                auth_path.write_text(json.dumps({
                    "last_refresh": "2026-09-08T00:00:00Z",
                    "tokens": {"account_id": "acct-1", "access_token": "a", "refresh_token": "r",
                               "id_token": self._jwt({"email": "starbench@stardust.ai", "name": "S",
                                                      "https://api.openai.com/auth": {"chatgpt_plan_type": "pro"}})},
                }), encoding="utf-8")
                with mock.patch("quota_reporters.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
                    with mock.patch("quota_reporters.latest_token_count_event",
                                    return_value={"payload": {"info": info, "rate_limits": rate_limits}}):
                        return probe_codex(auth_path)

        no_limits = probe_with(None)
        self.assertEqual(no_limits["error"], "codex returned no rate limits")
        self.assertIsNone(no_limits["usage_summary"]["observed_windows"])

        # The bug this diagnostic found: `info` carries the context window and token counts, nothing
        # about quota, and gating on it discarded complete correct windows. Measured on
        # starbench@stardust.ai 2026-09-08T09:57:45Z — codex returned a full weekly window on the
        # plan bucket and the probe reported an error with no windows, six times in a night.
        no_info = probe_with({"limit_id": "codex", "plan_type": "pro",
                              "primary": {"used_percent": 0, "window_minutes": 10080, "resets_in_seconds": 604800}},
                             info=None)
        self.assertEqual(no_info["status"], "ok", "a missing info must not fail a good quota read")
        self.assertIsNone(no_info.get("error"))
        self.assertEqual(no_info["windows"]["1week"]["used_percent"], 0)
        self.assertIsNone(no_info["model_context_window"], "unknown, not fatal")

        # The case that matters: a real response whose window this hub cannot place. Without the
        # shapes there is no way to learn which duration codex actually sent.
        odd_window = probe_with({"limit_id": "codex", "plan_type": "pro",
                                 "primary": {"used_percent": 12, "window_minutes": 1440, "resets_in_seconds": 3600},
                                 "secondary": None})
        self.assertEqual(odd_window["error"], "codex returned no quota window of a duration this hub models")
        self.assertEqual(odd_window["usage_summary"]["observed_windows"],
                         [{"slot": "primary", "window_minutes": 1440, "used_percent": 12}])
        self.assertEqual(odd_window["usage_summary"]["meter"]["limit_id"], "codex")

    def test_probe_codex_names_a_lapsed_plan_when_the_only_window_cannot_be_placed(self):
        # shawn.hou@preseen.ai, measured 2026-10-24T18:21Z: the credential still claimed Pro, but
        # codex answered `plan_type: free` with a single 43200-minute (30-day) window at 100% and no
        # 5h/week pair. The probe reported the generic "no quota window" error with no plan, so the
        # guard saw an unexplained failure, never rotated, and fourteen runs in a row toasted the
        # owner. A Free reading alone is NOT enough (a lone upstream "free" has evicted a working
        # Pro account before, SYSTEM_DESIGN §6), so it only counts when the reading is also unusable.
        def probe_with(rate_limits):
            with tempfile.TemporaryDirectory() as temp_dir:
                auth_path = Path(temp_dir) / "auth.json"
                auth_path.write_text(json.dumps({
                    "last_refresh": "2026-10-24T00:00:00Z",
                    "tokens": {"account_id": "acct-1", "access_token": "a", "refresh_token": "r",
                               "id_token": self._jwt({"email": "shawn@example.com", "name": "S",
                                                      "https://api.openai.com/auth": {"chatgpt_plan_type": "pro"}})},
                }), encoding="utf-8")
                with mock.patch("quota_reporters.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
                    with mock.patch("quota_reporters.latest_token_count_event",
                                    return_value={"payload": {"info": None, "rate_limits": rate_limits}}):
                        return probe_codex(auth_path)

        lapsed = probe_with({"limit_id": "codex", "plan_type": "free",
                             "primary": {"used_percent": 100.0, "window_minutes": 43200, "resets_at": 1795444552},
                             "secondary": None})
        self.assertEqual(lapsed["status"], "error")
        self.assertEqual(lapsed["error"], CODEX_FREE_PLAN_ERROR)
        self.assertEqual(lapsed["plan_name"], "Free")
        self.assertEqual(lapsed["usage_summary"]["observed_windows"],
                         [{"slot": "primary", "window_minutes": 43200, "used_percent": 100.0}])

        # A Free label on a reading the hub CAN place is still just a quota reading.
        placeable = probe_with({"limit_id": "codex", "plan_type": "free",
                                "primary": {"used_percent": 3, "window_minutes": 10080, "resets_in_seconds": 3600},
                                "secondary": None})
        self.assertEqual(placeable["status"], "ok")
        self.assertIsNone(placeable.get("error"))

    def test_probe_codex_reports_workspace_out_of_credits_without_fabricating_quota_windows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-22T00:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "id_token": self._jwt(
                                {
                                    "email": "team@example.com",
                                    "name": "Team User",
                                    "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                                }
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )

            completed = mock.Mock(
                returncode=1,
                stdout="",
                stderr=(
                    "ERROR: Your workspace is out of credits. "
                    "Ask your workspace owner to refill in order to continue."
                ),
            )
            with mock.patch("quota_reporters.subprocess.run", return_value=completed):
                with mock.patch(
                    "quota_reporters.latest_token_count_event",
                    return_value={
                        "payload": {
                            "info": None,
                            "rate_limits": {
                                "limit_id": "premium",
                                "limit_name": None,
                                "primary": None,
                                "secondary": None,
                                "credits": {
                                    "has_credits": False,
                                    "unlimited": False,
                                    "balance": None,
                                },
                                "individual_limit": None,
                                "plan_type": None,
                                "rate_limit_reached_type": None,
                            },
                        }
                    },
                ):
                    report = probe_codex(auth_path)

        self.assertEqual(report["status"], "error")
        self.assertEqual(report["error"], "codex workspace out of credits")
        self.assertIsNone(report["windows"]["5h"])
        self.assertIsNone(report["windows"]["1week"])
        self.assertFalse(report["usage_summary"]["credits"]["has_credits"])

    def test_codex_usage_limit_reset_at_parses_time_only_cli_message(self):
        reset_at, reset_in_seconds = codex_usage_limit_reset_at(
            "ERROR: You've hit your usage limit, or try again at 4:26 PM.",
            "",
            now=datetime.now(timezone.utc),
        )

        self.assertIsNotNone(reset_at)
        self.assertIsInstance(reset_in_seconds, int)
        self.assertGreater(reset_in_seconds, 0)
        self.assertLessEqual(reset_in_seconds, 24 * 60 * 60)

    def test_codex_usage_limit_reset_from_rate_limits_uses_top_level_next_retry_at(self):
        now = datetime(2026, 4, 22, 15, 0, tzinfo=timezone.utc)

        reset_at, reset_in_seconds = codex_usage_limit_reset_from_rate_limits(
            {"next_retry_at": "2026-04-22T16:30:00Z"},
            now,
        )

        self.assertEqual(reset_at, "2026-04-22T16:30:00Z")
        self.assertEqual(reset_in_seconds, 5400)

    def test_codex_usage_limit_exhausted_uses_structured_window_values(self):
        self.assertTrue(codex_usage_limit_exhausted({"primary": {"remaining_percent": 0}}, "", ""))
        self.assertTrue(codex_usage_limit_exhausted({"secondary": {"used_percent": 100}}, "", ""))
        self.assertFalse(
            codex_usage_limit_exhausted(
                {"primary": {"remaining_percent": 23}, "rate_limit_reached_type": "rate_limited"},
                "Error: rate limited. Please try again later.",
                "",
            )
        )

    def test_parse_claude_auth_status_text_extracts_account_details(self):
        details = parse_claude_auth_status_text(
            "Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n"
        )

        self.assertEqual(details["login_method"], "Claude Max account")
        self.assertEqual(details["organization"], "Derek Zen")
        self.assertEqual(details["email"], "leizhang0121@gmail.com")
        self.assertEqual(details["subscription_type"], "max")

    def test_parse_claude_rate_limit_headers_returns_windows(self):
        headers = {
            "anthropic-ratelimit-unified-5h-utilization": "0.42",
            "anthropic-ratelimit-unified-5h-reset": "1776649200",
            "anthropic-ratelimit-unified-7d-utilization": "0.17",
            "anthropic-ratelimit-unified-7d-reset": "1777167600",
        }

        windows = parse_claude_rate_limit_headers(headers)

        self.assertEqual(windows["5h"]["used_percent"], 42.0)
        self.assertEqual(windows["5h"]["remaining_percent"], 58.0)
        self.assertEqual(windows["1week"]["used_percent"], 17.0)
        self.assertEqual(windows["1week"]["remaining_percent"], 83.0)

    def test_probe_claude_rate_limits_treats_bare_429_as_endpoint_throttle_not_exhaustion(self):
        # 429 from the usage-info endpoint with only Retry-After and no unified
        # rate-limit headers is the endpoint throttling our polling, not model-usage
        # exhaustion. It must NOT be reported as a 5h-exhausted window.
        error = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage",
            429,
            "Too Many Requests",
            {"Retry-After": "3600"},
            io.BytesIO(b'{"error":{"type":"rate_limit_error","message":"Rate limited. Please try again later."}}'),
        )
        with mock.patch(
            "quota_reporters.read_claude_oauth_credentials",
            return_value=({"claudeAiOauth": {"accessToken": "token"}}, "credentials_file"),
        ):
            with mock.patch("quota_reporters.urllib.request.urlopen", side_effect=error):
                payload = quota_reporters.probe_claude_rate_limits(Path("/tmp/claude-home"))

        self.assertFalse(payload["available"])
        self.assertEqual(payload["status_code"], 429)
        self.assertTrue(payload["usage_endpoint_throttled"])
        self.assertEqual(payload["retry_after_seconds"], 3600)
        self.assertIsNone(payload["windows"]["5h"])
        self.assertIsNone(payload["windows"]["1week"])

    def test_probe_claude_rate_limits_maps_429_with_unified_headers_to_windows(self):
        # A genuine model-usage 429 carries unified rate-limit headers; trust them.
        error = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage",
            429,
            "Too Many Requests",
            {
                "Retry-After": "3600",
                "anthropic-ratelimit-unified-5h-utilization": "1.0",
                "anthropic-ratelimit-unified-5h-reset": "1776649200",
            },
            io.BytesIO(b'{"error":{"message":"Usage limit reached."}}'),
        )
        with mock.patch(
            "quota_reporters.read_claude_oauth_credentials",
            return_value=({"claudeAiOauth": {"accessToken": "token"}}, "credentials_file"),
        ):
            with mock.patch("quota_reporters.urllib.request.urlopen", side_effect=error):
                payload = quota_reporters.probe_claude_rate_limits(Path("/tmp/claude-home"))

        self.assertTrue(payload["available"])
        self.assertEqual(payload["status_code"], 429)
        self.assertFalse(payload["usage_endpoint_throttled"])
        self.assertEqual(payload["windows"]["5h"]["used_percent"], 100.0)
        self.assertEqual(payload["windows"]["5h"]["remaining_percent"], 0.0)

    def test_parse_claude_statusline_rate_limits_returns_windows(self):
        now = datetime.now(timezone.utc)
        snapshot = {
            "rate_limits": {
                "five_hour": {
                    "used_percentage": 10,
                    "resets_at": int((now + timedelta(hours=3)).timestamp()),
                },
                "seven_day": {
                    "used_percentage": 100,
                    "resets_at": int((now + timedelta(days=3)).timestamp()),
                },
            }
        }

        windows = parse_claude_statusline_rate_limits(snapshot)

        self.assertEqual(windows["5h"]["used_percent"], 10.0)
        self.assertEqual(windows["1week"]["used_percent"], 100.0)

    def test_parse_claude_statusline_rate_limits_ignores_expired_windows(self):
        now = datetime.now(timezone.utc)
        snapshot = {
            "rate_limits": {
                "five_hour": {
                    "used_percentage": 10,
                    "resets_at": int((now - timedelta(hours=1)).timestamp()),
                },
                "seven_day": {
                    "used_percentage": 100,
                    "resets_at": int((now - timedelta(days=1)).timestamp()),
                },
            }
        }

        windows = parse_claude_statusline_rate_limits(snapshot)

        self.assertIsNone(windows["5h"])
        self.assertIsNone(windows["1week"])

    def test_summarize_codex_exec_error_compacts_invalidated_auth_noise(self):
        stderr = """
Reading additional input from stdin...
2026-04-21T03:10:40.808565Z ERROR codex_models_manager::manager: failed to refresh available models: unexpected status 401 Unauthorized: Your authentication token has been invalidated. Please try signing in again., auth error code: token_invalidated
"""

        summary = summarize_codex_exec_error("", stderr)

        self.assertEqual(summary, "auth invalidated (token_invalidated)")

    def test_summarize_codex_exec_error_names_a_deactivated_workspace(self):
        stderr = """
2026-11-08T07:58:14.240775Z ERROR codex_models_manager::manager: failed to refresh available models: unexpected status 402 Payment Required: Payment Required, url: https://chatgpt.com/backend-api/codex/models, auth error: 402, auth error code: deactivated_workspace
"""

        summary = summarize_codex_exec_error("", stderr)

        self.assertEqual(summary, "workspace deactivated (402 deactivated_workspace)")

    def test_summarize_claude_stats_aggregates_totals(self):
        summary = summarize_claude_stats(
            {
                "lastComputedDate": "2026-04-19",
                "totalSessions": 4,
                "totalMessages": 18,
                "dailyActivity": [{"date": "2026-04-19", "messageCount": 7, "sessionCount": 2, "toolCallCount": 3}],
                "modelUsage": {
                    "claude-sonnet-4-6": {
                        "inputTokens": 1200,
                        "outputTokens": 300,
                        "cacheReadInputTokens": 800,
                        "cacheCreationInputTokens": 200,
                        "costUSD": 1.2,
                    },
                    "claude-opus-4-6": {
                        "inputTokens": 50,
                        "outputTokens": 25,
                        "cacheReadInputTokens": 10,
                        "cacheCreationInputTokens": 5,
                        "costUSD": 0.4,
                    },
                },
            }
        )

        self.assertEqual(summary["total_sessions"], 4)
        self.assertEqual(summary["total_messages"], 18)
        self.assertEqual(summary["latest_activity_date"], "2026-04-19")
        self.assertEqual(summary["total_input_tokens"], 1250)
        self.assertEqual(summary["total_output_tokens"], 325)
        self.assertEqual(summary["total_cache_read_tokens"], 810)
        self.assertEqual(summary["total_cache_write_tokens"], 205)
        self.assertEqual(len(summary["models"]), 2)

    def test_probe_claude_reports_missing_binary_cleanly(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            payload = probe_claude(Path(temp_dir), claude_bin="/nonexistent/claude")

        self.assertEqual(payload["source"], "claude")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "claude command not found")
        self.assertIsNone(payload["windows"]["5h"])
        self.assertIsNone(payload["windows"]["1week"])

    def test_discover_claude_executable_rejects_missing_explicit_path(self):
        self.assertIsNone(discover_claude_executable("/nonexistent/claude"))

    def test_discover_codex_executable_finds_the_cli_inside_the_renamed_desktop_app(self):
        # The Codex app updates itself into ChatGPT.app, which leaves the app-installed
        # /usr/local/bin/codex symlink dangling. Neither that link nor PATH may be load-bearing:
        # the CLI inside the renamed bundle is the one that still exists. The app ships it as
        # Resources/codex-cli/bin/codex (a wrapper into CodexCLI.app); the bare Resources/codex of
        # earlier builds is gone, which left xienxu's healthy ChatGPT.app reported as "codex
        # command not found" (2026-10-17).
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            common_dir = root / "bin"
            common_dir.mkdir()
            applications = root / "Applications"
            (common_dir / "codex").symlink_to(applications / "Codex.app" / "Contents" / "Resources" / "codex-cli" / "bin" / "codex")
            bundled = applications / "ChatGPT.app" / "Contents" / "Resources" / "codex-cli" / "bin" / "codex"
            bundled.parent.mkdir(parents=True)
            bundled.write_text("#!/bin/sh\n", encoding="utf-8")
            bundled.chmod(0o755)
            with mock.patch.object(quota_reporters, "COMMON_CLI_DIRS", (common_dir,)), \
                    mock.patch.object(quota_reporters, "APP_BUNDLE_DIRS", (applications,)), \
                    mock.patch("quota_reporters.shutil.which", return_value=None):
                self.assertFalse((common_dir / "codex").exists())
                self.assertEqual(quota_reporters.discover_codex_executable(), str(bundled))

    def test_run_claude_status_marks_unavailable_environment(self):
        completed = mock.Mock(returncode=0, stdout="/status isn't available in this environment.\n", stderr="")
        with mock.patch("quota_reporters.subprocess.run", return_value=completed):
            status = run_claude_status("claude")

        self.assertFalse(status["available"])
        self.assertEqual(status["text"], "/status isn't available in this environment.")

    def test_run_claude_status_returns_timeout_instead_of_hanging(self):
        with mock.patch(
            "quota_reporters.subprocess.run",
            side_effect=subprocess.TimeoutExpired(
                cmd=["claude", "-p", "/status"],
                timeout=quota_reporters.CLAUDE_STATUS_TIMEOUT_SECONDS,
            ),
        ):
            status = run_claude_status("claude")

        self.assertFalse(status["available"])
        self.assertIsNone(status["exit_code"])
        # read the constant rather than hardcoding it: the timeout was raised from 10s after a cold
        # `claude auth status` was measured at 10.66s, losing the race and blinding the guard
        self.assertEqual(
            status["text"], f"/status timed out after {quota_reporters.CLAUDE_STATUS_TIMEOUT_SECONDS}s"
        )

    def test_read_claude_keychain_credentials_returns_none_off_darwin(self):
        with mock.patch("quota_reporters.sys.platform", "linux"):
            self.assertIsNone(read_claude_keychain_credentials())

    def test_read_claude_keychain_credentials_ignores_mcp_only_unknown_account(self):
        mcp_only = mock.Mock(returncode=0, stdout=json.dumps({"mcpOAuth": {"tool": {}}}), stderr="")
        oauth = mock.Mock(
            returncode=0,
            stdout=json.dumps({"claudeAiOauth": {"accessToken": "AT", "refreshToken": "RT"}}),
            stderr="",
        )
        with mock.patch("quota_reporters.sys.platform", "darwin"):
            with mock.patch("quota_reporters.claude_keychain_account_candidates", return_value=["unknown", "tester"]):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[mcp_only, oauth]):
                    credentials = read_claude_keychain_credentials()

        self.assertEqual(credentials["claudeAiOauth"]["refreshToken"], "RT")

    def test_select_claude_token_cache_entry_prefers_claude_code_oauth_client(self):
        cache = {
            "other-client:user:https://api.anthropic.com:user:profile": {
                "token": "OTHER_AT",
                "refreshToken": "OTHER_RT",
                "expiresAt": 9999999999999,
            },
            f"{quota_reporters.CLAUDE_OAUTH_CLIENT_ID}:user:https://api.anthropic.com:user:inference user:profile user:sessions:claude_code": {
                "token": "CLI_AT",
                "refreshToken": "CLI_RT",
                "expiresAt": 1000,
                "subscriptionType": "max",
            },
        }

        cache_key, entry = quota_reporters.select_claude_token_cache_entry(cache)
        credentials = quota_reporters.claude_token_cache_entry_to_credentials(cache_key, entry)

        self.assertTrue(cache_key.startswith(quota_reporters.CLAUDE_OAUTH_CLIENT_ID + ":"))
        self.assertEqual(credentials["claudeAiOauth"]["accessToken"], "CLI_AT")
        self.assertEqual(credentials["claudeAiOauth"]["refreshToken"], "CLI_RT")
        self.assertIn("user:sessions:claude_code", credentials["claudeAiOauth"]["scopes"])

    def test_select_claude_token_cache_entry_prefers_real_refresh_over_scored_placeholder(self):
        cache = {
            f"{quota_reporters.CLAUDE_OAUTH_CLIENT_ID}:user:https://api.anthropic.com:user:inference user:sessions:claude_code": {
                "token": "STALE_AT",
                "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN,
                "expiresAt": 9999999999999,
            },
            "other-client:user:https://api.anthropic.com:user:inference": {
                "token": "LIVE_AT",
                "refreshToken": "LIVE_RT",
                "expiresAt": 1000,
            },
        }

        cache_key, entry = quota_reporters.select_claude_token_cache_entry(cache)

        self.assertEqual(cache_key, "other-client:user:https://api.anthropic.com:user:inference")
        self.assertEqual(entry["refreshToken"], "LIVE_RT")

    def test_read_claude_token_cache_credentials_reads_safe_storage_v2(self):
        cache = {
            f"{quota_reporters.CLAUDE_OAUTH_CLIENT_ID}:user:https://api.anthropic.com:user:inference user:sessions:claude_code": {
                "token": "AT",
                "refreshToken": "RT",
                "expiresAt": 1780000000000,
                "subscriptionType": "max",
                "rateLimitTier": "default_claude_max_20x",
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            claude_home = base / ".claude"
            config_path = base / "Library" / "Application Support" / "Claude" / "config.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps({"oauth:tokenCacheV2": "encrypted"}), encoding="utf-8")

            with mock.patch("quota_reporters.sys.platform", "darwin"):
                with mock.patch("quota_reporters.read_claude_safe_storage_secret", return_value="secret"):
                    with mock.patch("quota_reporters.decrypt_claude_safe_storage_json", return_value=cache):
                        credentials, source = quota_reporters.read_claude_token_cache_credentials(claude_home)

        self.assertEqual(source, "token_cache_v2")
        self.assertEqual(credentials["claudeAiOauth"]["accessToken"], "AT")
        self.assertEqual(credentials["claudeAiOauth"]["refreshToken"], "RT")

    def test_write_claude_token_cache_credentials_updates_same_cache(self):
        cache_key = f"{quota_reporters.CLAUDE_OAUTH_CLIENT_ID}:user:https://api.anthropic.com:user:inference user:sessions:claude_code"
        original_cache = {cache_key: {"token": "OLD_AT", "refreshToken": "OLD_RT", "expiresAt": 1}}
        updated_cache = {cache_key: {"token": "NEW_AT", "refreshToken": "NEW_RT", "expiresAt": 2}}
        credentials = {"claudeAiOauth": {"accessToken": "NEW_AT", "refreshToken": "NEW_RT", "expiresAt": 2}}
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            claude_home = base / ".claude"
            config_path = base / "Library" / "Application Support" / "Claude" / "config.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps({"oauth:tokenCacheV2": "encrypted-old"}), encoding="utf-8")

            with mock.patch("quota_reporters.sys.platform", "darwin"):
                with mock.patch("quota_reporters.read_claude_safe_storage_secret", return_value="secret"):
                    with mock.patch("quota_reporters.decrypt_claude_safe_storage_json", side_effect=[original_cache, updated_cache]):
                        with mock.patch("quota_reporters.encrypt_claude_safe_storage_json", return_value="encrypted-new"):
                            ok = quota_reporters.write_claude_token_cache_credentials(credentials, claude_home, "token_cache_v2")

            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertTrue(ok)
        self.assertEqual(config["oauth:tokenCacheV2"], "encrypted-new")

    def test_write_claude_token_cache_credentials_creates_the_entry_a_never_signed_in_app_lacks(self):
        identity = {"account": "acc-uuid", "client": "client-uuid", "organization": "org-uuid"}
        credentials = {
            "claudeAiOauth": {
                "accessToken": "POOL_AT",
                "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN,
                "expiresAt": 5,
                "subscriptionType": "max",
                "scopes": ["user:inference", "user:profile"],
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            claude_home = base / ".claude"
            config_path = base / "Library" / "Application Support" / "Claude" / "config.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps({"first_launch_at": 1}), encoding="utf-8")

            with mock.patch("quota_reporters.sys.platform", "darwin"):
                with mock.patch("quota_reporters.read_claude_safe_storage_secret", return_value="secret"):
                    with mock.patch("quota_reporters.fetch_claude_oauth_identity", return_value=identity):
                        ok = quota_reporters.write_claude_token_cache_credentials(credentials, claude_home, "token_cache_v2")
                        read_back, source = quota_reporters.read_claude_token_cache_credentials(claude_home)
            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertTrue(ok)
        self.assertEqual(source, "token_cache_v2")
        self.assertEqual(read_back["claudeAiOauth"]["accessToken"], "POOL_AT")
        self.assertEqual(read_back["claudeAiOauth"]["scopes"], ["user:inference", "user:profile"])
        self.assertEqual(config["lastKnownAccountUuid"], "acc-uuid")
        self.assertEqual(config["first_launch_at"], 1)

    def test_write_claude_token_cache_credentials_writes_nothing_when_the_token_cannot_be_named(self):
        credentials = {"claudeAiOauth": {"accessToken": "POOL_AT", "refreshToken": "RT"}}
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            config_path = base / "Library" / "Application Support" / "Claude" / "config.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps({"first_launch_at": 1}), encoding="utf-8")

            with mock.patch("quota_reporters.sys.platform", "darwin"):
                with mock.patch("quota_reporters.read_claude_safe_storage_secret", return_value="secret"):
                    with mock.patch("quota_reporters.fetch_claude_oauth_identity", return_value=None):
                        ok = quota_reporters.write_claude_token_cache_credentials(credentials, base / ".claude", "token_cache_v2")
            config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertFalse(ok)
        self.assertEqual(config, {"first_launch_at": 1})

    def test_seed_claude_desktop_copies_a_pool_credential_into_an_empty_desktop_cache(self):
        pool = {"claudeAiOauth": {"accessToken": "POOL_AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}
        with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=(pool, "keychain")):
            with mock.patch("quota_reporters.write_claude_token_cache_credentials", return_value=True) as write:
                result = quota_reporters.seed_claude_desktop_from_pool_credential(Path("/nonexistent"))

        self.assertEqual(result, {"seeded": True, "reason": "seeded"})
        write.assert_called_once_with(pool, Path("/nonexistent"), "token_cache_v2")

    def test_seed_claude_desktop_never_copies_a_rotatable_refresh_token_or_overwrites_an_entry(self):
        real = {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "sk-ant-ort01-REAL"}}
        pool = {"claudeAiOauth": {"accessToken": "POOL_AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}
        cases = [
            ((real, "keychain"), "not_a_pool_credential"),
            ((pool, "token_cache_v2"), "desktop_already_has_entry"),
            ((None, "unavailable"), "not_a_pool_credential"),
        ]
        for read_result, reason in cases:
            with self.subTest(reason=reason, store=read_result[1]):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=read_result):
                    with mock.patch("quota_reporters.write_claude_token_cache_credentials") as write:
                        result = quota_reporters.seed_claude_desktop_from_pool_credential(Path("/nonexistent"))
                self.assertEqual(result, {"seeded": False, "reason": reason})
                write.assert_not_called()

    def test_probe_claude_prefers_auth_status_text_account_details(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        with mock.patch(
            "quota_reporters.discover_claude_executable",
            return_value="/usr/local/bin/claude",
        ):
            with mock.patch(
                "quota_reporters.subprocess.run",
                side_effect=[auth_json, auth_text],
            ):
                with mock.patch("quota_reporters.read_claude_keychain_credentials", return_value=None), mock.patch(
                    "quota_reporters.read_claude_credentials",
                    return_value={
                        "claudeAiOauth": {
                            "accessToken": "exact-claude-oauth-token",
                            "subscriptionType": "max",
                            "rateLimitTier": "default_claude_max_20x",
                            "expiresAt": 1776668828033,
                        }
                    },
                ):
                    now = datetime.now(timezone.utc)
                    with mock.patch(
                        "quota_reporters.read_claude_statusline_snapshot",
                        return_value={
                            "captured_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                            "rate_limits": {
                                "five_hour": {"used_percentage": 10, "resets_at": int((now + timedelta(hours=3)).timestamp())},
                                "seven_day": {"used_percentage": 100, "resets_at": int((now + timedelta(days=3)).timestamp())},
                            },
                        },
                    ):
                        api_windows = {
                            "5h": {"used_percent": 10.0, "remaining_percent": 90.0, "reset_at": (now + timedelta(hours=3)).isoformat()},
                            "1week": {"used_percent": 100.0, "remaining_percent": 0.0, "reset_at": (now + timedelta(days=3)).isoformat()},
                        }
                        with mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"available": True, "windows": api_windows, "status_code": 200}), \
                             mock.patch("quota_reporters.read_claude_stats", return_value=None), \
                             tempfile.TemporaryDirectory() as backoff_dir:
                            payload = probe_claude(
                                Path("/tmp/claude-home"),
                                usage_backoff_path=Path(backoff_dir) / "b.json",
                            )

        self.assertEqual(payload["email"], "leizhang0121@gmail.com")
        self.assertEqual(payload["name"], "Derek Zen")
        self.assertEqual(payload["plan_name"], "Max")
        self.assertEqual(payload["account_id"], "claude-leizhang0121@gmail.com")
        self.assertEqual(payload["usage_summary"]["organization"], "Derek Zen")
        self.assertEqual(payload["usage_summary"]["login_method"], "Claude Max account")
        self.assertEqual(payload["windows"]["5h"]["used_percent"], 10.0)
        self.assertEqual(payload["usage_summary"]["quota_source"], "oauth_usage_api")
        self.assertEqual(payload["usage_summary"]["snapshot_reported_at"], now.replace(microsecond=0).isoformat().replace("+00:00", "Z"))
        self.assertNotIn("quota_status", payload["usage_summary"])
        self.assertNotIn("rate_limit_probe", payload["usage_summary"])
        self.assertNotIn("statusline_snapshot", payload["usage_summary"])
        self.assertNotIn("stats", payload["usage_summary"])

    def test_probe_claude_reports_the_account_the_installed_token_belongs_to(self):
        """A stale identity record must not relabel another account's quota.

        Claude's account identity lives in a record no credential install writes, so after the
        guard installs a fetched credential the CLI still names the previous account. Reporting
        that name over the new token's quota is how claude-qpt0311@uw.edu spent ten days
        publishing a borrowed account's usage under its own long-dead id.
        """
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        # The CLI still reports the account this machine used BEFORE the guard installed a
        # replacement credential.
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: qpt0311@uw.edu's Organization\nEmail: qpt0311@uw.edu\n",
            stderr="",
        )
        installed_token = "borrowed-account-access-token"
        with tempfile.TemporaryDirectory() as state_dir:
            known_auth_path = Path(state_dir) / "known_auth.json"
            known_auth_path.write_text(
                json.dumps(
                    {
                        "sources": {
                            "claude": {
                                "account_id": "claude-leizhang0121@gmail.com",
                                "email": "leizhang0121@gmail.com",
                                "name": "Derek Zen",
                                "access_token_fingerprint": hashlib.sha256(installed_token.encode("utf-8")).hexdigest(),
                                "state_source": "fetched_from_auth_pool",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch(
                "quota_reporters.discover_claude_executable",
                return_value="/usr/local/bin/claude",
            ), mock.patch(
                "quota_reporters.subprocess.run",
                side_effect=[auth_json, auth_text],
            ), mock.patch(
                "quota_reporters.read_claude_keychain_credentials", return_value=None
            ), mock.patch(
                "quota_reporters.read_claude_credentials",
                return_value={"claudeAiOauth": {"accessToken": installed_token, "subscriptionType": "max"}},
            ), mock.patch(
                "quota_reporters.read_claude_statusline_snapshot",
                return_value={
                    "captured_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                    "rate_limits": {
                        "five_hour": {
                            "used_percentage": 16,
                            "resets_at": int((datetime.now(timezone.utc) + timedelta(hours=3)).timestamp()),
                        }
                    },
                },
            ), mock.patch("quota_reporters.read_claude_stats", return_value=None):
                payload = probe_claude(Path("/tmp/claude-home"), known_auth_path=known_auth_path)

        self.assertEqual(payload["account_id"], "claude-leizhang0121@gmail.com")
        self.assertEqual(payload["email"], "leizhang0121@gmail.com")
        self.assertEqual(payload["name"], "Derek Zen")
        # The report also names the token it measured through, so the hub can file it under that
        # token's account even when this machine's own identity record has drifted.
        self.assertEqual(payload["access_token_fingerprint"], hashlib.sha256(installed_token.encode("utf-8")).hexdigest())

    def test_probe_claude_keeps_cli_identity_for_a_credential_the_guard_never_installed(self):
        """An owner's own login has no install binding — the CLI's answer is the only truth there."""
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        with tempfile.TemporaryDirectory() as state_dir:
            known_auth_path = Path(state_dir) / "known_auth.json"
            known_auth_path.write_text(
                json.dumps(
                    {
                        "sources": {
                            "claude": {
                                "account_id": "claude-someone-else@example.com",
                                "email": "someone-else@example.com",
                                "name": "Someone Else",
                                "access_token_fingerprint": hashlib.sha256(b"a-token-no-longer-installed").hexdigest(),
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch(
                "quota_reporters.discover_claude_executable",
                return_value="/usr/local/bin/claude",
            ), mock.patch(
                "quota_reporters.subprocess.run",
                side_effect=[auth_json, auth_text],
            ), mock.patch(
                "quota_reporters.read_claude_keychain_credentials", return_value=None
            ), mock.patch(
                "quota_reporters.read_claude_credentials",
                return_value={"claudeAiOauth": {"accessToken": "the-owners-own-token", "subscriptionType": "max"}},
            ), mock.patch(
                "quota_reporters.read_claude_statusline_snapshot", return_value=None
            ), mock.patch("quota_reporters.read_claude_stats", return_value=None):
                payload = probe_claude(Path("/tmp/claude-home"), known_auth_path=known_auth_path)

        self.assertEqual(payload["account_id"], "claude-leizhang0121@gmail.com")
        self.assertEqual(payload["email"], "leizhang0121@gmail.com")

    def test_probe_claude_uses_oauth_usage_api_when_statusline_has_no_windows(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        api_windows = {
            "5h": {"used_percent": 25.0, "remaining_percent": 75.0, "window_minutes": 300, "reset_at": "2026-04-22T15:00:00Z"},
            "1week": {"used_percent": 40.0, "remaining_percent": 60.0, "window_minutes": 10080, "reset_at": "2026-04-28T15:00:00Z"},
        }
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                with mock.patch(
                    "quota_reporters.read_claude_oauth_credentials",
                    return_value=({"claudeAiOauth": {"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x"}}, "credentials_file"),
                ):
                    with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value={"captured_at": "2026-04-22T08:00:00Z", "rate_limits": None}):
                        with mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"available": True, "windows": api_windows, "status_code": 200}):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                with tempfile.TemporaryDirectory() as backoff_dir:
                                    backoff = Path(backoff_dir) / "b.json"
                                    payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=backoff)
                                    usage_state = json.loads(backoff.read_text(encoding="utf-8"))

        self.assertEqual(payload["windows"]["5h"]["remaining_percent"], 75.0)
        self.assertEqual(payload["windows"]["1week"]["remaining_percent"], 60.0)
        self.assertEqual(payload["usage_summary"]["quota_source"], "oauth_usage_api")
        self.assertEqual(payload["usage_summary"]["oauth_usage_probe"]["status_code"], 200)
        self.assertEqual(usage_state["windows"], api_windows)

    def test_probe_claude_does_not_report_unbound_statusline_windows(self):
        """A live Claude session may keep emitting quota after the guard installs another token."""
        auth_json, auth_text = self._claude_auth_mocks()
        api_windows = {
            "5h": {"used_percent": 12.0, "remaining_percent": 88.0, "reset_at": "2026-09-14T12:00:00Z"},
            "1week": {"used_percent": 23.0, "remaining_percent": 77.0, "reset_at": "2026-09-20T12:00:00Z"},
        }
        statusline_windows = {
            "five_hour": {"used_percentage": 100, "resets_at": 1789400000},
            "seven_day": {"used_percentage": 59, "resets_at": 1789900000},
        }
        credentials = {"claudeAiOauth": {"accessToken": "current-token", "subscriptionType": "max"}}
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
                 mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
                 mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=(credentials, "credentials_file")), \
                 mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value={"rate_limits": statusline_windows}), \
                 mock.patch("quota_reporters.read_claude_stats", return_value=None), \
                 mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"available": True, "windows": api_windows, "status_code": 200}):
                payload = probe_claude(Path("/tmp/claude-home"), now=1789300000, usage_backoff_path=backoff)

        self.assertEqual(payload["windows"], api_windows)
        self.assertEqual(payload["usage_summary"]["quota_source"], "oauth_usage_api")

    def test_probe_claude_ignores_usage_cache_from_another_access_token(self):
        auth_json, auth_text = self._claude_auth_mocks()
        current_token = "current-token"
        current_fingerprint = hashlib.sha256(current_token.encode("utf-8")).hexdigest()
        cached_windows = {
            "5h": {"remaining_percent": 0.0, "reset_at": "2026-09-14T12:00:00Z"},
            "1week": {"remaining_percent": 41.0, "reset_at": "2026-09-20T12:00:00Z"},
        }
        api_windows = {
            "5h": {"remaining_percent": 88.0, "reset_at": "2026-09-14T12:00:00Z"},
            "1week": {"remaining_percent": 77.0, "reset_at": "2026-09-20T12:00:00Z"},
        }
        credentials = {"claudeAiOauth": {"accessToken": current_token, "subscriptionType": "max"}}
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            backoff.write_text(
                json.dumps({
                    "next_allowed_at": 1789500000,
                    "access_token_fingerprint": hashlib.sha256(b"previous-token").hexdigest(),
                    "windows": cached_windows,
                }),
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
                 mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
                 mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=(credentials, "credentials_file")), \
                 mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None), \
                 mock.patch("quota_reporters.read_claude_stats", return_value=None), \
                 mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"available": True, "windows": api_windows, "status_code": 200}) as probe:
                payload = probe_claude(Path("/tmp/claude-home"), now=1789300000, usage_backoff_path=backoff)
                saved = json.loads(backoff.read_text(encoding="utf-8"))

        probe.assert_called_once()
        self.assertEqual(payload["windows"], api_windows)
        self.assertEqual(saved["access_token_fingerprint"], current_fingerprint)

    def test_probe_claude_binds_cache_and_report_to_token_used_by_usage_api(self):
        auth_json, auth_text = self._claude_auth_mocks()
        old_token = "access-token-before-refresh"
        refreshed_token = "access-token-used-by-api"
        measured_fingerprint = hashlib.sha256(refreshed_token.encode("utf-8")).hexdigest()
        api_windows = {
            "5h": {"remaining_percent": 88.0, "reset_at": "2026-09-14T12:00:00Z"},
            "1week": {"remaining_percent": 77.0, "reset_at": "2026-09-20T12:00:00Z"},
        }
        credentials = {"claudeAiOauth": {"accessToken": old_token, "subscriptionType": "max"}}
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
                 mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
                 mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=(credentials, "credentials_file")), \
                 mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None), \
                 mock.patch("quota_reporters.read_claude_stats", return_value=None), \
                 mock.patch("quota_reporters.probe_claude_rate_limits", return_value={
                     "available": True,
                     "windows": api_windows,
                     "status_code": 200,
                     "access_token_fingerprint": measured_fingerprint,
                 }):
                payload = probe_claude(Path("/tmp/claude-home"), now=1789300000, usage_backoff_path=backoff)
                saved = json.loads(backoff.read_text(encoding="utf-8"))

        self.assertEqual(payload["access_token_fingerprint"], measured_fingerprint)
        self.assertEqual(saved["access_token_fingerprint"], measured_fingerprint)

    def test_probe_claude_marks_oauth_usage_401_as_invalid_auth(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                with mock.patch(
                    "quota_reporters.read_claude_oauth_credentials",
                    return_value=({"claudeAiOauth": {"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x"}}, "credentials_file"),
                ):
                    with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value={"captured_at": "2026-04-22T08:00:00Z", "rate_limits": None}):
                        with mock.patch(
                            "quota_reporters.probe_claude_rate_limits",
                            return_value={
                                "available": False,
                                "windows": {"5h": None, "1week": None},
                                "status_code": 401,
                                "api_error": "Invalid authentication credentials",
                            },
                        ):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                with tempfile.TemporaryDirectory() as backoff_dir:
                                    payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(backoff_dir) / "b.json")

        self.assertEqual(payload["status"], "error")
        # No usable refresh token locally, so this client cannot tell a dead credential from a
        # rejected request and must not hard-invalidate the account for everyone.
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_AT_ONLY_TOKEN_REJECTED)
        self.assertEqual(payload["usage_summary"]["quota_source"], "unavailable")
        self.assertEqual(payload["usage_summary"]["oauth_usage_probe"]["status_code"], 401)

    SESSION_LINE = '/Users/d/Library/Application Support/Claude/claude-code/2.1.247/claude.app/Contents/MacOS/claude --resume=x'
    WRAPPER_LINE = '/Applications/Claude.app/Contents/Helpers/disclaimer -- /Users/d/Library/Application Support/Claude/claude-code/2.1.247/claude.app/Contents/MacOS/claude --resume=x'
    APP_LINE = '/Applications/Claude.app/Contents/MacOS/Claude'

    def test_session_count_ignores_the_wrapper_and_survives_spaces_in_the_path(self):
        """Both regressions in one test. The wrapper repeats the session path, so a naive substring
        match counts every session twice; and the path contains spaces ("Application Support"), so
        isolating the executable with split(" ")[0] matches nothing — which reported ZERO sessions
        and let a restart fire with five live."""
        lines = [self.APP_LINE, self.WRAPPER_LINE, self.SESSION_LINE, self.WRAPPER_LINE, self.SESSION_LINE]
        self.assertEqual(quota_reporters.claude_code_session_count(lines), 2)
        self.assertTrue(quota_reporters.claude_app_is_running(lines))

    def test_restart_refuses_while_any_session_is_live(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "_running_command_lines",
                               return_value=[self.APP_LINE, self.SESSION_LINE]), \
             mock.patch.object(quota_reporters.subprocess, "run") as run:
            out = quota_reporters.restart_claude_app_if_idle(enabled=True)
        self.assertEqual(out["reason"], "sessions_active")
        run.assert_not_called()          # nothing destructive may be attempted

    def test_restart_refuses_when_the_process_list_cannot_be_read(self):
        """Absence of evidence is not evidence of absence: an unreadable process list must not look
        like an idle machine."""
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "_running_command_lines", return_value=[]), \
             mock.patch.object(quota_reporters.subprocess, "run") as run:
            out = quota_reporters.restart_claude_app_if_idle(enabled=True)
        self.assertEqual(out["reason"], "process_list_unavailable")
        run.assert_not_called()

    def test_restart_is_opt_in(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "_running_command_lines") as lines, \
             mock.patch.object(quota_reporters.subprocess, "run") as run:
            out = quota_reporters.restart_claude_app_if_idle()
        self.assertEqual(out["reason"], "not_enabled")
        lines.assert_not_called()
        run.assert_not_called()

    def test_restart_refuses_until_the_strip_has_landed(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "_running_command_lines", return_value=[self.APP_LINE]), \
             mock.patch.object(quota_reporters, "claude_stores_with_real_refresh_token",
                               return_value=["token_cache_v2"]), \
             mock.patch.object(quota_reporters.subprocess, "run") as run:
            out = quota_reporters.restart_claude_app_if_idle(enabled=True)
        self.assertEqual(out["reason"], "strip_first")
        run.assert_not_called()

    def test_auth_status_calls_share_one_budget_and_fail_fast_once_it_is_gone(self):
        """Per-call retries compound: 2 calls x 2 attempts x 30s = 120s worst case. The guard runs
        claude and codex in one process and codex's id_token trigger clears the 15-minute cycle by
        only five minutes, so an over-long claude probe spends headroom that is not its own."""
        import time as _time
        with mock.patch.object(quota_reporters.subprocess, "run") as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                quota_reporters.run_claude_auth_status_command(
                    "claude", ["auth", "status"], deadline=_time.monotonic() - 1
                )
        run.assert_not_called()   # budget gone -> do not even start the process

    def test_auth_status_caps_a_single_attempt_at_the_remaining_budget(self):
        import time as _time
        seen = []

        def fake_run(cmd, **kw):
            seen.append(kw.get("timeout"))
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw.get("timeout"))

        with mock.patch.object(quota_reporters.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(subprocess.TimeoutExpired):
                quota_reporters.run_claude_auth_status_command(
                    "claude", ["auth", "status"], deadline=_time.monotonic() + 4
                )
        # never asks for more than what is left, and never more than the per-call ceiling
        self.assertTrue(seen and all(t <= 4.01 for t in seen), seen)
        self.assertTrue(all(t <= quota_reporters.CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS for t in seen), seen)

    def test_auth_status_without_a_deadline_keeps_the_plain_per_call_timeout(self):
        with mock.patch.object(quota_reporters.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            quota_reporters.run_claude_auth_status_command("claude", ["auth", "status"])
        self.assertEqual(run.call_args.kwargs["timeout"], quota_reporters.CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS)

    def test_auth_status_retries_once_after_a_timeout(self):
        """The call is slow cold and fast warm, and blew past even a 30s ceiling. One retry lands on
        the warm path instead of losing the whole run to probe_unavailable."""
        warm = mock.Mock(returncode=0, stdout='{"loggedIn": true}', stderr="")
        with mock.patch("quota_reporters.subprocess.run",
                        side_effect=[subprocess.TimeoutExpired(cmd=["claude"], timeout=30), warm]) as run:
            out = quota_reporters.run_claude_auth_status_command("/bin/claude", ["auth", "status"])
        self.assertIs(out, warm)
        self.assertEqual(run.call_count, 2)

    def test_auth_status_gives_up_after_the_retry_also_times_out(self):
        with mock.patch("quota_reporters.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(cmd=["claude"], timeout=30)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                quota_reporters.run_claude_auth_status_command("/bin/claude", ["auth", "status"])
        self.assertEqual(run.call_count, 2)

    def test_probe_claude_survives_a_text_variant_timeout(self):
        """`auth status --text` had no timeout handling, so a slow call raised straight out of
        probe_claude as an opaque probe failure — discarding the answer `auth status` already gave."""
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        timeout = subprocess.TimeoutExpired(cmd=["claude", "auth", "status", "--text"], timeout=30)
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, timeout, timeout]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"accessToken": "AT", "refreshToken": "R"}}, "token_cache_v2")), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None), \
             mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"available": False, "windows": {"5h": None, "1week": None}}), \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as d:
                payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(d) / "b.json")
        # it reports a reason the rotation rule understands instead of an opaque command failure
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "claude auth email unavailable")
        # ... and says why it cannot name the account, for the hub to read off the heartbeat
        self.assertEqual(payload["diagnostics"]["executable"], "/usr/local/bin/claude")
        self.assertEqual(payload["diagnostics"]["status_json"]["loggedIn"], True)

    def test_probe_claude_attaches_no_diagnostics_when_it_knows_the_account(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        text = mock.Mock(returncode=0, stdout="Login method: Claude Max Account\nEmail: owner@example.com\n", stderr="")
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, text]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"accessToken": "AT", "refreshToken": "R"}}, "token_cache_v2")), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None), \
             mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"available": False, "windows": {"5h": None, "1week": None}}), \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as d:
                payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(d) / "b.json")
        self.assertEqual(payload["email"], "owner@example.com")
        self.assertNotIn("diagnostics", payload)

    def test_probe_claude_refuses_a_token_without_inference_scope_that_usage_accepts(self):
        """2026-09-17: the keychain held a profile-scoped token for claude-leizhang0121. The usage
        endpoint answered for it every cycle, so the guard reported ok while every `claude -p` call got
        403 "OAuth token does not meet scope requirement". Usable has to mean usable for inference."""
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        api_windows = {
            "5h": {"used_percent": 20, "remaining_percent": 80, "window_minutes": 300, "reset_at": "2026-09-17T08:00:00Z"},
            "1week": {"used_percent": 19, "remaining_percent": 81, "window_minutes": 10080, "reset_at": "2026-09-20T00:00:00Z"},
        }
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"accessToken": "AT_PROFILE_ONLY", "subscriptionType": "max",
                                                         "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}, "keychain")), \
             mock.patch("quota_reporters.claude_client_owns_the_pooled_credential", return_value=False), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None), \
             mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"available": True, "windows": api_windows, "status_code": 200}), \
             mock.patch("quota_reporters.probe_claude_inference_access",
                        return_value={"checked": True, "status_code": 403, "lacks_inference": True}) as inference, \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as backoff_dir:
                payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(backoff_dir) / "b.json")
        inference.assert_called_once_with("AT_PROFILE_ONLY")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_AT_ONLY_TOKEN_REJECTED)
        self.assertTrue(quota_guard.needs_fresh_access_token(payload))
        self.assertTrue(payload["usage_summary"]["inference_probe"]["lacks_inference"])

    def test_probe_claude_refuses_a_dead_token_the_usage_probe_did_not_reach(self):
        """a10041, 2026-09-17: the usage endpoint was in its polite backoff, so the only live question
        asked of the token was the inference check -- which answered 401 every cycle while the guard
        kept reporting ok. A 401 is a refused token whichever endpoint says it."""
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(returncode=0, stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n", stderr="")
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"accessToken": "AT_DEAD", "subscriptionType": "max",
                                                         "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}, "keychain")), \
             mock.patch("quota_reporters.claude_client_owns_the_pooled_credential", return_value=False), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None), \
             mock.patch("quota_reporters.read_claude_usage_state", return_value={
                 "next_allowed_at": 9_999_999_999,
                 "access_token_fingerprint": hashlib.sha256(b"AT_DEAD").hexdigest(),
             }), \
             mock.patch("quota_reporters.probe_claude_rate_limits") as usage_probe, \
             mock.patch("quota_reporters.probe_claude_inference_access",
                        return_value={"checked": True, "status_code": 401, "lacks_inference": False}), \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as backoff_dir:
                payload = probe_claude(Path("/tmp/claude-home"), now=1_789_000_000, usage_backoff_path=Path(backoff_dir) / "b.json")
        usage_probe.assert_not_called()
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_AT_ONLY_TOKEN_REJECTED)

    def test_probe_claude_inference_access_reads_only_the_scope_gate_as_missing_scope(self):
        def http_error(code, body):
            return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))
        scope = json.dumps({"type": "error", "error": {"type": "permission_error", "message": "OAuth token does not meet scope requirement"}}).encode()
        cases = [
            (http_error(403, scope), {"status_code": 403, "lacks_inference": True}),
            (http_error(403, b"<html>blocked</html>"), {"status_code": 403, "lacks_inference": False}),
            (http_error(401, b"{}"), {"status_code": 401, "lacks_inference": False}),
        ]
        self.inference_probe_guard.stop()
        try:
            for error, expected in cases:
                with mock.patch("quota_reporters.urllib.request.urlopen", side_effect=error):
                    out = quota_reporters.probe_claude_inference_access("AT")
                self.assertEqual({k: out[k] for k in expected}, expected)
            with mock.patch("quota_reporters.urllib.request.urlopen") as urlopen:
                self.assertFalse(quota_reporters.probe_claude_inference_access(None)["checked"])
                urlopen.assert_not_called()
        finally:
            self.inference_probe_guard.start()

    def test_probe_claude_401_hard_invalidates_only_for_the_credential_s_owner(self):
        """The softening must not swallow the real signal: a machine whose claude credential IS the
        pooled one (state_source `owner_local`) does have evidence when it takes a 401."""
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"subscriptionType": "max", "refreshToken": "sk-ant-ort01-REAL"}}, "token_cache_v2")), \
             mock.patch("quota_reporters.claude_client_owns_the_pooled_credential", return_value=True), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value={"captured_at": "2026-04-22T08:00:00Z", "rate_limits": None}), \
             mock.patch("quota_reporters.probe_claude_rate_limits",
                        return_value={"available": False, "windows": {"5h": None, "1week": None},
                                      "status_code": 401, "api_error": "Invalid authentication credentials"}), \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as backoff_dir:
                payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(backoff_dir) / "b.json")
        self.assertEqual(payload["error"], "claude auth invalid (authentication_error)")

    def test_probe_claude_401_with_a_placeholder_rt_is_not_hard_invalidation(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"subscriptionType": "max",
                                                         "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}, "token_cache_v2")), \
             mock.patch("quota_reporters.claude_client_owns_the_pooled_credential", return_value=False), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value={"captured_at": "2026-04-22T08:00:00Z", "rate_limits": None}), \
             mock.patch("quota_reporters.probe_claude_rate_limits",
                        return_value={"available": False, "windows": {"5h": None, "1week": None},
                                      "status_code": 401, "api_error": "Invalid authentication credentials"}), \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as backoff_dir:
                payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(backoff_dir) / "b.json")
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_AT_ONLY_TOKEN_REJECTED)
        self.assertFalse(quota_guard.is_hard_invalidated(payload))
        self.assertTrue(quota_guard.needs_fresh_access_token(payload))

    def test_probe_claude_401_does_not_condemn_when_a_participant_holds_its_OWN_grant(self):
        """The regression this rule exists for. On claude the desktop app mints its own grant from
        the session key, so a participant machine routinely holds a REAL refresh token belonging to
        a different grant than the pooled one. Observed 2026-08-30 18:43: such a machine took a 401
        and marked the entry auth-invalid while the pooled copy was fine (+7.75h), refusing borrowers
        until it self-healed. Holding a refresh token is not the same as holding THE refresh token."""
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(returncode=0, stdout="Email: leizhang0121@gmail.com\n", stderr="")
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"refreshToken": "sk-ant-ort01-APP_MINTED"}}, "token_cache_v2")), \
             mock.patch("quota_reporters.claude_client_owns_the_pooled_credential", return_value=False), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value={"captured_at": "2026-04-22T08:00:00Z", "rate_limits": None}), \
             mock.patch("quota_reporters.probe_claude_rate_limits",
                        return_value={"available": False, "windows": {"5h": None, "1week": None},
                                      "status_code": 401, "api_error": "Invalid authentication credentials"}), \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as backoff_dir:
                payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(backoff_dir) / "b.json")
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_AT_ONLY_TOKEN_REJECTED)
        self.assertFalse(quota_guard.is_hard_invalidated(payload))
        self.assertTrue(quota_guard.needs_fresh_access_token(payload))

    def test_provenance_reads_state_source_not_the_presence_of_a_refresh_token(self):
        """Ownership is decided by the states the sync path actually writes. The old check compared
        against a literal no writer ever produced, so it was False on every machine."""
        def owns(state_source):
            with tempfile.TemporaryDirectory() as d:
                k = Path(d) / "known.json"
                sources = {"claude": {"state_source": state_source}} if state_source is not None else {}
                k.write_text(json.dumps({"sources": sources}), encoding="utf-8")
                return quota_reporters.claude_client_owns_the_pooled_credential(k)

        # the hub accepted this machine's own credential: the pool serves what we hold
        self.assertTrue(owns("uploaded_to_auth_pool"))
        self.assertTrue(owns("unchanged_local_auth"))
        # a participant, whatever refresh token it happens to hold
        self.assertFalse(owns("fetched_from_auth_pool"))
        self.assertFalse(owns("repair_auth_from_auth_pool"))
        # the pool holds a different, newer credential than ours
        self.assertFalse(owns("server_kept_newer_auth"))
        self.assertFalse(owns("free_plan_excluded"))
        self.assertFalse(owns(None))
        # the literal the old check looked for is not something any writer produces
        self.assertFalse(owns("owner_local"))

    def test_probe_claude_401_after_a_rejected_refresh_is_still_refresh_token_rejected(self):
        """auth_rejected is the one thing that DOES prove death, and it outranks the AT-only rule."""
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(returncode=0, stdout="Email: leizhang0121@gmail.com\n", stderr="")
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"), \
             mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]), \
             mock.patch("quota_reporters.read_claude_oauth_credentials",
                        return_value=({"claudeAiOauth": {"refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}, "token_cache_v2")), \
             mock.patch("quota_reporters.claude_client_owns_the_pooled_credential", return_value=False), \
             mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value={"captured_at": "2026-04-22T08:00:00Z", "rate_limits": None}), \
             mock.patch("quota_reporters.probe_claude_rate_limits",
                        return_value={"available": False, "windows": {"5h": None, "1week": None},
                                      "status_code": 401, "token_refresh": {"status": "auth_rejected"}}), \
             mock.patch("quota_reporters.read_claude_stats", return_value=None):
            with tempfile.TemporaryDirectory() as backoff_dir:
                payload = probe_claude(Path("/tmp/claude-home"), usage_backoff_path=Path(backoff_dir) / "b.json")
        self.assertEqual(payload["error"], "refresh_token_rejected")
        self.assertTrue(quota_guard.is_hard_invalidated(payload))

    def test_probe_claude_without_email_uses_single_missing_email_id(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(returncode=0, stdout="Login method: Claude Max account\n", stderr="")
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"subscriptionType": "max"}}, "credentials_file")):
                    with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None):
                        with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                            payload = probe_claude(Path("/tmp/claude-home"))

        self.assertEqual(payload["account_id"], "claude-email-missing")

    def test_probe_claude_keeps_email_when_nonzero_json_status_still_has_text_identity(self):
        auth_json = mock.Mock(
            returncode=1,
            stdout='{"loggedIn": false, "authMethod": "none", "apiProvider": "firstParty"}',
            stderr="",
        )
        auth_text = mock.Mock(
            returncode=0,
            stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n",
            stderr="",
        )
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                payload = probe_claude(Path("/tmp/claude-home"))

        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_LOGGED_OUT_ERROR)
        self.assertEqual(payload["email"], "leizhang0121@gmail.com")
        self.assertEqual(payload["account_id"], "claude-leizhang0121@gmail.com")
        self.assertTrue(quota_guard.is_hard_invalidated(payload))

    def test_probe_claude_keeps_email_from_nonzero_auth_status_json(self):
        auth_json = mock.Mock(
            returncode=1,
            stdout='{"loggedIn": false, "email": "leizhang0121@gmail.com", "orgName": "Derek Zen", "subscriptionType": "max"}',
            stderr="",
        )
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", return_value=auth_json) as run:
                payload = probe_claude(Path("/tmp/claude-home"))

        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_LOGGED_OUT_ERROR)
        self.assertEqual(payload["email"], "leizhang0121@gmail.com")
        self.assertEqual(payload["account_id"], "claude-leizhang0121@gmail.com")
        run.assert_called_once()

    def test_probe_claude_keeps_fingerprint_verified_identity_when_logged_out_status_has_no_email(self):
        auth_json = mock.Mock(
            returncode=1,
            stdout='{"loggedIn": false, "authMethod": "none", "apiProvider": "firstParty"}',
            stderr="",
        )
        auth_text = mock.Mock(returncode=1, stdout="Login method: None\n", stderr="")
        credentials = {"claudeAiOauth": {"accessToken": "current-installed-token"}}
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=(credentials, "token_cache_v2")):
                    with mock.patch(
                        "quota_reporters.resolve_claude_installed_identity",
                        return_value={"email": "leizhang0121@gmail.com", "name": "Derek Zen"},
                    ):
                        payload = probe_claude(Path("/tmp/claude-home"))

        self.assertEqual(payload["email"], "leizhang0121@gmail.com")
        self.assertEqual(payload["name"], "Derek Zen")
        self.assertEqual(payload["account_id"], "claude-leizhang0121@gmail.com")

    def test_probe_claude_reports_nonzero_exit_with_logged_out_json_as_the_logged_out_error(self):
        # Regression: `claude auth status` exits nonzero when it is not logged in and still prints
        # its JSON. Reporting that as an opaque command failure put a raw JSON blob in `error` --
        # which reached the owner's toast verbatim -- and gave the rotation rule nothing to match,
        # so an expired AT-only credential could never trigger a fetch.
        logged_out = '{"loggedIn": false, "authMethod": "none", "apiProvider": "firstParty"}'
        auth_json = mock.Mock(returncode=1, stdout=logged_out, stderr="")
        auth_text = mock.Mock(returncode=1, stdout="Login method: None\n", stderr="")
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=(None, "unavailable")):
                    payload = probe_claude(Path("/tmp/claude-home"))

        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], quota_reporters.CLAUDE_LOGGED_OUT_ERROR)
        self.assertEqual(payload["account_id"], "claude-auth-unavailable")
        self.assertIsNone(payload["email"])
        self.assertTrue(quota_guard.is_hard_invalidated(payload))

    def test_probe_claude_keeps_unparseable_nonzero_output_as_the_raw_failure(self):
        # The other half of the same branch: output that is not the CLI's answer stays a failure to
        # ask, and must not be laundered into "not logged in".
        auth_json = mock.Mock(returncode=1, stdout="", stderr="dyld: library not loaded")
        auth_text = mock.Mock(returncode=1, stdout="", stderr="dyld: library not loaded")
        with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
            with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=(None, "unavailable")):
                    payload = probe_claude(Path("/tmp/claude-home"))

        self.assertEqual(payload["error"], "dyld: library not loaded")
        self.assertEqual(payload["account_id"], "claude-auth-unavailable")
        self.assertIsNone(payload["email"])
        self.assertFalse(quota_guard.is_hard_invalidated(payload))

    def test_probe_claude_falls_back_to_cli_state_oauth_email(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(returncode=0, stdout="Auth token: ANTHROPIC_AUTH_TOKEN\nAnthropic base URL: https://open.bigmodel.cn/api/anthropic\n", stderr="")
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True, exist_ok=True)
            (claude_home.parent / ".claude.json").write_text(
                json.dumps({"oauthAccount": {"emailAddress": "leizhang0121@gmail.com", "organizationUuid": "org-1"}}),
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                    with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"subscriptionType": "max"}}, "token_cache_v2")):
                        with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                payload = probe_claude(claude_home)

        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["email"], "leizhang0121@gmail.com")
        self.assertEqual(payload["account_id"], "claude-leizhang0121@gmail.com")

    def test_build_claude_auth_blob_includes_cli_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True, exist_ok=True)
            (claude_home.parent / ".claude.json").write_text(
                json.dumps({"theme": "auto", "oauthAccount": {"emailAddress": "derek@stardust.ai"}}) + "\n",
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.probe_claude", return_value={
                "status": "ok",
                "account_id": "claude-derek@stardust.ai",
                "email": "derek@stardust.ai",
                "name": "Derek Zen",
                "plan_name": "Max",
                "usage_summary": {"oauth_expires_at": "1776933220595"},
            }):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({
                    "claudeAiOauth": {"accessToken": "token", "expiresAt": "1776933220595"}
                }, "credentials_file")):
                    blob_text, payload = build_claude_auth_blob(claude_home)
        blob = json.loads(blob_text)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(blob["claude_cli_state"]["theme"], "auto")
        self.assertEqual(blob["session_id"], "3c469e9d6c5875d37a43f353")

    def test_detect_claude_custom_provider_env_reads_settings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True, exist_ok=True)
            (claude_home / "settings.json").write_text(
                json.dumps(
                    {
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://api.minimaxi.com/anthropic",
                            "ANTHROPIC_AUTH_TOKEN": "token",
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            detected = detect_claude_custom_provider_env(claude_home)

        self.assertEqual(detected["settings_key"], "env")
        self.assertEqual(detected["env"]["ANTHROPIC_BASE_URL"], "https://api.minimaxi.com/anthropic")
        self.assertIn("ANTHROPIC_AUTH_TOKEN", detected["env"])

    def test_build_claude_auth_blob_skips_custom_provider_settings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True, exist_ok=True)
            (claude_home / "settings.json").write_text(
                json.dumps(
                    {
                        "env1": {
                            "ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
                            "ANTHROPIC_AUTH_TOKEN": "token",
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.probe_claude", return_value={
                "status": "ok",
                "account_id": "claude-derek@stardust.ai",
                "email": "derek@stardust.ai",
                "name": "Derek Zen",
                "plan_name": "Max",
                "usage_summary": {"oauth_expires_at": "1776933220595"},
            }):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({
                    "claudeAiOauth": {"accessToken": "token", "refreshToken": "refresh", "expiresAt": "1776933220595"}
                }, "credentials_file")):
                    blob_text, payload = build_claude_auth_blob(claude_home)

        self.assertIsNone(blob_text)
        self.assertEqual(payload["status"], "error")
        self.assertIn("custom ANTHROPIC_* settings", payload["error"])
        self.assertEqual(payload["usage_summary"]["custom_provider_env"]["settings_key"], "env1")

    def test_build_claude_auth_blob_allows_first_party_oauth_with_stale_settings_env(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True, exist_ok=True)
            (claude_home / "settings.json").write_text(
                json.dumps(
                    {
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
                            "ANTHROPIC_AUTH_TOKEN": "token",
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.probe_claude", return_value={
                "status": "ok",
                "account_id": "claude-derek@stardust.ai",
                "email": "derek@stardust.ai",
                "name": "Derek Zen",
                "plan_name": "Max",
                "usage_summary": {
                    "oauth_expires_at": "1776933220595",
                    "api_provider": "firstParty",
                    "auth_method": "oauth_token",
                },
            }):
                with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({
                    "claudeAiOauth": {"accessToken": "token", "refreshToken": "refresh", "expiresAt": "1776933220595"}
                }, "token_cache_v2")):
                    blob_text, payload = build_claude_auth_blob(claude_home)

        self.assertEqual(payload["status"], "ok")
        self.assertIsNotNone(blob_text)
        self.assertEqual(json.loads(blob_text)["credential_source"], "token_cache_v2")

    @staticmethod
    def _jwt(payload):
        header = urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).decode().rstrip("=")
        body = urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        return f"{header}.{body}.signature"

    def test_probe_claude_auth_commands_drop_env_overrides(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(kwargs.get("env", {}))
            if args[-1] == "--text":
                return mock.Mock(returncode=0, stdout="Login method: Claude Max account\nEmail: leizhang0121@gmail.com\n", stderr="")
            if args[:3] == ["/usr/local/bin/claude", "auth", "status"]:
                return mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
            return mock.Mock(returncode=0, stdout="/status isn't available in this environment.\n", stderr="")

        with mock.patch.dict(
            "quota_reporters.os.environ",
            {
                "ANTHROPIC_AUTH_TOKEN": "stale-token",
                "ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
            },
            clear=False,
        ):
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
                with mock.patch("quota_reporters.subprocess.run", side_effect=fake_run):
                    with mock.patch("quota_reporters.read_claude_keychain_credentials", return_value=None):
                        with mock.patch("quota_reporters.probe_claude_rate_limits", return_value={"windows": {"5h": None, "1week": None}, "available": False}):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                probe_claude(Path("/tmp/claude-home"))

        self.assertEqual(len(calls), 2)
        for env in calls:
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
            self.assertNotIn("ANTHROPIC_BASE_URL", env)

    def test_write_known_auth_state_records_current_auth_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            source = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            source.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-19T21:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "id_token": "x.eyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIiwgIm5hbWUiOiAiQSIsICJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiB7ImNoYXRncHRfcGxhbl90eXBlIjogInRlYW0ifX0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )

            state = write_known_auth_state(
                source="codex",
                metadata=quota_guard.auth_metadata(source),
                known_auth_path=known_auth_path,
                last_uploaded_digest="digest-1",
                state_source="uploaded_to_auth_pool",
            )

            self.assertEqual(state["account_id"], "a@example.com")
            self.assertEqual(state["last_uploaded_digest"], "digest-1")
            self.assertIsNone(state["last_uploaded_account_id"])
            self.assertIsNone(state["last_uploaded_auth_last_refresh"])
            self.assertEqual(state["state_source"], "uploaded_to_auth_pool")
            self.assertTrue(known_auth_path.exists())
            saved = json.loads(known_auth_path.read_text(encoding="utf-8"))
            self.assertIn("codex", saved["sources"])

    def test_source_needs_replacement_when_codex_5h_is_low(self):
        # Plus-tier Codex accounts still meter a 5h window, so it must trigger rotation again.
        codex_payload = {
            "source": "codex",
            "status": "ok",
            "windows": {
                "5h": {"remaining_percent": 12},
                "1week": {"remaining_percent": 70},
            },
        }

        self.assertTrue(quota_guard.source_needs_replacement(codex_payload, 20.0, 5.0))

    def test_source_needs_replacement_skips_codex_without_5h_window_when_weekly_is_healthy(self):
        # Codex tiers without a 5h limit report no 5h window; only the weekly window constrains them.
        codex_payload = {
            "source": "codex",
            "status": "ok",
            "windows": {
                "5h": None,
                "1week": {"remaining_percent": 70},
            },
        }

        self.assertFalse(quota_guard.source_needs_replacement(codex_payload, 20.0, 5.0))

    def test_source_needs_replacement_when_claude_5h_is_low(self):
        claude_payload = {
            "source": "claude",
            "status": "ok",
            "windows": {
                "5h": {"remaining_percent": 12},
                "1week": {"remaining_percent": 70},
            },
        }

        self.assertTrue(quota_guard.source_needs_replacement(claude_payload, 20.0, 5.0))

    def test_source_needs_replacement_when_weekly_quota_is_below_threshold(self):
        codex_payload = {
            "source": "codex",
            "status": "ok",
            "windows": {
                "5h": {"remaining_percent": 80},
                "1week": {"remaining_percent": 2},
            },
        }

        self.assertTrue(quota_guard.source_needs_replacement(codex_payload, 20.0, 5.0))

    def test_source_needs_replacement_when_available_weekly_quota_is_below_threshold(self):
        codex_payload = {
            "source": "codex",
            "status": "ok",
            "windows": {
                "5h": None,
                "1week": {"remaining_percent": 2},
            },
        }

        self.assertTrue(quota_guard.source_needs_replacement(codex_payload, 20.0, 5.0))

    def test_source_does_not_need_replacement_when_quota_is_healthy(self):
        codex_payload = {
            "source": "codex",
            "status": "ok",
            "windows": {
                "5h": {"remaining_percent": 62},
                "1week": {"remaining_percent": 5},
            },
        }

        self.assertFalse(quota_guard.source_needs_replacement(codex_payload, 20.0, 5.0))

    def test_source_does_not_need_replacement_when_probe_failed(self):
        codex_payload = {
            "source": "codex",
            "status": "error",
            "error": "Error: No such file or directory (os error 2)",
            "windows": {"5h": None, "1week": None},
        }

        self.assertFalse(quota_guard.source_needs_replacement(codex_payload, 20.0, 5.0))

    def test_source_does_not_need_replacement_when_known_account_quota_is_unavailable(self):
        codex_payload = {
            "source": "codex",
            "account_id": "sirui.chen@stardust.ai",
            "status": "error",
            "error": "token_count event was present but missing quota details",
            "windows": {"5h": None, "1week": None},
        }

        self.assertFalse(quota_guard.source_needs_replacement(codex_payload, 20.0, 5.0))

    def test_source_needs_replacement_triggers_on_exhausted_until(self):
        # A codex limit-hit probe reports no windows at all -- exhausted_until is the only
        # signal that the account is unusable, so its presence must trigger rotation on its own.
        payload = {
            "account_id": "acct-1",
            "status": "ok",
            "exhausted_until": "2026-09-07T05:26:08Z",
            "windows": {"5h": None, "1week": None},
        }
        self.assertTrue(quota_guard.source_needs_replacement(payload, 20.0, 5.0))

    def test_source_needs_replacement_treats_workspace_credit_exhaustion_as_availability_not_quota(self):
        payload = {
            "account_id": "acct-1",
            "status": "error",
            "error": "codex workspace out of credits",
            "windows": {"5h": None, "1week": None},
        }
        self.assertTrue(quota_guard.source_needs_replacement(payload, 20.0, 5.0))
        self.assertEqual(quota_guard.remaining_percent(payload, "5h"), -1.0)
        self.assertEqual(quota_guard.remaining_percent(payload, "1week"), -1.0)

    def test_source_needs_replacement_treats_a_lapsed_free_plan_as_availability(self):
        payload = {
            "account_id": "acct-1",
            "status": "error",
            "error": CODEX_FREE_PLAN_ERROR,
            "plan_name": "Free",
            "windows": {"5h": None, "1week": None},
        }
        self.assertTrue(quota_guard.source_needs_replacement(payload, 20.0, 5.0))

    def test_source_needs_replacement_still_ignores_windowless_healthy_payloads(self):
        # Without exhausted_until, an all-None-windows payload stays the pre-existing "not
        # constrained" case (e.g. Codex tiers that never meter a 5h window).
        payload = {
            "account_id": "acct-1",
            "status": "ok",
            "windows": {"5h": None, "1week": None},
        }
        self.assertFalse(quota_guard.source_needs_replacement(payload, 20.0, 5.0))

    def test_quota_payload_should_report_valid_windows_and_hard_invalidations_only(self):
        self.assertTrue(
            quota_guard.quota_payload_should_report(
                {
                    "status": "ok",
                    "account_id": "acct-1",
                    "windows": {"5h": {"remaining_percent": 42}, "1week": None},
                }
            )
        )
        self.assertTrue(
            quota_guard.quota_payload_should_report(
                {
                    "status": "error",
                    "error": "auth invalidated (token_invalidated)",
                    "account_id": "acct-1",
                    "windows": {"5h": None, "1week": None},
                }
            )
        )
        self.assertFalse(
            quota_guard.quota_payload_should_report(
                {
                    "status": "ok",
                    "account_id": "acct-1",
                    "windows": {"5h": None, "1week": None},
                }
            )
        )

    def test_quota_payload_is_reportable_accepts_codex_exhaustion(self):
        payload = {
            "account_id": "acct-1",
            "status": "ok",
            "exhausted_until": "2026-09-07T05:26:08Z",
            "windows": {"5h": None, "1week": None},
        }
        self.assertTrue(quota_guard.quota_payload_is_reportable("codex", payload))

    def test_quota_payload_is_reportable_rejects_error_status_with_exhausted_until(self):
        payload = {
            "account_id": "acct-1",
            "status": "error",
            "error": "codex exec failed",
            "exhausted_until": "2026-09-07T05:26:08Z",
            "windows": {"5h": None, "1week": None},
        }
        self.assertFalse(quota_guard.quota_payload_is_reportable("codex", payload))

    def test_report_current_quota_to_auth_pool_posts_complete_codex_windows(self):
        payload = {
            "source": "codex",
            "status": "ok",
            "account_id": "acct-1",
            "windows": {
                "5h": {"remaining_percent": 42, "reset_at": "2026-04-22T15:00:00Z"},
                "1week": {"remaining_percent": 80, "reset_at": "2026-04-28T15:00:00Z"},
            },
        }
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }

        with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True}) as post_auth_pool_quota:
            result = quota_guard.report_current_quota_to_auth_pool(config, "codex", payload)

        self.assertTrue(result["reported"])
        self.assertEqual(post_auth_pool_quota.call_count, 1)
        self.assertEqual(
            post_auth_pool_quota.call_args.args,
            ("https://quota-report-hub.vercel.app", "qrp_token"),
        )
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["source"], "codex")
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["quota_payload"], payload)
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["heartbeat"]["status"], "ok")

    def test_report_current_quota_to_auth_pool_strips_refreshed_auth_secret(self):
        payload = {
            "source": "codex",
            "status": "ok",
            "account_id": "acct-1",
            "windows": {
                "5h": {"remaining_percent": 42, "reset_at": "2026-04-22T15:00:00Z"},
                "1week": {"remaining_percent": 80, "reset_at": "2026-04-28T15:00:00Z"},
            },
            "refresh_capture": {
                "delta": {"refreshed": True},
                "refreshed_metadata": {"account_id": "acct-1"},
                "refreshed_auth_json": "{\"secret\": true}",
            },
        }
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }

        with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True}) as post_auth_pool_quota:
            result = quota_guard.report_current_quota_to_auth_pool(config, "codex", payload)

        self.assertTrue(result["reported"])
        posted_payload = post_auth_pool_quota.call_args.kwargs["quota_payload"]
        self.assertNotIn("refreshed_auth_json", posted_payload["refresh_capture"])
        self.assertIn("refreshed_auth_json", payload["refresh_capture"])

    def test_post_auth_pool_entry_returns_structured_http_error(self):
        error = urllib.error.HTTPError(
            "https://quota-report-hub.vercel.app/api/auth/upload",
            500,
            "Internal Server Error",
            {},
            io.BytesIO(b'{"error":"insert failed"}'),
        )

        with mock.patch("quota_reporters.urllib.request.urlopen", side_effect=error):
            result = post_auth_pool_entry(
                "https://quota-report-hub.vercel.app",
                "token",
                source="claude",
                auth_json_text='{"schema":"claude_credentials_v1"}',
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status_code"], 500)
        self.assertEqual(result["error"], "insert failed")

    def test_changed_auth_upload_bundles_fresh_quota(self):
        quota_payload = {
            "source": "claude",
            "status": "ok",
            "account_id": "claude-leizhang0121@gmail.com",
            "windows": {
                "5h": {"remaining_percent": 95, "reset_at": "2026-08-20T08:00:00Z"},
                "1week": {"remaining_percent": 97, "reset_at": "2026-08-25T12:00:00Z"},
            },
        }
        metadata = {
            "account_id": "claude-leizhang0121@gmail.com",
            "email": "leizhang0121@gmail.com",
            "name": None,
            "auth_last_refresh": "2026-08-20T07:08:00Z",
            "auth_path": "token_cache_v2",
            "digest": "new-auth-digest",
            "plan_name": "Max",
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            known_auth_path = Path(temp_dir) / "known_auth.json"
            with mock.patch.object(
                quota_reporters,
                "post_auth_pool_entry",
                return_value={"ok": True, "entry": metadata},
            ) as post_auth_pool_entry:
                result = quota_reporters.sync_current_auth_pool_entry(
                    source="claude",
                    auth_pool_url="https://quota-report-hub.vercel.app",
                    auth_pool_user_token="token",
                    auth_json_text='{"schema":"claude_credentials_v1"}',
                    metadata=metadata,
                    known_auth_path=known_auth_path,
                    quota_payload=quota_payload,
                )

        self.assertTrue(result["uploaded"])
        self.assertEqual(
            post_auth_pool_entry.call_args.kwargs["quota_payload"],
            quota_payload,
        )

    def test_sync_keeps_the_token_binding_so_the_next_probe_can_still_name_the_account(self):
        # A hub-fetch install records which account a token belongs to (the fingerprint), because
        # the CLI's own identity record is not touched by an install. The sync that follows used to
        # rewrite the whole entry without it, so the next probe saw an unknown token, reported "claude
        # auth email unavailable", and never reached the sync that would have put the binding back.
        credentials = {"claudeAiOauth": {"accessToken": "AT-served-by-hub", "refreshToken": "", "expiresAt": 1794390321620}}
        fingerprint = quota_reporters.access_token_fingerprint(credentials, "claude")
        metadata = {
            "account_id": "claude-owner@example.com",
            "email": "owner@example.com",
            "name": None,
            "auth_last_refresh": "1794390321620",
            "auth_path": "keychain",
            "digest": "digest-1",
            "plan_name": "Max",
        }
        blob_text = json.dumps({"schema": "claude_credentials_v1", "credentials": credentials})
        with tempfile.TemporaryDirectory() as temp_dir:
            known_auth_path = Path(temp_dir) / "known_auth.json"
            quota_reporters.write_known_auth_state(
                source="claude", metadata=metadata, known_auth_path=known_auth_path,
                last_uploaded_digest="digest-1", last_uploaded_account_id=metadata["account_id"],
                last_uploaded_auth_last_refresh=metadata["auth_last_refresh"],
                access_token_fingerprint=fingerprint, state_source="fetched_from_auth_pool",
            )
            # Already uploaded and recently re-uploaded: the cheapest path, which still rewrites the entry.
            with mock.patch.object(quota_reporters, "should_reupload_unchanged_auth", return_value=False):
                quota_reporters.sync_current_auth_pool_entry(
                    source="claude", auth_pool_url="https://hub", auth_pool_user_token="t",
                    auth_json_text=blob_text, metadata=metadata, known_auth_path=known_auth_path,
                )
            identity = quota_reporters.resolve_claude_installed_identity(credentials, known_auth_path)
        self.assertEqual(identity["email"], "owner@example.com")

    def test_report_current_quota_to_auth_pool_returns_error_when_post_fails(self):
        payload = {
            "source": "claude",
            "status": "ok",
            "account_id": "claude-a@example.com",
            "windows": {"5h": {"remaining_percent": 42}, "1week": None},
        }
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }

        with mock.patch.object(
            quota_guard,
            "post_auth_pool_quota",
            return_value={"ok": False, "status_code": 500, "error": "quota write failed"},
        ):
            result = quota_guard.report_current_quota_to_auth_pool(config, "claude", payload)

        self.assertFalse(result["ok"])
        self.assertFalse(result["reported"])
        self.assertEqual(result["reason"], "post_auth_pool_quota_failed")

    def test_report_current_quota_to_auth_pool_skips_incomplete_codex_windows(self):
        payload = {
            "source": "codex",
            "status": "ok",
            "account_id": "acct-1",
            "windows": {"5h": {"remaining_percent": 42}, "1week": {"remaining_percent": 80}},
        }
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }

        with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True}) as post_auth_pool_quota:
            result = quota_guard.report_current_quota_to_auth_pool(config, "codex", payload)

        self.assertFalse(result["reported"])
        self.assertEqual(result["reason"], "quota_unavailable")
        # The quota itself is unreportable, but the run still heartbeats: without it the hub cannot
        # tell this machine from one that is switched off.
        self.assertEqual(post_auth_pool_quota.call_count, 1)
        self.assertIsNone(post_auth_pool_quota.call_args.kwargs["quota_payload"])
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["heartbeat"]["status"], "ok")

    def test_report_current_quota_to_auth_pool_posts_complete_codex_week_without_five_hour(self):
        payload = {
            "source": "codex",
            "status": "ok",
            "account_id": "acct-1",
            "windows": {
                "5h": None,
                "1week": {
                    "remaining_percent": 62.0,
                    "reset_at": "2026-08-18T02:07:14Z",
                },
            },
        }
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }

        with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True}) as post_auth_pool_quota:
            result = quota_guard.report_current_quota_to_auth_pool(config, "codex", payload)

        self.assertTrue(result["reported"])
        self.assertEqual(post_auth_pool_quota.call_count, 1)
        self.assertEqual(
            post_auth_pool_quota.call_args.args,
            ("https://quota-report-hub.vercel.app", "qrp_token"),
        )
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["source"], "codex")
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["quota_payload"], payload)
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["heartbeat"]["status"], "ok")

    def test_report_current_quota_to_auth_pool_heartbeats_workspace_exhaustion_without_fake_quota(self):
        payload = {
            "source": "codex",
            "status": "error",
            "error": "codex workspace out of credits",
            "account_id": "acct-1",
            "usage_summary": {
                "credits": {
                    "has_credits": False,
                    "unlimited": False,
                    "balance": None,
                }
            },
            "windows": {"5h": None, "1week": None},
        }
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }

        with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True}) as post_auth_pool_quota:
            result = quota_guard.report_current_quota_to_auth_pool(config, "codex", payload)

        self.assertFalse(result["reported"])
        self.assertEqual(result["reason"], "quota_unavailable")
        self.assertEqual(post_auth_pool_quota.call_count, 1)
        self.assertEqual(
            post_auth_pool_quota.call_args.args,
            ("https://quota-report-hub.vercel.app", "qrp_token"),
        )
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["source"], "codex")
        self.assertIsNone(post_auth_pool_quota.call_args.kwargs["quota_payload"])
        self.assertEqual(post_auth_pool_quota.call_args.kwargs["heartbeat"]["status"], "error")
        self.assertEqual(
            post_auth_pool_quota.call_args.kwargs["heartbeat"]["error"],
            "codex workspace out of credits",
        )

    def test_report_current_quota_to_auth_pool_skips_unavailable_quota(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        payload = {
            "source": "claude",
            "status": "ok",
            "account_id": "claude-acct-1",
            "windows": {"5h": None, "1week": None},
        }

        with mock.patch.object(quota_guard, "post_auth_pool_quota") as post_auth_pool_quota:
            result = quota_guard.report_current_quota_to_auth_pool(config, "claude", payload)

        self.assertFalse(result["reported"])
        self.assertEqual(result["reason"], "quota_unavailable")
        self.assertEqual(post_auth_pool_quota.call_count, 1)
        self.assertIsNone(post_auth_pool_quota.call_args.kwargs["quota_payload"])

    def test_guard_summary_mentions_installer_when_auth_pool_config_missing(self):
        self.assertEqual(
            quota_guard.format_quota_report({"ok": True, "reported": False, "reason": "missing_auth_pool_config"}),
            "auth pool not configured (run install_quota_guard.py)",
        )
        self.assertEqual(
            quota_guard.format_auth_pool_sync(
                {
                    "codex": {"ok": True, "uploaded": False, "reason": "missing_auth_pool_config"},
                    "claude": {"ok": True, "uploaded": False, "reason": "missing_auth_pool_config"},
                }
            ),
            "codex auth pool not configured (run install_quota_guard.py); "
            "claude auth pool not configured (run install_quota_guard.py)",
        )

    def test_auth_pool_sync_line_names_the_failure_reason(self):
        """A bare "failed" is unreadable in the guard log — it was the single most common claude
        state there while telling nobody what went wrong."""
        line = quota_guard.format_auth_pool_sync(
            {
                "codex": {"ok": True, "uploaded": True},
                "claude": {"ok": False, "uploaded": False, "reason": "upload_auth_pool_entry_failed",
                           "entry": {"ok": False, "error": "http 502"}},
            }
        )
        self.assertEqual(line, "codex uploaded; claude failed (upload_auth_pool_entry_failed: http 502)")

    def test_auth_pool_sync_line_flags_a_strip_that_did_not_take(self):
        line = quota_guard.format_auth_pool_sync(
            {
                "codex": {"ok": True, "uploaded": True, "local_refresh_token_stripped": {"stripped": True}},
                "claude": {"ok": True, "uploaded": True, "local_refresh_token_stripped": {
                    "stripped": False, "reason": "strip_not_sticking", "unstripped_stores": ["token_cache_v2"]}},
            }
        )
        self.assertEqual(line, "codex uploaded; claude uploaded [local RT still live: token_cache_v2]")

    def test_current_codex_payload_persists_same_account_refresh_and_strips_secret(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            old_auth = {
                "last_refresh": "2026-04-22T00:00:00Z",
                "tokens": {
                    "account_id": "acct-1",
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "id_token": self._jwt({"email": "a@example.com"}),
                },
            }
            refreshed_auth = {
                "last_refresh": "2026-04-22T01:00:00Z",
                "tokens": {
                    "account_id": "acct-1",
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "id_token": self._jwt({"email": "a@example.com"}),
                },
            }
            auth_path.write_text(json.dumps(old_auth), encoding="utf-8")
            probe_payload = {
                "source": "codex",
                "status": "ok",
                "account_id": "a@example.com",
                "auth_last_refresh": "2026-04-22T00:00:00Z",
                "windows": {
                    "5h": {"remaining_percent": 42, "reset_at": "2026-04-22T15:00:00Z"},
                    "1week": {"remaining_percent": 80, "reset_at": "2026-04-28T15:00:00Z"},
                },
                "refresh_capture": {
                    "delta": {"refreshed": True},
                    "refreshed_metadata": {
                        "account_id": "a@example.com",
                        "auth_last_refresh": "2026-04-22T01:00:00Z",
                        "digest": "digest-2",
                        "email": "a@example.com",
                    },
                    "refreshed_auth_json": json.dumps(refreshed_auth),
                },
            }

            with mock.patch.object(quota_guard, "probe_codex", return_value=probe_payload) as probe_codex:
                payload = quota_guard.current_codex_payload(auth_path)

            probe_codex.assert_called_once_with(auth_path, capture_refreshed_auth=True)
            stored_auth = json.loads(auth_path.read_text(encoding="utf-8"))
            self.assertEqual(stored_auth["last_refresh"], "2026-04-22T01:00:00Z")
            self.assertEqual(stored_auth["tokens"]["refresh_token"], "refresh-2")
            self.assertEqual(payload["auth_last_refresh"], "2026-04-22T01:00:00Z")
            self.assertEqual(payload["local_auth_refresh"]["written"], True)
            self.assertNotIn("refreshed_auth_json", payload["refresh_capture"])

    def test_codex_returns_from_a_healthy_shared_account_only_to_an_advertised_owner_account(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth = base / "known_auth.json"
            shared = "shared@example.com"
            private = "private@example.com"
            live_auth.write_text(json.dumps({"tokens": {"account_id": "old"}}))
            known_auth.write_text(json.dumps({"sources": {"codex": {
                "state_source": "fetched_from_auth_pool", "account_id": shared,
            }}}))
            config = {"auth_pool_url": "https://hub.example", "auth_pool_user_token": "test"}
            payload = {
                "account_id": shared,
                "status": "ok",
                "windows": {"1week": {"remaining_percent": 85}},
            }
            options = {"owner_only_accounts": frozenset({("codex", private)})}

            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                "replacement": {"account_id": "another-shared@example.com"},
            }) as fetch:
                unchanged = quota_guard.maybe_replace_codex_auth(
                    config, payload, live_auth, known_auth, 20.0, 5.0, **options,
                )
            self.assertFalse(unchanged["replaced"])
            self.assertTrue(fetch.call_args.kwargs["owner_only"])
            self.assertEqual(json.loads(live_auth.read_text())["tokens"]["account_id"], "old")

            new_auth = json.dumps({"tokens": {
                "account_id": "new",
                "access_token": "fake-access-token",
                "id_token": self._jwt({"email": private}),
            }})
            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                "replacement": {"account_id": private, "auth_json": new_auth},
            }):
                restored = quota_guard.maybe_replace_codex_auth(
                    config, payload, live_auth, known_auth, 20.0, 5.0, **options,
                )
            self.assertTrue(restored["replaced"])
            self.assertEqual(restored["to_account_id"], private)
            self.assertEqual(live_auth.read_text(), new_auth)

    def test_maybe_replace_codex_auth_replaces_low_quota_live_auth(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            live_auth.write_text(json.dumps({"tokens": {"account_id": "current"}}), encoding="utf-8")
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 12}, "1week": {"remaining_percent": 70}},
            }

            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                "replacement": {
                    "account_id": "best",
                    "digest": "digest-best",
                    "email": "best@example.com",
                    "plan_name": "Pro",
                    "auth_json": json.dumps({"tokens": {"account_id": "best"}}),
                    "latest_report": {"remaining_5h": 88, "remaining_1week": 50},
                },
            }) as fetch_best_auth:
                with mock.patch.object(
                    quota_guard,
                    "auth_metadata",
                    return_value={
                        "digest": "digest-current",
                        "account_id": "best",
                        "auth_last_refresh": "2026-04-19T22:00:00Z",
                    },
                ):
                    with mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "digest-best"}):
                        replacement = quota_guard.maybe_replace_codex_auth(
                            config,
                            codex_payload,
                            live_auth,
                            known_auth_path,
                            threshold_percent=20.0,
                            weekly_threshold_percent=5.0,
                        )

            self.assertTrue(replacement["replaced"])
            self.assertEqual(replacement["to_account_id"], "best")
            self.assertEqual(json.loads(live_auth.read_text(encoding="utf-8"))["tokens"]["account_id"], "best")
            fetch_best_auth.assert_called_once_with(
                "https://quota-report-hub.vercel.app",
                "qrp_token",
                source="codex",
                force=False,
                current_account_id="current",
                current_quota={
                    "five_h_remaining_percent": 12.0,
                    "one_week_remaining_percent": 70.0,
                },
                exclude_account_ids=[],
                requester_id=None,
                refresh_current=False,
            )

    def test_maybe_replace_codex_auth_passes_force_fetch_to_the_hub(self):
        # The desktop refresh shortcut asks the hub to skip its rationing wait for this one fetch.
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            live_auth.write_text(json.dumps({"tokens": {"account_id": "current"}}), encoding="utf-8")
            config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 12}, "1week": {"remaining_percent": 70}},
            }
            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={"replacement": None}) as fetch_best_auth:
                quota_guard.maybe_replace_codex_auth(
                    config,
                    codex_payload,
                    live_auth,
                    base / "known_auth.json",
                    threshold_percent=20.0,
                    weekly_threshold_percent=5.0,
                    force_fetch=True,
                )
            self.assertIs(fetch_best_auth.call_args.kwargs["force"], True)

    def test_fetch_best_auth_sends_command_force_only_when_asked(self):
        def sent_body(**kwargs):
            with mock.patch("quota_reporters.urllib.request.urlopen") as urlopen, \
                    mock.patch.object(quota_reporters, "read_auth_pool_response", return_value={}):
                quota_reporters.fetch_best_auth("https://hub.example", "qrp_token", source="codex", **kwargs)
            return json.loads(urlopen.call_args.args[0].data.decode("utf-8"))

        self.assertNotIn("command", sent_body(), "the scheduled guard never forces")
        self.assertEqual(sent_body(force=True)["command"], "force")

    def test_only_the_desktop_shortcut_forces(self):
        with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
            self.assertIn(" --force ", quota_guard._desktop_shortcut_contents())
        self.assertIn(" --force", quota_guard._desktop_shortcut_windows_launcher())
        parser = quota_guard.build_parser()
        self.assertFalse(parser.parse_args([]).force)
        self.assertTrue(parser.parse_args(["--force"]).force)

    def test_maybe_replace_codex_auth_force_switch_refuses_when_current_account_not_synced(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        codex_payload = {
            "account_id": "current",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 90}},
        }

        with mock.patch.object(quota_guard, "fetch_best_auth") as fetch_best_auth:
            replacement = quota_guard.maybe_replace_codex_auth(
                config,
                codex_payload,
                Path("/tmp/auth.json"),
                Path("/tmp/known_auth.json"),
                threshold_percent=20.0,
                weekly_threshold_percent=5.0,
                force_switch=True,
                current_account_synced=False,
            )

        fetch_best_auth.assert_not_called()
        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "current_account_not_on_hub")

    def test_maybe_replace_codex_auth_force_switch_excludes_current_account_even_when_healthy(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            live_auth.write_text(json.dumps({"tokens": {"account_id": "current"}}), encoding="utf-8")
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                # Healthy quota -- the ordinary path would skip fetch_best_auth entirely and
                # return "healthy" here. force_switch must bypass that gate.
                "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 90}},
            }

            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                "replacement": {
                    "account_id": "other",
                    "digest": "digest-other",
                    "email": "other@example.com",
                    "plan_name": "Pro",
                    "auth_json": json.dumps({"tokens": {"account_id": "other"}}),
                    "latest_report": {"remaining_5h": 80, "remaining_1week": 60},
                },
            }) as fetch_best_auth:
                with mock.patch.object(
                    quota_guard,
                    "auth_metadata",
                    return_value={
                        "digest": "digest-current",
                        "account_id": "other",
                        "auth_last_refresh": "2026-04-19T22:00:00Z",
                    },
                ):
                    with mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "digest-other"}):
                        replacement = quota_guard.maybe_replace_codex_auth(
                            config,
                            codex_payload,
                            live_auth,
                            known_auth_path,
                            threshold_percent=20.0,
                            weekly_threshold_percent=5.0,
                            force_switch=True,
                            current_account_synced=True,
                        )

            self.assertTrue(replacement["replaced"])
            self.assertEqual(replacement["to_account_id"], "other")
            self.assertEqual(json.loads(live_auth.read_text(encoding="utf-8"))["tokens"]["account_id"], "other")
            fetch_best_auth.assert_called_once_with(
                "https://quota-report-hub.vercel.app",
                "qrp_token",
                source="codex",
                force=False,
                current_account_id="current",
                current_quota={
                    "five_h_remaining_percent": 90.0,
                    "one_week_remaining_percent": 90.0,
                },
                exclude_account_ids=["current"],
                requester_id=None,
                refresh_current=False,
            )

    def test_maybe_replace_codex_auth_skips_when_known_account_quota_is_unavailable(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        codex_payload = {
            "account_id": "sirui.chen@stardust.ai",
            "reporter_name": "derek@mac",
            "status": "error",
            "error": "token_count event was present but missing quota details",
            "windows": {"5h": None, "1week": None},
        }

        with mock.patch.object(quota_guard, "fetch_best_auth") as fetch_best_auth:
            replacement = quota_guard.maybe_replace_codex_auth(
                config,
                codex_payload,
                Path("/tmp/auth.json"),
                Path("/tmp/known_auth.json"),
                threshold_percent=20.0,
                weekly_threshold_percent=5.0,
            )

        fetch_best_auth.assert_not_called()
        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "healthy")

    def test_maybe_replace_codex_auth_skips_when_current_quota_is_healthy(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        codex_payload = {
            "account_id": "current",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 42}, "1week": {"remaining_percent": 70}},
        }

        with mock.patch.object(quota_guard, "fetch_best_auth") as fetch_best_auth:
            replacement = quota_guard.maybe_replace_codex_auth(
                config,
                codex_payload,
                Path("/tmp/auth.json"),
                Path("/tmp/known_auth.json"),
                threshold_percent=20.0,
                weekly_threshold_percent=5.0,
            )

        fetch_best_auth.assert_not_called()
        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "healthy")

    def test_maybe_replace_codex_auth_skips_when_best_auth_already_installed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            live_auth = Path(temp_dir) / "auth.json"
            live_auth.write_text(json.dumps({"tokens": {"account_id": "current"}}), encoding="utf-8")
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 10}, "1week": {"remaining_percent": 70}},
            }

            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                "replacement": {
                    "account_id": "current",
                    "digest": hashlib.sha256(live_auth.read_text(encoding="utf-8").encode("utf-8")).hexdigest(),
                    "auth_json": live_auth.read_text(encoding="utf-8"),
                },
            }):
                with mock.patch.object(
                    quota_guard,
                    "auth_metadata",
                    return_value={
                        "digest": hashlib.sha256(live_auth.read_text(encoding="utf-8").encode("utf-8")).hexdigest(),
                        "account_id": "current",
                        "auth_last_refresh": "2026-04-19T21:00:00Z",
                    },
                ):
                    replacement = quota_guard.maybe_replace_codex_auth(
                        config,
                        codex_payload,
                        live_auth,
                        Path(temp_dir) / "known_auth.json",
                        threshold_percent=20.0,
                        weekly_threshold_percent=5.0,
                    )

        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "best_auth_already_installed")

    def test_maybe_replace_codex_auth_refreshes_same_account_without_replacement(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            live_auth.write_text(json.dumps({"tokens": {"account_id": "current", "access_token": "old"}}), encoding="utf-8")
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 70}},
            }
            refreshed_auth = json.dumps({"tokens": {"account_id": "current", "access_token": "new"}})

            with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=True):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                    "replacement": {
                        "account_id": "current",
                        "digest": "digest-new",
                        "auth_json": refreshed_auth,
                    },
                }):
                    with mock.patch.object(
                        quota_guard,
                        "auth_metadata",
                        side_effect=[
                            {
                                "digest": "digest-old",
                                "account_id": "current",
                                "auth_last_refresh": "2026-04-19T21:00:00Z",
                            },
                            {
                                "digest": "digest-new",
                                "account_id": "current",
                                "auth_last_refresh": "2026-04-19T22:00:00Z",
                            },
                        ],
                    ):
                        with mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "digest-new"}) as write_known:
                            replacement = quota_guard.maybe_replace_codex_auth(
                                config,
                                codex_payload,
                                live_auth,
                                known_auth_path,
                                threshold_percent=20.0,
                                weekly_threshold_percent=5.0,
                            )
            stored_auth = json.loads(live_auth.read_text(encoding="utf-8"))

        self.assertFalse(replacement["replaced"])
        self.assertTrue(replacement["auth_refreshed"])
        self.assertEqual(replacement["reason"], "same_account_auth_refreshed")
        self.assertEqual(stored_auth["tokens"]["access_token"], "new")
        write_known.assert_called_once()

    def test_maybe_replace_codex_auth_keeps_current_when_refresh_falls_through_to_other_account(self):
        # Healthy account, near AT-expiry (refresh_current). If the hub can't refresh the SAME
        # account and falls through to a DIFFERENT (borrowed) account, the guard must NOT swap a
        # healthy owned account onto the borrowed one — it keeps current and defers. This is the
        # fix for endless "switched to <pool account>" churn on a host-managed (Desktop) machine.
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            live_auth.write_text(json.dumps({"tokens": {"account_id": "current", "access_token": "old"}}), encoding="utf-8")
            config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 70}},
            }
            with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=True):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                    "replacement": {
                        "account_id": "someone-else@example.com",
                        "digest": "digest-other",
                        "auth_json": json.dumps({"tokens": {"account_id": "someone-else@example.com", "access_token": "borrowed"}}),
                        "email": "someone-else@example.com",
                    },
                }):
                    replacement = quota_guard.maybe_replace_codex_auth(
                        config, codex_payload, live_auth, known_auth_path,
                        threshold_percent=20.0, weekly_threshold_percent=5.0,
                    )
            stored_auth = json.loads(live_auth.read_text(encoding="utf-8"))

        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "kept_current_refresh_deferred")
        # the local auth must be untouched — not swapped to the borrowed account
        self.assertEqual(stored_auth["tokens"]["account_id"], "current")
        self.assertEqual(stored_auth["tokens"]["access_token"], "old")

    def test_maybe_replace_codex_auth_restores_missing_local_auth_from_pool(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
            replacement_blob = json.dumps({
                "tokens": {
                    "account_id": "restored@example.com",
                    "access_token": "restored-at",
                    "refresh_token": "<disabled:hub-refresh-token>",
                }
            })
            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                "replacement": {
                    "account_id": "restored@example.com",
                    "email": "restored@example.com",
                    "auth_json": replacement_blob,
                },
            }) as fetch_best:
                with mock.patch.object(quota_guard, "auth_metadata", return_value={
                    "digest": "digest-restored",
                    "account_id": "restored@example.com",
                    "auth_last_refresh": "2026-08-11T05:00:00Z",
                }):
                    with mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "digest-restored"}) as write_known:
                        replacement = quota_guard.maybe_replace_codex_auth(
                            config,
                            None,
                            live_auth,
                            known_auth_path,
                            threshold_percent=20.0,
                            weekly_threshold_percent=5.0,
                        )
            stored_auth = json.loads(live_auth.read_text(encoding="utf-8"))

        self.assertTrue(replacement["replaced"])
        self.assertIsNone(replacement["from_account_id"])
        self.assertEqual(replacement["to_account_id"], "restored@example.com")
        self.assertEqual(stored_auth["tokens"]["account_id"], "restored@example.com")
        fetch_best.assert_called_once()
        self.assertFalse(fetch_best.call_args.kwargs["refresh_current"])
        write_known.assert_called_once()

    def test_maybe_replace_claude_auth_fetches_when_the_probe_says_logged_out(self):
        # Regression: maybe_replace_claude_auth used to return missing_stable_claude_auth for any
        # payload whose status was not "ok", which skipped the only call to /api/auth/fetch-best.
        # A hub-fetched Claude credential is AT-only, so a machine whose access token died could not
        # refresh its own way out and could not be handed a new one either -- it just went blind
        # until a human re-logged in. The Codex path has no such gate.
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True)
            known_auth_path = Path(temp_dir) / "known_auth.json"
            config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
            logged_out_payload = {
                "account_id": "claude-auth-unavailable",
                "email": None,
                "status": "error",
                "error": quota_reporters.CLAUDE_LOGGED_OUT_ERROR,
                "windows": {},
            }
            replacement_blob = json.dumps({
                "schema": "claude_credentials_v1",
                "account_id": "claude-other@example.com",
                "credentials": {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "RT"}},
            })
            with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                    "replacement": {"account_id": "claude-other@example.com", "email": "other@example.com", "auth_json": replacement_blob},
                }) as fetch:
                    with mock.patch.object(quota_guard, "install_claude_credentials", return_value={"installed": True, "active_store": "token_cache_v2"}):
                        with mock.patch.object(quota_guard, "claude_auth_blob_metadata", return_value={"digest": "d", "account_id": "claude-other@example.com", "auth_last_refresh": "2026-08-28T00:00:00Z"}):
                            with mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "d"}):
                                result = quota_guard.maybe_replace_claude_auth(
                                    config, logged_out_payload, claude_home, known_auth_path,
                                    threshold_percent=20.0, weekly_threshold_percent=5.0,
                                )

        fetch.assert_called_once()
        # A failure placeholder is not a pool account: telling the hub we hold one would have it
        # reason about -- and repair -- an account that does not exist.
        self.assertIsNone(fetch.call_args.kwargs["current_account_id"])
        self.assertTrue(result["replaced"])
        self.assertEqual(result["to_account_id"], "claude-other@example.com")

    def test_maybe_replace_claude_auth_does_not_borrow_when_the_probe_could_not_ask(self):
        # The gate removal must not turn every probe hiccup into a borrowed account: a missing
        # binary says nothing about the credential's health, so nothing is fetched -- and the run
        # log must not call it "healthy" either.
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True)
            known_auth_path = Path(temp_dir) / "known_auth.json"
            config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
            payload = {
                "account_id": "claude-missing-binary",
                "email": None,
                "status": "error",
                "error": "claude command not found",
                "windows": {},
            }
            with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None):
                with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=False):
                    with mock.patch.object(quota_guard, "fetch_best_auth") as fetch:
                        result = quota_guard.maybe_replace_claude_auth(
                            config, payload, claude_home, known_auth_path,
                            threshold_percent=20.0, weekly_threshold_percent=5.0,
                        )

        fetch.assert_not_called()
        self.assertEqual(result["reason"], "probe_unavailable")

    def test_maybe_replace_claude_auth_installs_replacement_into_every_store(self):
        # Modern Claude Code keeps its OAuth record in the encrypted token cache and
        # read_claude_oauth_credentials reads that FIRST, so a keychain-or-file-only install is
        # shadowed by the cache and the replacement never takes effect. The install must go
        # through install_claude_credentials, which writes the cache too.
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True)
            known_auth_path = Path(temp_dir) / "known_auth.json"
            config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
            # quota-low -> source_needs_replacement True -> normal replacement (refresh_current False)
            claude_payload = {
                "account_id": "claude-mine@example.com",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 5}, "1week": {"remaining_percent": 2}},
            }
            replacement_blob = json.dumps({
                "schema": "claude_credentials_v1",
                "account_id": "claude-other@example.com",
                "credentials": {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "RT"}},
            })
            with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                    "replacement": {"account_id": "claude-other@example.com", "email": "other@example.com", "auth_json": replacement_blob},
                }):
                    with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
                        with mock.patch.object(quota_guard, "install_claude_credentials", return_value={"installed": True, "active_store": "token_cache_v2"}) as install:
                            with mock.patch.object(quota_guard, "claude_auth_blob_metadata", return_value={"digest": "d", "account_id": "claude-other@example.com", "auth_last_refresh": "2026-06-15T00:00:00Z"}):
                                with mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "d"}):
                                    result = quota_guard.maybe_replace_claude_auth(
                                        config, claude_payload, claude_home, known_auth_path,
                                        threshold_percent=20.0, weekly_threshold_percent=5.0,
                                    )

        self.assertTrue(result["replaced"])
        install.assert_called_once_with({"claudeAiOauth": {"accessToken": "AT", "refreshToken": "RT"}}, claude_home)

    def test_maybe_replace_claude_auth_force_switch_refuses_when_current_account_not_synced(self):
        config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
        claude_payload = {
            "account_id": "claude-mine@example.com",
            "email": "claude-mine@example.com",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 90}},
        }
        with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None):
            with mock.patch.object(quota_guard, "fetch_best_auth") as fetch_best_auth:
                result = quota_guard.maybe_replace_claude_auth(
                    config, claude_payload, Path("/tmp/claude"), Path("/tmp/known_auth.json"),
                    threshold_percent=20.0, weekly_threshold_percent=5.0,
                    force_switch=True, current_account_synced=False,
                )

        fetch_best_auth.assert_not_called()
        self.assertFalse(result["replaced"])
        self.assertEqual(result["reason"], "current_account_not_on_hub")

    def test_maybe_replace_claude_auth_force_switch_excludes_current_account_even_when_healthy(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            claude_home.mkdir(parents=True)
            known_auth_path = Path(temp_dir) / "known_auth.json"
            config = {"auth_pool_url": "https://quota-report-hub.vercel.app", "auth_pool_user_token": "qrp_token"}
            # Healthy quota -- the ordinary path would return "healthy" without calling
            # fetch_best_auth. force_switch must bypass that gate and exclude the current account.
            claude_payload = {
                "account_id": "claude-mine@example.com",
                "email": "claude-mine@example.com",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 90}},
            }
            replacement_blob = json.dumps({
                "schema": "claude_credentials_v1",
                "account_id": "claude-other@example.com",
                "credentials": {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "RT"}},
            })
            with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                    "replacement": {"account_id": "claude-other@example.com", "email": "other@example.com", "auth_json": replacement_blob},
                }) as fetch_best_auth:
                    with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
                        with mock.patch.object(quota_guard, "install_claude_credentials", return_value={"installed": True, "active_store": "token_cache_v2"}):
                            with mock.patch.object(quota_guard, "claude_auth_blob_metadata", return_value={"digest": "d", "account_id": "claude-other@example.com", "auth_last_refresh": "2026-06-15T00:00:00Z"}):
                                with mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "d"}):
                                    result = quota_guard.maybe_replace_claude_auth(
                                        config, claude_payload, claude_home, known_auth_path,
                                        threshold_percent=20.0, weekly_threshold_percent=5.0,
                                        force_switch=True, current_account_synced=True,
                                    )

        self.assertTrue(result["replaced"])
        self.assertEqual(result["to_account_id"], "claude-other@example.com")
        fetch_best_auth.assert_called_once_with(
            "https://quota-report-hub.vercel.app",
            "qrp_token",
            source="claude",
            current_account_id="claude-mine@example.com",
            current_quota={
                "five_h_remaining_percent": 90.0,
                "one_week_remaining_percent": 90.0,
            },
            exclude_account_ids=["claude-mine@example.com"],
            requester_id=None,
            refresh_current=False,
        )

    def test_current_account_confirmed_on_hub(self):
        self.assertFalse(quota_guard.current_account_confirmed_on_hub(None))
        self.assertFalse(quota_guard.current_account_confirmed_on_hub({"ok": False, "reason": "uploaded_to_auth_pool"}))
        self.assertFalse(quota_guard.current_account_confirmed_on_hub({"ok": True, "reason": "missing_auth"}))
        self.assertFalse(quota_guard.current_account_confirmed_on_hub({"ok": True, "reason": "free_plan_excluded"}))
        self.assertTrue(quota_guard.current_account_confirmed_on_hub({"ok": True, "reason": "uploaded_to_auth_pool"}))
        self.assertTrue(quota_guard.current_account_confirmed_on_hub({"ok": True, "reason": "unchanged_auth_recently_reuploaded"}))

    def test_cli_auth_seed_state_codex(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "auth.json"
            self.assertEqual(quota_reporters.cli_auth_seed_state("codex", codex_auth_path=p)["state"], quota_reporters.SEED_STATE_NOT_LOGGED_IN)
            p.write_text(json.dumps({"tokens": {"refresh_token": "a-real-refresh-token", "account_id": "x"}}), encoding="utf-8")
            self.assertEqual(quota_reporters.cli_auth_seed_state("codex", codex_auth_path=p)["state"], quota_reporters.SEED_STATE_READY)
            p.write_text(json.dumps({"tokens": {"refresh_token": quota_reporters.STRIPPED_CODEX_REFRESH_TOKEN}}), encoding="utf-8")
            self.assertEqual(quota_reporters.cli_auth_seed_state("codex", codex_auth_path=p)["state"], quota_reporters.SEED_STATE_POOLED)

    def test_cli_auth_seed_state_claude(self):
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"refreshToken": "real"}}, "keychain")):
            self.assertEqual(quota_reporters.cli_auth_seed_state("claude")["state"], quota_reporters.SEED_STATE_READY)
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}, "keychain")):
            self.assertEqual(quota_reporters.cli_auth_seed_state("claude")["state"], quota_reporters.SEED_STATE_POOLED)
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=(None, "unavailable")):
            self.assertEqual(quota_reporters.cli_auth_seed_state("claude")["state"], quota_reporters.SEED_STATE_NOT_LOGGED_IN)

    def test_seed_guidance_lines_not_logged_in_prompts_one_time_cli_login(self):
        claude_txt = "\n".join(quota_reporters.seed_guidance_lines({"source": "claude", "state": quota_reporters.SEED_STATE_NOT_LOGGED_IN}))
        self.assertIn("claude login", claude_txt)
        self.assertIn("desktop app", claude_txt)
        self.assertIn("ONCE", claude_txt)
        codex_txt = "\n".join(quota_reporters.seed_guidance_lines({"source": "codex", "state": quota_reporters.SEED_STATE_NOT_LOGGED_IN}))
        self.assertIn("codex login", codex_txt)
        ready_txt = "\n".join(quota_reporters.seed_guidance_lines({"source": "codex", "state": quota_reporters.SEED_STATE_READY}))
        self.assertIn("seed", ready_txt.lower())

    def test_maybe_replace_codex_auth_skips_same_account_same_auth_without_server_digest(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_json = json.dumps({"tokens": {"account_id": "current", "access_token": "same"}})
            live_auth.write_text(auth_json, encoding="utf-8")
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 70}},
            }

            with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=True):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                    "replacement": {
                        "account_id": "current",
                        "auth_json": auth_json,
                    },
                }):
                    with mock.patch.object(
                        quota_guard,
                        "auth_metadata",
                        return_value={
                            "digest": hashlib.sha256(auth_json.encode("utf-8")).hexdigest(),
                            "account_id": "current",
                            "email": "current@example.com",
                            "name": None,
                            "plan_name": "Pro",
                            "auth_path": str(live_auth),
                            "auth_last_refresh": "2026-04-19T21:00:00Z",
                        },
                    ):
                        replacement = quota_guard.maybe_replace_codex_auth(
                            config,
                            codex_payload,
                            live_auth,
                            known_auth_path,
                            threshold_percent=20.0,
                            weekly_threshold_percent=5.0,
                        )

        self.assertFalse(replacement["replaced"])
        self.assertFalse(replacement.get("auth_refreshed", False))
        self.assertEqual(replacement["reason"], "best_auth_already_installed")

    def test_maybe_replace_codex_auth_prefers_auth_json_digest_over_stale_server_digest(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_json = json.dumps({"tokens": {"account_id": "current", "access_token": "same"}})
            live_auth.write_text(auth_json, encoding="utf-8")
            current_digest = hashlib.sha256(auth_json.encode("utf-8")).hexdigest()
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "current",
                "status": "ok",
                "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 70}},
            }

            with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=True):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                    "replacement": {
                        "account_id": "current",
                        "digest": "stale-server-digest",
                        "auth_json": auth_json,
                    },
                }):
                    with mock.patch.object(
                        quota_guard,
                        "auth_metadata",
                        return_value={
                            "digest": current_digest,
                            "account_id": "current",
                            "email": "current@example.com",
                            "name": None,
                            "plan_name": "Pro",
                            "auth_path": str(live_auth),
                            "auth_last_refresh": "2026-04-19T21:00:00Z",
                        },
                    ):
                        replacement = quota_guard.maybe_replace_codex_auth(
                            config,
                            codex_payload,
                            live_auth,
                            known_auth_path,
                            threshold_percent=20.0,
                            weekly_threshold_percent=5.0,
                        )

        self.assertFalse(replacement["replaced"])
        self.assertFalse(replacement.get("auth_refreshed", False))
        self.assertEqual(replacement["reason"], "best_auth_already_installed")

    def test_maybe_replace_codex_auth_returns_null_replacement_when_server_has_no_better_auth(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        codex_payload = {
            "account_id": "current",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 10}, "1week": {"remaining_percent": 70}},
        }

        with mock.patch.object(quota_guard, "fetch_best_auth", return_value={"ok": True, "replacement": None, "reason": "no_better_auth_available"}):
            replacement = quota_guard.maybe_replace_codex_auth(
                config,
                codex_payload,
                Path("/tmp/auth.json"),
                Path("/tmp/known_auth.json"),
                threshold_percent=20.0,
                weekly_threshold_percent=5.0,
            )

        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "no_better_auth_available")

    def test_maybe_replace_codex_auth_installs_owner_repair_auth_and_pins_it_for_relogin(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            original_auth = json.dumps({"tokens": {"account_id": "other"}})
            live_auth.write_text(original_auth, encoding="utf-8")
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "other",
                "status": "ok",
                "reporter_name": "derek@macbook",
                "windows": {"1week": {"remaining_percent": 29}},
            }

            repair_response = {
                "ok": True,
                "replacement": None,
                "repair_auth": {
                    "account_id": "junjie.zhou@stardust.ai",
                    "digest": "digest-repair",
                    "email": "junjie.zhou@stardust.ai",
                    "plan_name": "Team",
                    "auth_json": json.dumps({
                        "tokens": {
                            "account_id": "junjie.zhou@stardust.ai",
                            "id_token": self._jwt({
                                "email": "junjie.zhou@stardust.ai",
                                "name": "Junjie",
                                "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                            }),
                        },
                    }),
                    "latest_report": None,
                },
                "reason": "uploaded_auth_requires_reauth",
            }
            with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=True):
                with mock.patch.object(quota_guard, "fetch_best_auth", return_value=repair_response) as fetch:
                    with mock.patch.object(
                        quota_guard,
                        "install_auth_with_usage_boundary",
                        wraps=quota_guard.install_auth_with_usage_boundary,
                    ) as boundary:
                        replacement = quota_guard.maybe_replace_codex_auth(
                            config,
                            codex_payload,
                            live_auth,
                            known_auth_path,
                            threshold_percent=20.0,
                            weekly_threshold_percent=5.0,
                            usage_state=self.token_usage_state,
                        )
            installed_auth = json.loads(live_auth.read_text(encoding="utf-8"))
            known_auth = json.loads(known_auth_path.read_text(encoding="utf-8"))["sources"]["codex"]

        self.assertTrue(fetch.call_args.kwargs["refresh_current"])
        boundary.assert_called_once()
        self.assertEqual(boundary.call_args.kwargs["provider"], "codex")
        self.assertEqual(boundary.call_args.kwargs["from_account_id"], "other")
        self.assertEqual(boundary.call_args.kwargs["to_account_id"], "junjie.zhou@stardust.ai")
        self.assertFalse(replacement["replaced"])
        self.assertTrue(replacement["repair"])
        self.assertTrue(replacement["repair_required"])
        self.assertTrue(replacement["repair_installed"])
        self.assertEqual(replacement["reason"], "owner_relogin_required")
        self.assertEqual(replacement["to_account_id"], "junjie.zhou@stardust.ai")
        self.assertEqual(installed_auth["tokens"]["account_id"], "junjie.zhou@stardust.ai")
        self.assertEqual(known_auth["account_id"], "junjie.zhou@stardust.ai")
        self.assertEqual(known_auth["state_source"], "repair_auth_from_auth_pool")

    def test_maybe_replace_codex_auth_keeps_pending_owner_repair_without_fetching(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            repair_auth = {
                "last_refresh": "2026-09-21T08:00:00Z",
                "tokens": {
                    "account_id": "provider-repair",
                    "refresh_token": "rt.1.INVALIDOWNERREPAIR",
                    "access_token": "expired-access-token",
                    "id_token": self._jwt({
                        "email": "derek@stardust.ai",
                        "name": "Derek",
                        "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                    }),
                },
            }
            live_auth.write_text(json.dumps(repair_auth), encoding="utf-8")
            metadata = quota_guard.auth_metadata(live_auth)
            quota_guard.write_known_auth_state(
                source="codex",
                metadata=metadata,
                known_auth_path=known_auth_path,
                last_uploaded_digest=metadata["digest"],
                last_uploaded_account_id=metadata["account_id"],
                last_uploaded_auth_last_refresh=metadata["auth_last_refresh"],
                state_source="repair_auth_from_auth_pool",
            )
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "derek@stardust.ai",
                "status": "error",
                "error": "auth failed (401 unauthorized)",
                "windows": {"5h": None, "1week": None},
            }

            with mock.patch.object(quota_guard, "fetch_best_auth") as fetch:
                replacement = quota_guard.maybe_replace_codex_auth(
                    config,
                    codex_payload,
                    live_auth,
                    known_auth_path,
                    threshold_percent=20.0,
                    weekly_threshold_percent=5.0,
                    usage_state=self.token_usage_state,
                )

        fetch.assert_not_called()
        self.assertFalse(replacement["replaced"])
        self.assertTrue(replacement["repair_required"])
        self.assertTrue(replacement["repair_pending"])
        self.assertEqual(replacement["reason"], "owner_relogin_required")
        self.assertEqual(replacement["repair_account_id"], "derek@stardust.ai")

    def test_maybe_replace_codex_auth_does_not_reinstall_same_invalidated_account(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            live_auth = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            original_auth = {
                "tokens": {
                    "account_id": "owner@example.com",
                    "access_token": "at-only",
                    "refresh_token": "rt.1." + "A" * 32,
                    "id_token": self._jwt({"email": "owner@example.com", "sub": "owner@example.com"}),
                }
            }
            live_auth.write_text(json.dumps(original_auth), encoding="utf-8")
            config = {
                "auth_pool_url": "https://quota-report-hub.vercel.app",
                "auth_pool_user_token": "qrp_token",
            }
            codex_payload = {
                "account_id": "owner@example.com",
                "status": "error",
                "error": "auth invalidated (token_invalidated)",
                "windows": {"5h": {"remaining_percent": 0}, "1week": {"remaining_percent": 0}},
            }
            repair_auth_json = json.dumps({
                "tokens": {
                    "account_id": "owner@example.com",
                    "access_token": "new-at-only",
                    "refresh_token": "rt.1." + "B" * 32,
                }
            })

            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                "ok": True,
                "replacement": None,
                "repair_auth": {
                    "account_id": "owner@example.com",
                    "digest": "digest-repair",
                    "email": "owner@example.com",
                    "plan_name": "Team",
                    "auth_json": repair_auth_json,
                    "latest_report": {"status": "error", "error": "token_invalidated"},
                },
                "reason": "uploaded_auth_requires_reauth",
            }):
                replacement = quota_guard.maybe_replace_codex_auth(
                    config,
                    codex_payload,
                    live_auth,
                    known_auth_path,
                    threshold_percent=20.0,
                    weekly_threshold_percent=5.0,
                )

            self.assertFalse(replacement["replaced"])
            self.assertTrue(replacement["repair_required"])
            self.assertEqual(replacement["reason"], "owner_relogin_required")
            self.assertEqual(live_auth.read_text(encoding="utf-8"), json.dumps(original_auth))

    def test_uploaded_invalidated_auths_filters_by_current_viewer_rejected_refresh_tokens(self):
        status_payload = {
            "viewer_email": "derek@stardust.ai",
            "items": [
                {
                    "source": "claude",
                    "account_id": "claude-pre-sales@stardust.ai",
                    "email": "pre-sales@stardust.ai",
                    "plan_name": "Max",
                    "uploader_email": "derek@stardust.ai",
                    "reporter_name": "derek@gpu4",
                    "hostname": "gpu4",
                    "status": "error",
                    "error": "auth invalidated (token_invalidated)",
                },
                {
                    "source": "codex",
                    "account_id": "sirui.chen@stardust.ai",
                    "email": "sirui.chen@stardust.ai",
                    "plan_name": "Team",
                    "uploader_email": "derek@stardust.ai",
                    "reporter_name": "sirui@macbook",
                    "hostname": "macbook",
                    "status": "error",
                    "error": "refresh_token_rejected",
                },
                {
                    "source": "codex",
                    "account_id": "someone@stardust.ai",
                    "uploader_email": "someone@stardust.ai",
                    "status": "error",
                    "error": "refresh_token_rejected",
                },
                {
                    "source": "codex",
                    "account_id": "healthy@stardust.ai",
                    "uploader_email": "derek@stardust.ai",
                    "status": "ok",
                    "error": None,
                },
                {
                    "source": "claude",
                    "account_id": "claude-leizhang0121@gmail.com",
                    "email": "leizhang0121@gmail.com",
                    "plan_name": "Max",
                    "uploader_email": "derek@stardust.ai",
                    "status": "ok",
                    "error": None,
                    "usage_summary": {
                        "central_refresh": {
                            "attempted": True,
                            "ok": False,
                            "auth_rejected": True,
                            "status": 400,
                        }
                    },
                    "refresh_validity": {"status": "rejected"},
                },
            ],
            "archived_invalidated_items": [
                {
                    "source": "claude",
                    "account_id": "claude-leizhang0121@gmail.com",
                    "email": "leizhang0121@gmail.com",
                    "plan_name": "Max",
                    "uploader_email": "derek@stardust.ai",
                    "reporter_name": "derek@gpu4",
                    "hostname": "gpu4",
                    "status": "error",
                    "error": "claude auth invalid (authentication_error)",
                },
                {
                    "source": "claude",
                    "account_id": "claude-dead@example.com",
                    "email": "dead@example.com",
                    "plan_name": "Max",
                    "uploader_email": "derek@stardust.ai",
                    "reporter_name": "derek@gpu4",
                    "hostname": "gpu4",
                    "status": "error",
                    "error": "refresh_token_rejected",
                }
            ],
        }

        rows = quota_guard.uploaded_invalidated_auths(status_payload)

        self.assertEqual([row["account_id"] for row in rows], [
            "sirui.chen@stardust.ai",
            "claude-leizhang0121@gmail.com",
            "claude-dead@example.com",
        ])

    def test_notify_uploaded_invalidated_auths_posts_system_notification(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
            "auto_relogin_owner_auth": True,
        }
        status_payload = {
            "viewer_email": "derek@stardust.ai",
            "items": [
                {
                    "source": "claude",
                    "account_id": "claude-pre-sales@stardust.ai",
                    "email": "pre-sales@stardust.ai",
                    "plan_name": "Max",
                    "uploader_email": "derek@stardust.ai",
                    "status": "error",
                    "error": "refresh_token_rejected",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with mock.patch.object(quota_guard, "fetch_auth_pool_status", return_value=status_payload):
              with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
                with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                    with mock.patch.object(quota_guard, "gui_session_active", return_value=True):
                        with mock.patch.object(quota_guard, "launch_owner_relogin", return_value={"launched": True}) as relogin:
                            result = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0, state_path=state)

        relogin.assert_called_once_with("claude")
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "额度守护：需要重新登录")
        self.assertTrue(result["shown"])
        self.assertEqual(result["reason"], "shown")
        self.assertEqual(result["count"], 1)
        self.assertIn("pre-sales@stardust.ai", result["message"])
        self.assertIn("你上传的 auth 已失效", result["message"])

    def test_notify_uploaded_invalidated_auths_ignores_auth_invalid_without_rt_rejection(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
            "auto_relogin_owner_auth": True,
        }
        status_payload = {
            "viewer_email": "derek@stardust.ai",
            "items": [
                {
                    "source": "claude",
                    "account_id": "claude-leizhang0121@gmail.com",
                    "email": "leizhang0121@gmail.com",
                    "plan_name": "Max",
                    "uploader_email": "derek@stardust.ai",
                    "status": "error",
                    "error": "claude auth invalid (authentication_error)",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with mock.patch.object(quota_guard, "fetch_auth_pool_status", return_value=status_payload):
              with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
                with mock.patch.object(quota_guard, "show_desktop_notification") as notify:
                    with mock.patch.object(quota_guard, "launch_owner_relogin") as relogin:
                        result = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0, state_path=state)

        self.assertFalse(result["shown"])
        self.assertEqual(result["reason"], "no_uploaded_invalidated_auths")
        notify.assert_not_called()
        relogin.assert_not_called()

    def test_notify_uploaded_invalidated_auths_never_relogs_codex(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
            "auto_relogin_owner_auth": True,
            "manage_codex_auth": True,
        }
        status_payload = {
            "viewer_email": "derek@stardust.ai",
            "items": [
                {
                    "source": "codex",
                    "account_id": "derek@stardust.ai",
                    "email": "derek@stardust.ai",
                    "uploader_email": "derek@stardust.ai",
                    "status": "error",
                    "error": "refresh_token_rejected",
                }
            ],
        }

        with mock.patch.object(quota_guard, "fetch_auth_pool_status", return_value=status_payload):
          with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
            with mock.patch.object(quota_guard, "show_desktop_notification") as notify:
                with mock.patch.object(quota_guard, "launch_owner_relogin") as relogin:
                    result = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0)

        self.assertFalse(result["shown"])
        self.assertEqual(result["reason"], "no_uploaded_invalidated_auths")
        notify.assert_not_called()
        relogin.assert_not_called()

    def test_auto_relogin_helper_never_launches_codex_login(self):
        with mock.patch.object(quota_guard, "gui_session_active", return_value=True):
            with mock.patch.object(quota_guard, "launch_owner_relogin") as relogin:
                result = quota_guard.maybe_auto_relogin_owner_auths(
                    {"auto_relogin_owner_auth": True},
                    [{"source": "codex", "account_id": "derek@stardust.ai"}],
                    now_ts=1_000_000.0,
                )

        relogin.assert_not_called()
        self.assertEqual(result["reason"], "no_relogin_sources")

    def test_notify_uploaded_invalidated_auths_rate_limits_then_renotifies(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        status_payload = {
            "viewer_email": "derek@stardust.ai",
            "items": [
                {
                    "source": "claude",
                    "account_id": "claude-pre-sales@stardust.ai",
                    "email": "pre-sales@stardust.ai",
                    "plan_name": "Team",
                    "uploader_email": "derek@stardust.ai",
                    "status": "error",
                    "error": "refresh_token_rejected",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with mock.patch.object(quota_guard, "fetch_auth_pool_status", return_value=status_payload):
              with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
                with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                    first = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0, state_path=state)
                    # same invalidated set an hour later -> suppressed (no banner spam every 15 min)
                    second = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0 + 3600, state_path=state)
                    # past the 24h repeat window -> remind again
                    third = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0 + 25 * 3600, state_path=state)

        self.assertTrue(first["shown"])
        self.assertFalse(second["shown"])
        self.assertEqual(second["reason"], "recently_notified")
        self.assertTrue(third["shown"])
        self.assertEqual(notify.call_count, 2)

    def test_notify_uploaded_invalidated_auths_caps_once_per_day_even_when_set_changes(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }

        def payload(account_ids):
            return {
                "viewer_email": "derek@stardust.ai",
                "items": [
                    {
                        "source": "claude",
                        "account_id": f"claude-{account_id}",
                        "email": account_id,
                        "plan_name": "Team",
                        "uploader_email": "derek@stardust.ai",
                        "status": "error",
                        "error": "refresh_token_rejected",
                    }
                    for account_id in account_ids
                ],
            }

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with mock.patch.object(
                quota_guard,
                "fetch_auth_pool_status",
                side_effect=[payload(["a@stardust.ai", "b@stardust.ai"]), payload(["a@stardust.ai"])],
            ):
                with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                    first = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0, state_path=state)
                    # 1h later the invalidated set shrank (flap), but it's still within 24h
                    second = quota_guard.notify_uploaded_invalidated_auths(config, now=1_000_000.0 + 3600, state_path=state)

        self.assertTrue(first["shown"])
        self.assertFalse(second["shown"])
        self.assertEqual(second["reason"], "recently_notified")
        self.assertEqual(notify.call_count, 1)

    def test_maybe_replace_claude_auth_skips_custom_provider_settings(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        claude_payload = {
            "account_id": "claude-derek@stardust.ai",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 1}, "1week": {"remaining_percent": 1}},
        }

        with mock.patch.object(
            quota_guard,
            "detect_claude_custom_provider_env",
            return_value={"settings_key": "env", "env": {"ANTHROPIC_AUTH_TOKEN": "token"}},
        ):
            with mock.patch.object(quota_guard, "fetch_best_auth") as fetch_best_auth:
                replacement = quota_guard.maybe_replace_claude_auth(
                    config,
                    claude_payload,
                    Path("/tmp/claude"),
                    Path("/tmp/known_auth.json"),
                    threshold_percent=20.0,
                    weekly_threshold_percent=5.0,
                )

        fetch_best_auth.assert_not_called()
        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "unsupported_custom_provider")

    @mock.patch.object(quota_guard, "load_account_policies", return_value=(frozenset(), frozenset()))
    def test_run_guard_syncs_pool_and_fetches_replacement(self, _exclusions):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            claude_bin=None,
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}) as probe_claude_mock:
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": True}) as sync_codex_auth_pool:
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": True}) as sync_claude_auth_pool:
                            with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}) as replace_codex_auth:
                                with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}) as replace_claude_auth:
                                    with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                        result = quota_guard.run_guard(args)
        sync_codex_auth_pool.assert_called_once_with(
            "https://quota-report-hub.vercel.app",
            "qrp_token",
            auth_path=args.codex_auth_path,
            known_auth_path=args.known_auth_path,
            quota_payload={"account_id": "current"},
            upload_exclusions=frozenset(),
        )
        sync_claude_auth_pool.assert_called_once()
        self.assertIs(sync_claude_auth_pool.call_args.kwargs["probed_payload"], probe_claude_mock.return_value)
        # the freshly-probed quota is now bundled into the upload so the hub has no stale-quota gap
        self.assertEqual(
            sync_claude_auth_pool.call_args.kwargs["quota_payload"],
            {"account_id": "claude-a", "status": "ok"},
        )
        replace_codex_auth.assert_called_once()
        replace_claude_auth.assert_called_once()
        probe_claude_mock.assert_called_once_with(args.claude_home)
        self.assertEqual(result["auth_pool_sync"]["codex"], {"ok": True, "uploaded": True})
        self.assertEqual(result["auth_pool_sync"]["claude"], {"ok": True, "uploaded": True})
        self.assertEqual(result["replacement"]["codex"]["reason"], "healthy")
        self.assertEqual(result["replacement"]["claude"]["reason"], "healthy")
        self.assertIn("claude", result)
        self.assertIn("timings", result)
        self.assertIn("claude_probe", result["timings"])

    def test_run_guard_bundles_an_out_of_credits_codex_probe_with_the_upload(self):
        # 2026-09-22, hr@stardust.ai: the probe was metered but out of credits, so it was not quota
        # and was left off the upload -- and with it the hub's only evidence the re-logged-in token
        # worked. The owner kept being told to re-login the credential they had just uploaded.
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            claude_bin=None,
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        probe = {
            "account_id": "hr@stardust.ai",
            "status": "error",
            "error": "codex workspace out of credits",
            "access_token_fingerprint": "fp-new",
            "usage_summary": {"meter": {"limit_id": "codex"}, "credits": {"has_credits": False}},
            "refresh_capture": {"refreshed_auth_json": "SECRET", "delta": {"refreshed": True}},
        }
        self.assertFalse(quota_guard.quota_payload_is_reportable("codex", probe))

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value=probe):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": True}) as sync_codex:
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": True}):
                            with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                    with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                        quota_guard.run_guard(args)

        bundled = sync_codex.call_args.kwargs["quota_payload"]
        self.assertEqual(bundled["access_token_fingerprint"], "fp-new")
        self.assertEqual(bundled["usage_summary"]["meter"], {"limit_id": "codex"})
        self.assertNotIn("refreshed_auth_json", bundled["refresh_capture"], "the rotated credential never rides along")

    @mock.patch.object(quota_guard, "ensure_scheduler_registration", new=lambda *_: {"ok": True})
    @mock.patch.object(quota_guard, "load_account_policies", return_value=(frozenset(), frozenset()))
    def test_run_guard_manages_codex_auth(self, _exclusions):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            claude_bin=None,
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        codex_payload = {"account_id": "codex-a", "status": "ok"}
        codex_replacement = {"ok": True, "replaced": False, "reason": "healthy"}

        with mock.patch.object(quota_guard, "load_config", return_value=config):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value=codex_payload) as probe_codex:
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}) as sync_codex:
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": False}) as report_quota:
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value=codex_replacement) as replace_codex:
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                        with mock.patch.object(
                                            quota_guard,
                                            "stale_codex_app_server_for_auth",
                                            return_value={"stale": False, "reason": "no_stale_app_server"},
                                        ) as stale_app_server:
                                            with mock.patch.object(quota_guard, "restart_codex_app_server") as restart_app_server:
                                                result = quota_guard.run_guard(args)

        probe_codex.assert_called_once_with(args.codex_auth_path)
        sync_codex.assert_called_once()
        replace_codex.assert_called_once()
        stale_app_server.assert_called_once_with(args.codex_auth_path)
        restart_app_server.assert_not_called()
        self.assertIn(mock.call(config, "codex", codex_payload, frozenset(), scheduler_warning=None), report_quota.call_args_list)
        self.assertEqual(result["codex"], codex_payload)
        self.assertEqual(result["replacement"]["codex"], codex_replacement)

    def test_run_guard_uses_configured_replacement_thresholds(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            claude_bin=None,
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=True,
        )

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
            "threshold_percent": 33,
            "weekly_threshold_percent": 7,
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current", "status": "ok"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": False}):
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}) as replace_codex:
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}) as replace_claude:
                                        with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                            result = quota_guard.run_guard(args)

        self.assertEqual(replace_codex.call_args.args[4], 33.0)
        self.assertEqual(replace_codex.call_args.args[5], 7.0)
        self.assertEqual(replace_claude.call_args.args[4], 33.0)
        self.assertEqual(replace_claude.call_args.args[5], 7.0)
        self.assertEqual(result["threshold_percent"], 33.0)
        self.assertEqual(result["weekly_threshold_percent"], 7.0)

    def test_run_guard_skips_claude_cli_and_upload_for_custom_provider(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            claude_bin=None,
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        custom_provider = {
            "settings_key": "env",
            "env": {
                "ANTHROPIC_AUTH_TOKEN": "token",
                "ANTHROPIC_BASE_URL": "https://api.example.com",
            },
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "codex-a", "status": "ok"}):
                with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=custom_provider):
                    with mock.patch.object(quota_guard, "probe_claude") as probe_claude_mock:
                        with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": True}):
                            with mock.patch.object(quota_guard, "sync_current_claude_auth_pool") as sync_claude:
                                with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": False}):
                                    with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                        with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                            result = quota_guard.run_guard(args)

        probe_claude_mock.assert_not_called()
        sync_claude.assert_not_called()
        self.assertEqual(result["claude"]["account_id"], "claude-custom-provider")
        self.assertEqual(result["auth_pool_sync"]["claude"]["uploaded"], False)
        self.assertEqual(result["timings"]["claude_auth_pool_sync"], 0.0)

    def test_run_guard_keeps_local_codex_state_when_claude_probe_crashes(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            claude_bin=None,
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        codex_payload = {
            "source": "codex",
            "account_id": "codex-a",
            "status": "ok",
            "windows": {
                "5h": {"remaining_percent": 80, "reset_at": "2026-05-30T12:00:00Z"},
                "1week": {"remaining_percent": 70, "reset_at": "2026-06-01T12:00:00Z"},
            },
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value=codex_payload):
                with mock.patch.object(quota_guard, "probe_claude", side_effect=RuntimeError("claude exploded")):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": True}) as sync_codex:
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": False, "reason": "skipped in test"}) as sync_claude:
                            with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": True}) as report_quota:
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}) as replace_codex:
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "missing_stable_claude_auth"}) as replace_claude:
                                        with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                            result = quota_guard.run_guard(args)

        sync_codex.assert_called_once()
        sync_claude.assert_called_once()
        replace_codex.assert_called_once()
        replace_claude.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertEqual(result["codex"], codex_payload)
        self.assertEqual(result["claude"]["status"], "error")
        self.assertIn("claude probe failed", result["claude"]["error"])
        self.assertEqual(result["errors"]["claude_probe"]["reason"], "claude_probe_failed")
        self.assertEqual(report_quota.call_count, 2)

    def test_run_guard_keeps_claude_path_when_codex_sync_crashes(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            claude_bin=None,
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        claude_payload = {
            "source": "claude",
            "account_id": "claude-a",
            "status": "ok",
            "windows": {
                "5h": {"remaining_percent": 80},
                "1week": {"remaining_percent": 70},
            },
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "codex-a", "status": "ok"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value=claude_payload):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", side_effect=RuntimeError("codex sync exploded")):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": True}) as sync_claude:
                            with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": False}):
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}) as replace_claude:
                                        with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                            result = quota_guard.run_guard(args)

        sync_claude.assert_called_once()
        replace_claude.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertEqual(result["claude"], claude_payload)
        self.assertFalse(result["auth_pool_sync"]["codex"]["ok"])
        self.assertEqual(result["auth_pool_sync"]["codex"]["reason"], "codex_auth_pool_sync_failed")

    @mock.patch.object(quota_guard, "ensure_scheduler_registration", new=lambda *_: {"ok": True})
    def test_run_guard_notifies_after_successful_replacement(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=False,
            no_restart_codex_app_server=False,
        )
        claude_replacement = {
            "ok": True,
            "replaced": True,
            "to_account_id": "claude-best",
            "to_email": "best@example.com",
            "to_plan_name": "Pro",
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}) as replace_codex:
                                with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value=claude_replacement):
                                    with mock.patch.object(quota_guard, "notify_uploaded_invalidated_auths", return_value={"shown": False, "reason": "no_uploaded_invalidated_auths"}):
                                        with mock.patch.object(quota_guard, "restart_codex_app_server", return_value={"ok": True, "restarted": True}) as restart:
                                          with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
                                            with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                                                with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                                    result = quota_guard.run_guard(args)

        notify.assert_called_once()
        replace_codex.assert_called_once()
        restart.assert_not_called()
        self.assertEqual(notify.call_args.args[0], "额度守护")
        self.assertFalse(result["codex_app_server"]["restarted"])
        self.assertEqual(result["codex_app_server"]["reason"], "codex_auth_unchanged")
        self.assertEqual(result["notifications"]["codex"]["reason"], "not_replaced")
        self.assertTrue(result["notifications"]["claude"]["shown"])
        self.assertEqual(result["notifications"]["uploaded_invalidated_auths"]["reason"], "no_uploaded_invalidated_auths")

    def test_run_guard_warns_and_notifies_when_scheduler_repair_fails(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=False,
            no_restart_codex_app_server=False,
        )
        scheduler_warning = {
            "ok": False,
            "scheduler": "launchd",
            "reason": "not_registered",
            "label": "com.openai.quota-guard",
            "install_command": "python3 /repo/install_quota_guard.py --auth-pool-url https://quota-report-hub.vercel.app",
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "ensure_scheduler_registration", return_value=scheduler_warning):
                with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current"}):
                    with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                        with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                        with mock.patch.object(quota_guard, "notify_uploaded_invalidated_auths", return_value={"shown": False, "reason": "no_uploaded_invalidated_auths"}):
                                          with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
                                            with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                                                with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                                  with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True}) as report:
                                                    result = quota_guard.run_guard(args)

        # Both heartbeats carry the fault: the desktop toast below is gone once dismissed.
        self.assertEqual([call.kwargs.get("scheduler_warning") for call in report.call_args_list], [scheduler_warning, scheduler_warning])
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "额度守护：定时任务未安装")
        self.assertEqual(result["warnings"]["scheduler"], scheduler_warning)
        self.assertTrue(result["notifications"]["scheduler"]["shown"])
        self.assertIn("install_quota_guard.py", result["notifications"]["scheduler"]["message"])

    def test_ensure_scheduler_registration_installs_missing_launchd_job(self):
        missing = {
            "ok": False,
            "scheduler": "launchd",
            "reason": "not_registered",
            "label": "com.openai.quota-guard",
        }
        registered = {
            "ok": True,
            "scheduler": "launchd",
            "label": "com.openai.quota-guard",
        }

        with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
            with mock.patch.object(quota_guard, "check_scheduler_registration", side_effect=[missing, registered]) as check:
                with mock.patch.object(quota_guard, "write_plist") as write_plist:
                    with mock.patch.object(quota_guard, "load_launch_agent") as load_launch_agent:
                        result = quota_guard.ensure_scheduler_registration({"auth_pool_url": "https://hub.example.com"})

        self.assertTrue(result["ok"])
        self.assertTrue(result["installed"])
        self.assertEqual(result["initial_check"], missing)
        self.assertEqual(check.call_count, 2)
        write_plist.assert_called_once()
        load_launch_agent.assert_called_once()

    def test_ensure_scheduler_registration_installs_missing_linux_cron(self):
        missing = {"ok": False, "scheduler": "cron", "reason": "not_registered"}
        registered = {"ok": True, "scheduler": "cron", "entries": ["@reboot ...", "*/15 ..."]}

        with mock.patch.object(quota_guard.platform, "system", return_value="Linux"):
            with mock.patch.object(quota_guard, "check_scheduler_registration", side_effect=[missing, registered]):
                with mock.patch.object(quota_guard, "install_linux_crontab") as install_linux_crontab:
                    result = quota_guard.ensure_scheduler_registration({})

        self.assertTrue(result["ok"])
        self.assertTrue(result["installed"])
        install_linux_crontab.assert_called_once()

    def test_ensure_scheduler_registration_installs_missing_windows_task(self):
        missing = {"ok": False, "scheduler": "task_scheduler", "reason": "not_registered"}
        registered = {"ok": True, "scheduler": "task_scheduler", "task_name": "com.openai.quota-guard"}

        with mock.patch.object(quota_guard.platform, "system", return_value="Windows"):
            with mock.patch.object(quota_guard, "check_scheduler_registration", side_effect=[missing, registered]):
                with mock.patch.object(quota_guard, "install_windows_task_scheduler", return_value={"scheduler": "task_scheduler"}) as install_windows:
                    result = quota_guard.ensure_scheduler_registration({})

        self.assertTrue(result["ok"])
        self.assertTrue(result["installed"])
        install_windows.assert_called_once()

    def test_ensure_scheduler_registration_returns_warning_when_repair_fails(self):
        missing = {
            "ok": False,
            "scheduler": "launchd",
            "reason": "not_registered",
            "install_command": "python3 install_quota_guard.py",
        }

        with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
            with mock.patch.object(quota_guard, "check_scheduler_registration", return_value=missing):
                with mock.patch.object(quota_guard, "write_plist", side_effect=RuntimeError("boom")):
                    result = quota_guard.ensure_scheduler_registration({})

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "install_failed")
        self.assertEqual(result["initial_check"], missing)
        self.assertIn("boom", result["error"])

    @mock.patch.object(quota_guard, "ensure_scheduler_registration", new=lambda *_: {"ok": True})
    def test_run_guard_restarts_but_does_not_notify_after_same_account_codex_refresh(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=False,
            no_restart_codex_app_server=False,
        )
        codex_replacement = {
            "ok": True,
            "replaced": False,
            "auth_refreshed": True,
            "reason": "same_account_auth_refreshed",
            "account_id": "current",
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value=codex_replacement):
                                with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                    with mock.patch.object(quota_guard, "notify_uploaded_invalidated_auths", return_value={"shown": False, "reason": "no_uploaded_invalidated_auths"}):
                                        with mock.patch.object(quota_guard, "restart_codex_app_server", return_value={"ok": True, "restarted": True}) as restart:
                                          with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
                                            with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                                                with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                                    result = quota_guard.run_guard(args)

        notify.assert_not_called()
        restart.assert_called_once()
        self.assertTrue(result["codex_app_server"]["restarted"])
        self.assertEqual(result["codex_app_server"]["trigger"], "codex_auth_changed")
        self.assertEqual(result["notifications"]["codex"]["reason"], "not_replaced")

    def test_run_guard_restarts_codex_app_server_after_local_auth_refresh(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        codex_payload = {
            "account_id": "current",
            "status": "ok",
            "local_auth_refresh": {"written": True},
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value=codex_payload):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": False}):
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                        with mock.patch.object(quota_guard, "restart_codex_app_server", return_value={"ok": True, "restarted": True}) as restart:
                                            with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                                result = quota_guard.run_guard(args)

        restart.assert_called_once()
        self.assertTrue(result["codex_app_server"]["restarted"])
        self.assertEqual(result["codex_app_server"]["trigger"], "codex_auth_changed")

    def test_run_guard_does_not_restart_when_current_app_server_identity_is_unknown(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": True}):
                                with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False}):
                                    with mock.patch.object(
                                        quota_guard,
                                        "guard_codex_app_server_processes",
                                        return_value=[{"pid": 123, "started_at_epoch": 1.0, "args": "codex app-server"}],
                                    ):
                                        with mock.patch.object(
                                            quota_guard,
                                            "codex_app_server_activity",
                                            return_value={"status": "idle", "reason": "fresh_snapshot"},
                                        ):
                                            with mock.patch.object(quota_guard, "restart_codex_app_server") as restart:
                                                result = quota_guard.run_guard(args)

        restart.assert_not_called()
        self.assertEqual(result["codex_app_server"]["reason"], "codex_app_server_identity_unknown")
        self.assertEqual(
            result["codex_app_server"]["app_server_identity"]["reason"],
            "app_server_identity_missing",
        )

    def _run_guard_with_pending_codex_handoff(self, local_codex_pids, disk_refresh_token="none"):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "hr@stardust.ai"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False}):
                                with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False}):
                                    # What every machine but one has seen since the handoff shipped:
                                    # no activity exporter, so no snapshot.
                                    with mock.patch.object(quota_guard, "codex_app_server_activity", return_value={"status": "unknown", "reason": "snapshot_unavailable"}):
                                        with mock.patch.object(quota_guard, "known_codex_refresh_handoff", return_value={"refresh_handoff_pending": True, "account_id": "hr@stardust.ai"}):
                                            with mock.patch.object(quota_guard, "local_codex_process_pids", return_value=local_codex_pids), \
                                                    mock.patch.object(quota_guard, "local_codex_disk_refresh_token_state", return_value=disk_refresh_token):
                                                with mock.patch.object(quota_guard, "complete_codex_refresh_handoff", return_value={"ok": True}) as complete:
                                                    with mock.patch.object(quota_guard, "set_known_codex_refresh_handoff") as set_known:
                                                        result = quota_guard.run_guard(args)
        return result, complete, set_known

    def test_run_guard_completes_codex_handoff_when_no_local_codex_can_hold_the_token(self):
        # 2026-09-23: 15 of 22 pooled codex accounts had sat pending for up to a week, because the only
        # completion path needed an activity exporter no machine but one ran. With no Codex process
        # at all, nothing local can still hold the refresh token, so the hub may take it over.
        result, complete, set_known = self._run_guard_with_pending_codex_handoff([])

        complete.assert_called_once_with("https://quota-report-hub.vercel.app", "qrp_token", "hr@stardust.ai")
        set_known.assert_called_once_with(Path("/tmp/known_auth.json"), False)
        self.assertEqual(result["codex_refresh_handoff"], {"completed": True, "account_id": "hr@stardust.ai"})

    def test_run_guard_keeps_codex_handoff_pending_while_any_local_codex_runs(self):
        result, complete, _ = self._run_guard_with_pending_codex_handoff([36750])

        complete.assert_not_called()
        self.assertEqual(result["codex_refresh_handoff"], {"completed": False, "reason": "local_codex_running", "pids": [36750]})

    def test_run_guard_keeps_codex_handoff_pending_when_the_process_table_is_unreadable(self):
        result, complete, _ = self._run_guard_with_pending_codex_handoff(None)

        complete.assert_not_called()
        self.assertEqual(result["codex_refresh_handoff"]["reason"], "local_codex_inventory_unavailable")

    def test_run_guard_keeps_codex_handoff_pending_while_auth_json_holds_a_real_refresh_token(self):
        # With no process running, the next Codex to start would read this token and rotate it
        # underneath the hub.
        result, complete, _ = self._run_guard_with_pending_codex_handoff([], disk_refresh_token="real")

        complete.assert_not_called()
        self.assertEqual(result["codex_refresh_handoff"]["reason"], "local_disk_refresh_token_real")

    def test_local_codex_disk_refresh_token_state_reads_auth_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            self.assertEqual(quota_guard.local_codex_disk_refresh_token_state(auth_path), "none")
            auth_path.write_text(json.dumps({"tokens": {"access_token": "at", "refresh_token": "rt.1.REAL"}}), encoding="utf-8")
            self.assertEqual(quota_guard.local_codex_disk_refresh_token_state(auth_path), "real")
            auth_path.write_text(json.dumps({"tokens": {"access_token": "at", "refresh_token": ""}}), encoding="utf-8")
            self.assertEqual(quota_guard.local_codex_disk_refresh_token_state(auth_path), "none")

    def test_local_codex_process_pids_counts_only_this_users_codex_executables(self):
        ps_output = "\n".join([
            "36750   501 /Applications/ChatGPT.app/Contents/Resources/codex",
            "  812   501 /Users/derek/.npm/lib/node_modules/@openai/codex/vendor/aarch64-apple-darwin/codex/codex",
            "  900   501 /usr/bin/ssh",
            "  901   501 /opt/homebrew/bin/node",
            "  902     0 /usr/local/bin/codex",
            "",
        ])
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=ps_output, stderr="")
        with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
            with mock.patch.object(quota_guard, "current_process_uid", return_value=501):
                with mock.patch.object(quota_guard.subprocess, "run", return_value=completed):
                    self.assertEqual(quota_guard.local_codex_process_pids(), [36750, 812])
        failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="ps: denied")
        with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
            with mock.patch.object(quota_guard.subprocess, "run", return_value=failed):
                self.assertIsNone(quota_guard.local_codex_process_pids())

    def test_run_guard_restarts_managed_codex_after_manual_login(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        stale_check = {
            "stale": True,
            "reason": "app_server_started_before_auth",
            "auth_mtime_epoch": 1779865804.0,
            "processes": [{"pid": 123, "started_at_epoch": 1779600000.0}],
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current", "status": "ok"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": False}):
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False, "reason": "healthy"}):
                                        with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value=stale_check):
                                            with mock.patch.object(quota_guard, "restart_codex_app_server", return_value={"ok": True, "restarted": True}) as restart:
                                                result = quota_guard.run_guard(args)

        restart.assert_called_once()
        self.assertTrue(result["codex_app_server"]["restarted"])
        self.assertEqual(result["codex_app_server"]["trigger"], "auth_newer_than_app_server")
        self.assertEqual(result["codex_app_server"]["stale_check"], stale_check)

    def test_run_guard_can_disable_replacement_toasts(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value={"ok": True, "uploaded": False}):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": True}):
                                with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False}):
                                    with mock.patch.object(quota_guard, "restart_codex_app_server", return_value={"ok": True, "restarted": True}) as restart:
                                      with mock.patch.object(quota_guard, "notify_probe_failures", return_value={"shown": []}):
                                        with mock.patch.object(quota_guard, "show_desktop_notification") as notify:
                                            with mock.patch.object(quota_guard, "stale_codex_app_server_for_auth", return_value={"stale": False}):
                                                result = quota_guard.run_guard(args)

        notify.assert_not_called()
        restart.assert_called_once()
        self.assertTrue(result["codex_app_server"]["restarted"])
        self.assertEqual(result["codex_app_server"]["trigger"], "codex_auth_changed")
        self.assertEqual(result["notifications"], {})

    def test_run_guard_restarts_after_upload_installs_and_strips_codex_auth(self):
        args = mock.Mock(
            auth_pool_url="https://quota-report-hub.vercel.app",
            auth_pool_user_token="qrp_token",
            codex_auth_path=Path("/tmp/auth.json"),
            known_auth_path=Path("/tmp/known_auth.json"),
            claude_home=Path("/tmp/claude"),
            threshold_percent=20.0,
            weekly_threshold_percent=5.0,
            no_toast=True,
            no_restart_codex_app_server=False,
        )
        installed_upload = {
            "ok": True,
            "uploaded": True,
            "refreshed_auth_installed": {"installed": True},
            "local_refresh_token_stripped": {"stripped": True},
        }

        with mock.patch.object(quota_guard, "load_config", return_value={
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }):
            with mock.patch.object(quota_guard, "current_codex_payload", return_value={"account_id": "current"}):
                with mock.patch.object(quota_guard, "probe_claude", return_value={"account_id": "claude-a", "status": "ok"}):
                    with mock.patch.object(quota_guard, "sync_current_codex_auth_pool", return_value=installed_upload):
                        with mock.patch.object(quota_guard, "sync_current_claude_auth_pool", return_value={"ok": True, "uploaded": False}):
                            with mock.patch.object(quota_guard, "report_current_quota_to_auth_pool", return_value={"ok": True, "reported": False}):
                                with mock.patch.object(quota_guard, "maybe_replace_codex_auth", return_value={"ok": True, "replaced": False}):
                                    with mock.patch.object(quota_guard, "maybe_replace_claude_auth", return_value={"ok": True, "replaced": False}):
                                        with mock.patch.object(quota_guard, "restart_codex_app_server", return_value={"ok": True, "restarted": True}) as restart:
                                            result = quota_guard.run_guard(args)

        restart.assert_called_once()
        self.assertEqual(result["codex_app_server"]["trigger"], "codex_auth_changed")
        self.assertTrue(result["codex_app_server"]["restarted"])

    def test_restart_codex_app_server_does_not_stop_unmanaged_ephemeral_server(self):
        daemon_result = mock.Mock(
            returncode=1,
            stdout="",
            stderr="Error: app server is running but is not managed by codex app-server daemon",
        )

        with mock.patch.object(quota_guard, "codex_binary_for_app_server_restart", return_value="/bin/codex"):
            with mock.patch.object(quota_guard.subprocess, "run", return_value=daemon_result) as run:
                with mock.patch.object(quota_guard.os, "kill") as kill:
                    result = quota_guard.restart_codex_app_server()

        run.assert_called_once()
        kill.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertFalse(result["restarted"])
        self.assertEqual(result["reason"], "unmanaged_app_server_not_restarted")

    def test_retire_idle_unmanaged_codex_app_servers_requires_the_exact_pid_to_exit(self):
        processes = [{"pid": 123, "args": "/Applications/Codex.app/Contents/Resources/codex app-server --listen stdio://"}]
        # SIGTERM is delivered first; the following existence check observes the process gone.
        with mock.patch.object(quota_guard, "unmanaged_codex_app_server_processes", return_value=processes):
            with mock.patch.object(quota_guard.os, "kill", side_effect=[None, ProcessLookupError()]) as kill:
                result = quota_guard.retire_idle_unmanaged_codex_app_servers()

        self.assertTrue(result["ok"])
        self.assertTrue(result["retired"])
        self.assertEqual(result["reason"], "idle_unmanaged_app_server_terminated")
        self.assertEqual(kill.call_args_list[0].args, (123, quota_guard.signal.SIGTERM))
        self.assertEqual(kill.call_args_list[1].args, (123, 0))

    def test_restart_or_retire_idle_codex_app_server_only_retires_after_daemon_refusal(self):
        refusal = {"ok": False, "restarted": False, "reason": "unmanaged_app_server_not_restarted"}
        retired = {"ok": True, "retired": True, "reason": "idle_unmanaged_app_server_terminated"}
        with mock.patch.object(quota_guard, "restart_codex_app_server", return_value=refusal):
            with mock.patch.object(quota_guard, "retire_idle_unmanaged_codex_app_servers", return_value=retired) as retire:
                result = quota_guard.restart_or_retire_idle_codex_app_server()

        retire.assert_called_once()
        self.assertTrue(result["retired"])
        self.assertEqual(result["daemon_restart"], refusal)

    def test_restart_codex_app_server_does_not_stop_server_when_standalone_install_missing(self):
        daemon_result = mock.Mock(
            returncode=1,
            stdout="",
            stderr="Error: managed standalone Codex install not found at /home/derek/.codex/packages/standalone/current/codex",
        )

        with mock.patch.object(quota_guard, "codex_binary_for_app_server_restart", return_value="/bin/codex"):
            with mock.patch.object(quota_guard.subprocess, "run", return_value=daemon_result):
                with mock.patch.object(quota_guard.os, "kill") as kill:
                    result = quota_guard.restart_codex_app_server()

        kill.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertFalse(result["restarted"])
        self.assertEqual(result["reason"], "unmanaged_app_server_not_restarted")

    def test_restart_codex_app_server_augments_path_for_node_wrappers(self):
        daemon_result = mock.Mock(returncode=0, stdout="restarted", stderr="")

        with mock.patch.object(quota_guard, "codex_binary_for_app_server_restart", return_value="/opt/homebrew/bin/codex"):
            with mock.patch.dict("quota_guard.os.environ", {"PATH": "/usr/bin"}, clear=True):
                with mock.patch.object(quota_guard.subprocess, "run", return_value=daemon_result) as run:
                    result = quota_guard.restart_codex_app_server()

        run.assert_called_once()
        env = run.call_args.kwargs["env"]
        self.assertTrue(env["PATH"].startswith("/usr/bin"))
        self.assertIn("/opt/homebrew/bin", env["PATH"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["restarted"])

    def test_unmanaged_codex_app_server_pids_only_matches_listener_processes(self):
        ps_result = mock.Mock(
            returncode=0,
            stdout=(
                "  101 node /home/derek/.local/bin/codex app-server --listen unix://\n"
                "  102 /path/codex app-server proxy\n"
                "  103 node /home/derek/.local/bin/codex exec prompt\n"
                "  104 grep codex app-server --listen\n"
                "  105 /bin/bash -c ps | grep codex app-server --listen\n"
                "  106 /usr/sbin/tailscaled be-child ssh --cmd=codex app-server --listen\n"
            ),
            stderr="",
        )

        with mock.patch.object(quota_guard.platform, "system", return_value="Linux"):
            with mock.patch.object(quota_guard.subprocess, "run", return_value=ps_result):
                with mock.patch.object(quota_guard.os, "getpid", return_value=999):
                    with mock.patch.object(quota_guard.Path, "home", return_value=Path("/home/derek")):
                        self.assertEqual(quota_guard.unmanaged_codex_app_server_pids(), [101])

    def test_unmanaged_codex_app_server_pids_only_matches_current_home(self):
        ps_result = mock.Mock(
            returncode=0,
            stdout=(
                "  101 node /home/derek/.local/bin/codex app-server --listen unix://\n"
                "  102 node /home/stardust/.local/bin/codex app-server --listen unix://\n"
            ),
            stderr="",
        )

        with mock.patch.object(quota_guard.platform, "system", return_value="Linux"):
            with mock.patch.object(quota_guard.subprocess, "run", return_value=ps_result):
                with mock.patch.object(quota_guard.os, "getpid", return_value=999):
                    with mock.patch.object(quota_guard.Path, "home", return_value=Path("/home/derek")):
                        self.assertEqual(quota_guard.unmanaged_codex_app_server_pids(), [101])

    def test_unmanaged_codex_app_server_pids_matches_listener_with_codex_flags(self):
        ps_result = mock.Mock(
            returncode=0,
            stdout=(
                "  101 node /home/derek/.local/bin/codex -c features.code_mode_host=true app-server --listen unix://\n"
                "  102 /home/derek/.local/bin/codex -c features.code_mode_host=true app-server proxy\n"
                "  103 node /home/stardust/.local/bin/codex -c features.code_mode_host=true app-server --listen unix://\n"
            ),
            stderr="",
        )

        with mock.patch.object(quota_guard.platform, "system", return_value="Linux"):
            with mock.patch.object(quota_guard.subprocess, "run", return_value=ps_result):
                with mock.patch.object(quota_guard.os, "getpid", return_value=999):
                    with mock.patch.object(quota_guard.Path, "home", return_value=Path("/home/derek")):
                        self.assertEqual(quota_guard.unmanaged_codex_app_server_pids(), [101])

    def test_unmanaged_codex_app_server_pids_detects_current_users_bundled_app_server(self):
        ps_result = mock.Mock(
            returncode=0,
            stdout=(
                "  101 25:00 501 /Applications/ChatGPT.app/Contents/Resources/codex -c features.code_mode_host=true app-server --analytics-default-enabled\n"
                "  102 25:00 501 /Applications/ChatGPT.app/Contents/Resources/codex app-server --listen stdio://\n"
                "  103 25:00 502 /Applications/ChatGPT.app/Contents/Resources/codex -c features.code_mode_host=true app-server --analytics-default-enabled\n"
                "  104 25:00 501 /Applications/ChatGPT.app/Contents/Resources/codex app-server proxy\n"
                "  105 25:00 501 /Applications/ChatGPT.app/Contents/Resources/codex-code-mode-host\n"
            ),
            stderr="",
        )

        with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
            with mock.patch.object(quota_guard.subprocess, "run", return_value=ps_result):
                with mock.patch.object(quota_guard.os, "getpid", return_value=999):
                    with mock.patch.object(quota_guard.os, "getuid", return_value=501):
                        with mock.patch.object(quota_guard.Path, "home", return_value=Path("/Users/derek")):
                            self.assertEqual(quota_guard.unmanaged_codex_app_server_pids(), [101, 102])

    def test_unmanaged_codex_app_server_processes_ignores_ps_permission_error(self):
        with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
            with mock.patch.object(quota_guard.subprocess, "run", side_effect=PermissionError("Operation not permitted")):
                self.assertEqual(quota_guard.unmanaged_codex_app_server_processes(), [])

    def test_stale_codex_app_server_detects_bundled_app_server_after_manual_login(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            auth_path.write_text("{}", encoding="utf-8")
            os.utime(auth_path, (2000, 2000))

            ps_result = mock.Mock(
                returncode=0,
                stdout=(
                    "  101 25:00 501 /Applications/ChatGPT.app/Contents/Resources/codex -c features.code_mode_host=true app-server --analytics-default-enabled\n"
                ),
                stderr="",
            )

            with mock.patch.object(quota_guard.platform, "system", return_value="Darwin"):
                with mock.patch.object(quota_guard.subprocess, "run", return_value=ps_result):
                    with mock.patch.object(quota_guard.os, "getpid", return_value=999):
                        with mock.patch.object(quota_guard.os, "getuid", return_value=501):
                            with mock.patch.object(quota_guard.time, "time", return_value=3000):
                                with mock.patch.object(quota_guard.Path, "home", return_value=Path("/Users/derek")):
                                    stale = quota_guard.stale_codex_app_server_for_auth(auth_path)

        self.assertTrue(stale["stale"])
        self.assertEqual(stale["reason"], "app_server_started_before_auth")

    def test_stale_codex_app_server_detects_running_server_when_auth_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            auth_path = Path(temp_dir) / "auth.json"
            processes = [
                {
                    "pid": 101,
                    "started_at_epoch": 1779600000.0,
                    "etimes_seconds": 600,
                    "args": "node /home/derek/.local/bin/codex app-server --listen unix://",
                }
            ]

            with mock.patch.object(quota_guard, "unmanaged_codex_app_server_processes", return_value=processes):
                stale = quota_guard.stale_codex_app_server_for_auth(auth_path)

        self.assertTrue(stale["stale"])
        self.assertEqual(stale["reason"], "auth_missing_app_server_running")
        self.assertEqual(stale["processes"], processes)

    def test_quota_guard_parser_supports_skip_self_update(self):
        parser = quota_guard.build_parser()
        args = parser.parse_args(["--skip-self-update"])

        self.assertTrue(args.skip_self_update)

    def test_quota_guard_parser_offers_codex_auth_management(self):
        parser = quota_guard.build_parser()

        with self.assertRaises(SystemExit):
            parser.parse_args(["--seed", "codex"])
        args = parser.parse_args(["--codex-auth-path", "/tmp/auth.json", "--no-restart-codex-app-server"])
        self.assertEqual(args.codex_auth_path, Path("/tmp/auth.json"))
        self.assertTrue(args.no_restart_codex_app_server)

    def test_format_guard_summary_is_compact_and_human_readable(self):
        result = self._sample_guard_result()

        summary = quota_guard.format_guard_summary(result)

        self.assertIn("Quota guard: OK", summary)
        self.assertIn("Codex: ok derek@preseen.ai | 5H 86% | 1week 6% | quota reported | replacement healthy", summary)
        self.assertIn("Claude: ok claude-leizhang0121@gmail.com | 5H 0% -> 2026-06-10T02:38:36Z | 1week n/a | quota reported | replacement healthy", summary)
        self.assertIn("Auth pool: codex unchanged_auth_recently_reuploaded; claude server_kept_newer_auth", summary)
        self.assertIn("Codex app-server: not restarted (codex_auth_unchanged)", summary)
        self.assertLessEqual(len(summary.splitlines()), 10)
        self.assertNotIn('"refresh_capture"', summary)

    def test_format_guard_summary_shows_self_update_failure(self):
        result = self._sample_guard_result()
        result["self_update"] = {
            "ok": False,
            "updated": False,
            "error": "HTTP Error 403: rate limit exceeded",
        }

        summary = quota_guard.format_guard_summary(result)

        self.assertIn("Self update: failed (HTTP Error 403: rate limit exceeded)", summary)
        self.assertNotIn("Self update: ok", summary)

    def test_quota_guard_main_skips_self_update_when_config_disables_it(self):
        args = quota_guard.build_parser().parse_args([])

        with mock.patch.object(sys, "argv", ["quota_guard.py", "--json"]):
            with mock.patch.object(quota_guard, "load_config", return_value={"disable_self_update": True}):
                with mock.patch.object(
                    quota_guard,
                    "self_update_skill",
                    return_value={"ok": True, "updated": False, "reason": "called"},
                ) as self_update_skill:
                    with mock.patch.object(quota_guard, "run_guard", return_value={"ok": True, "timings": {}}) as run_guard:
                        with io.StringIO() as output:
                            with contextlib.redirect_stdout(output):
                                quota_guard.main()
                            result = json.loads(output.getvalue())

        self_update_skill.assert_not_called()
        run_guard.assert_called_once()
        self.assertEqual(run_guard.call_args.args[0].claude_home, args.claude_home)
        self.assertEqual(result["self_update"]["reason"], "skipped")

    def test_quota_guard_main_prints_summary_by_default_and_json_when_requested(self):
        guard_result = self._sample_guard_result()

        with mock.patch.object(sys, "argv", ["quota_guard.py", "--skip-self-update"]):
            with mock.patch.object(quota_guard, "load_config", return_value={}):
                with mock.patch.object(quota_guard, "run_guard", return_value=json.loads(json.dumps(guard_result))):
                    with io.StringIO() as output:
                        with contextlib.redirect_stdout(output):
                            quota_guard.main()
                        summary_output = output.getvalue()

        self.assertTrue(summary_output.startswith("Quota guard: OK"))
        self.assertIn("Codex: ok derek@preseen.ai", summary_output)
        self.assertNotIn('"codex"', summary_output)

        with mock.patch.object(sys, "argv", ["quota_guard.py", "--skip-self-update", "--json"]):
            with mock.patch.object(quota_guard, "load_config", return_value={}):
                with mock.patch.object(quota_guard, "run_guard", return_value=json.loads(json.dumps(guard_result))):
                    with io.StringIO() as output:
                        with contextlib.redirect_stdout(output):
                            quota_guard.main()
                        json_output = output.getvalue()

        parsed = json.loads(json_output)
        self.assertEqual(parsed["codex"]["account_id"], "derek@preseen.ai")
        self.assertEqual(parsed["self_update"]["reason"], "skipped")

    def _sample_guard_result(self):
        return {
            "ok": True,
            "threshold_percent": 20.0,
            "weekly_threshold_percent": 5.0,
            "codex": {
                "source": "codex",
                "status": "ok",
                "account_id": "derek@preseen.ai",
                "windows": {
                    "5h": {"remaining_percent": 86, "reset_at": "2026-06-10T04:33:37Z"},
                    "1week": {"remaining_percent": 6, "reset_at": "2026-06-11T00:30:03Z"},
                },
                "refresh_capture": {"refreshed_auth_json": "secret"},
            },
            "claude": {
                "source": "claude",
                "status": "ok",
                "account_id": "claude-leizhang0121@gmail.com",
                "windows": {
                    "5h": {"remaining_percent": 0, "reset_at": "2026-06-10T02:38:36Z"},
                    "1week": None,
                },
            },
            "auth_pool_sync": {
                "codex": {"ok": True, "uploaded": False, "reason": "unchanged_auth_recently_reuploaded"},
                "claude": {"ok": True, "uploaded": False, "reason": "server_kept_newer_auth"},
            },
            "quota_report": {
                "codex": {"ok": True, "reported": True},
                "claude": {"ok": True, "reported": True},
            },
            "replacement": {
                "codex": {"ok": True, "replaced": False, "reason": "healthy"},
                "claude": {"ok": True, "replaced": False, "reason": "healthy"},
            },
            "codex_app_server": {"restarted": False, "reason": "codex_auth_unchanged"},
            "notifications": {},
            "errors": {},
            "timings": {"total": 8.734, "process_total": 8.734, "self_update": 0.0},
            "self_update": {"ok": True, "updated": False, "reason": "skipped"},
        }

    def test_quota_reporters_adds_macos_proxy_and_cert_defaults(self):
        proxy_output = (
            "<dictionary> {\n"
            "  HTTPEnable : 1\n"
            "  HTTPProxy : 127.0.0.1\n"
            "  HTTPPort : 7890\n"
            "  HTTPSEnable : 1\n"
            "  HTTPSProxy : 127.0.0.1\n"
            "  HTTPSPort : 7891\n"
            "}\n"
        )

        def fake_exists(path):
            return str(path) == "/etc/ssl/cert.pem"

        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(quota_reporters.platform, "system", return_value="Darwin"):
                with mock.patch.object(quota_reporters.Path, "exists", fake_exists):
                    with mock.patch.object(quota_reporters.subprocess, "run", return_value=mock.Mock(stdout=proxy_output, returncode=0)):
                        quota_reporters.ensure_runtime_network_defaults()

            self.assertEqual(os.environ["SSL_CERT_FILE"], "/etc/ssl/cert.pem")
            self.assertEqual(os.environ["HTTP_PROXY"], "http://127.0.0.1:7890")
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:7891")

    def test_self_update_skill_skips_when_already_current(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            quota_guard.write_self_update_state(
                {"last_applied_sha": "sha-1"},
                state_path=state_path,
            )

            with mock.patch.object(quota_guard, "github_latest_sha", return_value="sha-1"):
                result = quota_guard.self_update_skill(
                    skill_root=Path(temp_dir) / "quota-reporter",
                    state_path=state_path,
                )

        self.assertFalse(result["updated"])
        self.assertEqual(result["reason"], "already_current")

    def test_self_update_tarball_extraction_does_not_rely_on_the_deprecated_default(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            archive_path = base / "archive.tar.gz"
            destination = base / "unpacked"
            destination.mkdir()
            content = b"self-update fixture\n"
            member = tarfile.TarInfo("quota-report-hub-sha/skills/quota-reporter/SKILL.md")
            member.size = len(content)
            with tarfile.open(archive_path, "w:gz") as archive:
                archive.addfile(member, io.BytesIO(content))

            with warnings.catch_warnings():
                warnings.simplefilter("error", DeprecationWarning)
                skill_root = quota_guard.unpack_skill_from_tarball(archive_path, destination)

        self.assertEqual(skill_root.name, "quota-reporter")

    def test_self_update_unpacks_on_a_python_without_the_extraction_filter_keyword(self):
        # macOS's /usr/bin/python3 is 3.9.6, whose extractall() has no `filter` parameter.
        def extractall_of_python_3_9_6(self, path=".", members=None, *, numeric_owner=False):
            raise AssertionError("extractall is not used")

        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            archive_path = base / "archive.tar.gz"
            destination = base / "unpacked"
            destination.mkdir()
            content = b"#!/usr/bin/env python3\n"
            member = tarfile.TarInfo("quota-report-hub-sha/skills/quota-reporter/scripts/run.py")
            member.size = len(content)
            member.mode = 0o755
            with tarfile.open(archive_path, "w:gz") as archive:
                archive.addfile(member, io.BytesIO(content))

            with mock.patch.object(tarfile.TarFile, "extractall", extractall_of_python_3_9_6):
                skill_root = quota_guard.unpack_skill_from_tarball(archive_path, destination)

            script = skill_root / "scripts" / "run.py"
            self.assertEqual(script.read_bytes(), content)
            self.assertTrue(os.access(script, os.X_OK))

    def test_self_update_refuses_archive_entries_that_are_not_plain_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            archive_path = base / "archive.tar.gz"
            destination = base / "unpacked"
            destination.mkdir()
            link = tarfile.TarInfo("quota-report-hub-sha/skills/quota-reporter/escape")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            with tarfile.open(archive_path, "w:gz") as archive:
                archive.addfile(link)

            with self.assertRaises(RuntimeError):
                quota_guard.unpack_skill_from_tarball(archive_path, destination)

    def test_github_latest_sha_falls_back_to_atom_when_api_is_rate_limited(self):
        api_error = urllib.error.HTTPError(
            "https://api.github.com/repos/callzhang/quota-report-hub/commits/main",
            403,
            "rate limit exceeded",
            {},
            None,
        )
        atom = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>tag:github.com,2008:Grit::Commit/70481803c019ce34cfc606786e3e70ecfe0d99ab</id></entry>
</feed>"""
        atom_response = mock.MagicMock()
        atom_response.__enter__.return_value.read.return_value = atom

        with mock.patch.object(quota_guard.urllib.request, "urlopen", side_effect=[api_error, atom_response]) as urlopen:
            sha = quota_guard.github_latest_sha()

        self.assertEqual(sha, "70481803c019ce34cfc606786e3e70ecfe0d99ab")
        self.assertEqual(urlopen.call_count, 2)

    def test_self_update_skill_copies_downloaded_skill_and_records_sha(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            state_path = base / "state.json"
            skill_root = base / "installed" / "quota-reporter"
            source_skill = base / "downloaded" / "skills" / "quota-reporter"
            (source_skill / "scripts").mkdir(parents=True)
            (source_skill / "SKILL.md").write_text("new skill\n", encoding="utf-8")
            (source_skill / "scripts" / "quota_guard.py").write_text("new guard\n", encoding="utf-8")
            skill_root.mkdir(parents=True)
            (skill_root / "SKILL.md").write_text("old skill\n", encoding="utf-8")

            with mock.patch.object(quota_guard, "github_latest_sha", return_value="sha-2"):
                with mock.patch.object(quota_guard, "download_github_tarball", return_value=base / "archive.tar.gz"):
                    with mock.patch.object(quota_guard, "unpack_skill_from_tarball", return_value=source_skill):
                        result = quota_guard.self_update_skill(
                            skill_root=skill_root,
                            state_path=state_path,
                        )

            state = json.loads(state_path.read_text(encoding="utf-8"))
            skill_text = (skill_root / "SKILL.md").read_text(encoding="utf-8")
            guard_text = (skill_root / "scripts" / "quota_guard.py").read_text(encoding="utf-8")

        self.assertTrue(result["updated"])
        self.assertEqual(result["to_sha"], "sha-2")
        self.assertEqual(skill_text, "new skill\n")
        self.assertEqual(guard_text, "new guard\n")
        self.assertEqual(state["last_applied_sha"], "sha-2")

    def test_maybe_replace_codex_auth_stays_put_when_codex_is_above_both_thresholds(self):
        config = {
            "auth_pool_url": "https://quota-report-hub.vercel.app",
            "auth_pool_user_token": "qrp_token",
        }
        codex_payload = {
            "account_id": "current",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 42}, "1week": {"remaining_percent": 70}},
        }

        with mock.patch.object(quota_guard, "fetch_best_auth") as fetch_best_auth:
            replacement = quota_guard.maybe_replace_codex_auth(
                config,
                codex_payload,
                Path("/tmp/auth.json"),
                Path("/tmp/known_auth.json"),
                threshold_percent=20.0,
                weekly_threshold_percent=5.0,
            )

        fetch_best_auth.assert_not_called()
        self.assertFalse(replacement["replaced"])
        self.assertEqual(replacement["reason"], "healthy")

    def test_sync_current_codex_auth_pool_reuploads_when_digest_already_uploaded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-19T21:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "refresh_token": "rt.1.REALFIXTURETOKEN",
                            "id_token": "x.eyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIiwgIm5hbWUiOiAiQSIsICJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiB7ImNoYXRncHRfcGxhbl90eXBlIjogInRlYW0ifX0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )
            digest = quota_guard.auth_metadata(auth_path)["digest"]
            known_auth_path.write_text(
                json.dumps(
                    {"sources": {"codex": {
                        "last_uploaded_account_id": "a@example.com",
                        "last_uploaded_auth_last_refresh": "2026-04-19T21:00:00Z",
                        "last_uploaded_digest": digest,
                    }}}
                )
                + "\n",
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry", return_value={"ok": True, "entry": {"account_id": "a@example.com"}}) as post_auth_pool_entry:
                result = quota_guard.sync_current_codex_auth_pool(
                    "https://quota-report-hub.vercel.app",
                    "qrp_token",
                    auth_path=auth_path,
                    known_auth_path=known_auth_path,
                )

        post_auth_pool_entry.assert_called_once()
        self.assertTrue(result["uploaded"])
        self.assertEqual(result["reason"], "reuploaded_existing_auth")

    def test_sync_current_codex_auth_pool_uploads_a_real_rt_without_spending_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "tokens": {
                            "account_id": "acct-1",
                            "refresh_token": "rt.1.REALFIXTURETOKEN",
                            "id_token": "x.eyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIn0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry", return_value={"ok": True, "entry": {"account_id": "acct-1"}}) as post_auth_pool_entry:
                result = quota_guard.sync_current_codex_auth_pool(
                    "https://quota-report-hub.vercel.app",
                    "qrp_token",
                    auth_path=auth_path,
                    known_auth_path=known_auth_path,
                    allow_rotating_upload=False,
                )

        post_auth_pool_entry.assert_called_once()
        self.assertTrue(post_auth_pool_entry.call_args.kwargs["defer_codex_refresh"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["uploaded"])

    def test_sync_current_codex_auth_pool_releases_previous_handoff_when_local_generation_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps({
                    "tokens": {
                        "account_id": "provider-b",
                        "refresh_token": "rt.1.NEWGENERATION",
                        "access_token": "AT.NEWGENERATION",
                        "id_token": "x.eyJlbWFpbCI6ICJiQGV4YW1wbGUuY29tIn0.y",
                    },
                }),
                encoding="utf-8",
            )
            known_auth_path.write_text(json.dumps({"sources": {"codex": {
                "last_uploaded_account_id": "a@stardust.ai",
                "last_uploaded_digest": "old-generation",
                "refresh_handoff_pending": True,
                "refresh_handoff_account_id": "a@stardust.ai",
            }}}) + "\n", encoding="utf-8")

            with mock.patch.object(quota_reporters, "complete_codex_refresh_handoff", return_value={"ok": True}) as complete:
                with mock.patch.object(quota_reporters, "post_auth_pool_entry", return_value={
                    "ok": True,
                    "disabled_refresh_token": True,
                    "local_auth_untouched": True,
                    "entry": {"account_id": "b@stardust.ai"},
                }) as post:
                    result = quota_guard.sync_current_codex_auth_pool(
                        "https://quota-report-hub.vercel.app",
                        "qrp_token",
                        auth_path=auth_path,
                        known_auth_path=known_auth_path,
                    )

            complete.assert_called_once_with("https://quota-report-hub.vercel.app", "qrp_token", "a@stardust.ai")
            post.assert_called_once()
            self.assertTrue(result["previous_refresh_handoff"]["completed"])
            self.assertTrue(result["local_refresh_token_stripped"]["stripped"])
            state = json.loads(known_auth_path.read_text(encoding="utf-8"))
            self.assertEqual(state["sources"]["codex"]["refresh_handoff_account_id"], "b@example.com")

    def test_sync_current_codex_auth_pool_reuploads_when_same_auth_is_still_current(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-19T21:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "refresh_token": "rt.1.REALFIXTURETOKEN",
                            "id_token": "x.eyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIiwgIm5hbWUiOiAiQSIsICJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiB7ImNoYXRncHRfcGxhbl90eXBlIjogInRlYW0ifX0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )
            digest = quota_guard.auth_metadata(auth_path)["digest"]
            known_auth_path.write_text(
                json.dumps(
                    {"sources": {"codex": {
                        "last_uploaded_account_id": "a@example.com",
                        "last_uploaded_auth_last_refresh": "2026-04-19T21:00:00Z",
                        "last_uploaded_digest": digest,
                    }}}
                )
                + "\n",
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry", return_value={"ok": True, "entry": {"account_id": "a@example.com"}}) as post_auth_pool_entry:
                result = quota_guard.sync_current_codex_auth_pool(
                    "https://quota-report-hub.vercel.app",
                    "qrp_token",
                    auth_path=auth_path,
                    known_auth_path=known_auth_path,
                )

        post_auth_pool_entry.assert_called_once()
        self.assertTrue(result["uploaded"])
        self.assertEqual(result["reason"], "reuploaded_existing_auth")

    def test_sync_current_codex_auth_pool_skips_recent_unchanged_reupload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-19T21:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "refresh_token": "rt.1.REALFIXTURETOKEN",
                            "id_token": "x.eyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIiwgIm5hbWUiOiAiQSIsICJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiB7ImNoYXRncHRfcGxhbl90eXBlIjogInRlYW0ifX0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )
            digest = quota_guard.auth_metadata(auth_path)["digest"]
            known_auth_path.write_text(
                json.dumps(
                    {"sources": {"codex": {
                        "last_uploaded_account_id": "a@example.com",
                        "last_uploaded_auth_last_refresh": "2026-04-19T21:00:00Z",
                        "last_uploaded_digest": digest,
                        "last_reuploaded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                    }}}
                )
                + "\n",
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry") as post_auth_pool_entry:
                result = quota_guard.sync_current_codex_auth_pool(
                    "https://quota-report-hub.vercel.app",
                    "qrp_token",
                    auth_path=auth_path,
                    known_auth_path=known_auth_path,
                )

        post_auth_pool_entry.assert_not_called()
        self.assertFalse(result["uploaded"])
        self.assertEqual(result["reason"], "unchanged_auth_recently_reuploaded")

    def test_sync_current_codex_auth_pool_keeps_unchanged_owner_repair_local(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-09-21T08:00:00Z",
                        "tokens": {
                            "account_id": "provider-repair",
                            "refresh_token": "rt.1.INVALIDOWNERREPAIR",
                            "access_token": "expired-access-token",
                            "id_token": self._jwt({
                                "email": "derek@stardust.ai",
                                "name": "Derek",
                                "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                            }),
                        },
                    }
                ),
                encoding="utf-8",
            )
            metadata = quota_guard.auth_metadata(auth_path)
            quota_guard.write_known_auth_state(
                source="codex",
                metadata=metadata,
                known_auth_path=known_auth_path,
                last_uploaded_digest=metadata["digest"],
                last_uploaded_account_id=metadata["account_id"],
                last_uploaded_auth_last_refresh=metadata["auth_last_refresh"],
                state_source="repair_auth_from_auth_pool",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry") as post_auth_pool_entry:
                result = quota_guard.sync_current_codex_auth_pool(
                    "https://quota-report-hub.vercel.app",
                    "qrp_token",
                    auth_path=auth_path,
                    known_auth_path=known_auth_path,
                )

        post_auth_pool_entry.assert_not_called()
        self.assertFalse(result["uploaded"])
        self.assertEqual(result["reason"], "repair_auth_pending_owner_relogin")

    def test_sync_current_codex_auth_pool_resumes_after_owner_relogin_changes_auth(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-09-21T08:00:00Z",
                        "tokens": {
                            "account_id": "provider-repair",
                            "refresh_token": "rt.1.INVALIDOWNERREPAIR",
                            "access_token": "expired-access-token",
                            "id_token": self._jwt({"email": "derek@stardust.ai"}),
                        },
                    }
                ),
                encoding="utf-8",
            )
            old_metadata = quota_guard.auth_metadata(auth_path)
            quota_guard.write_known_auth_state(
                source="codex",
                metadata=old_metadata,
                known_auth_path=known_auth_path,
                last_uploaded_digest=old_metadata["digest"],
                last_uploaded_account_id=old_metadata["account_id"],
                last_uploaded_auth_last_refresh=old_metadata["auth_last_refresh"],
                state_source="repair_auth_from_auth_pool",
            )
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-09-21T09:00:00Z",
                        "tokens": {
                            "account_id": "provider-repair",
                            "refresh_token": "rt.1.REPAIREDGENERATION",
                            "access_token": "fresh-access-token",
                            "id_token": self._jwt({"email": "derek@stardust.ai"}),
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry", return_value={
                "ok": True,
                "entry": {"account_id": "derek@stardust.ai"},
            }) as post_auth_pool_entry:
                result = quota_guard.sync_current_codex_auth_pool(
                    "https://quota-report-hub.vercel.app",
                    "qrp_token",
                    auth_path=auth_path,
                    known_auth_path=known_auth_path,
                )

        post_auth_pool_entry.assert_called_once()
        self.assertTrue(result["uploaded"])

    def test_sync_current_codex_auth_pool_skips_free_plan_uploads(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-19T21:00:00Z",
                        "tokens": {
                            "account_id": "acct-free",
                            "refresh_token": "rt.1.REALFIXTURETOKEN",
                            "id_token": "x.eyJlbWFpbCI6ICJmcmVlQGV4YW1wbGUuY29tIiwgIm5hbWUiOiAiRnJlZSIsICJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiB7ImNoYXRncHRfcGxhbl90eXBlIjogImZyZWUifX0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry") as post_auth_pool_entry:
                with mock.patch("quota_reporters.delete_auth_pool_entry", return_value={"ok": True, "deleted": True}) as delete_auth_pool_entry:
                    result = quota_guard.sync_current_codex_auth_pool(
                        "https://quota-report-hub.vercel.app",
                        "qrp_token",
                        auth_path=auth_path,
                        known_auth_path=known_auth_path,
                    )

        post_auth_pool_entry.assert_not_called()
        delete_auth_pool_entry.assert_called_once_with(
            "https://quota-report-hub.vercel.app",
            "qrp_token",
            source="codex",
            account_id="free@example.com",
        )
        self.assertFalse(result["uploaded"])
        self.assertTrue(result["deleted"])
        self.assertEqual(result["reason"], "free_plan_removed_from_auth_pool")
        self.assertEqual(result["known_auth"]["plan_name"], "Free")
        self.assertEqual(result["known_auth"]["state_source"], "free_plan_excluded")

    def test_sync_current_codex_auth_pool_uploads_when_same_account_refreshes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-19T22:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "refresh_token": "rt.1.REALFIXTURETOKEN",
                            "id_token": "x.eyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIiwgIm5hbWUiOiAiQSIsICJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiB7ImNoYXRncHRfcGxhbl90eXBlIjogInRlYW0ifX0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )
            known_auth_path.write_text(
                json.dumps(
                    {"sources": {"codex": {
                        "last_uploaded_account_id": "a@example.com",
                        "last_uploaded_auth_last_refresh": "2026-04-19T21:00:00Z",
                        "last_uploaded_digest": "old-digest",
                    }}}
                )
                + "\n",
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry", return_value={"ok": True, "entry": {"account_id": "a@example.com"}}) as post_auth_pool_entry:
                result = quota_guard.sync_current_codex_auth_pool(
                    "https://quota-report-hub.vercel.app",
                    "qrp_token",
                    auth_path=auth_path,
                    known_auth_path=known_auth_path,
                )

        post_auth_pool_entry.assert_called_once()
        self.assertTrue(result["uploaded"])
        self.assertEqual(result["known_auth"]["last_uploaded_account_id"], "a@example.com")
        self.assertEqual(result["known_auth"]["last_uploaded_auth_last_refresh"], "2026-04-19T22:00:00Z")

    def test_sync_current_codex_auth_pool_keeps_previous_uploaded_accounts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            auth_path = base / "auth.json"
            known_auth_path = base / "known_auth.json"
            auth_path.write_text(
                json.dumps(
                    {
                        "last_refresh": "2026-04-19T22:00:00Z",
                        "tokens": {
                            "account_id": "acct-1",
                            "refresh_token": "rt.1.REALFIXTURETOKEN",
                            "id_token": "x.eyJlbWFpbCI6ICJhQGV4YW1wbGUuY29tIiwgIm5hbWUiOiAiQSIsICJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOiB7ImNoYXRncHRfcGxhbl90eXBlIjogInRlYW0ifX0.y",
                        },
                    }
                ),
                encoding="utf-8",
            )
            known_auth_path.write_text(
                json.dumps(
                    {"sources": {"codex": {
                        "last_uploaded_account_id": "acct-1",
                        "last_uploaded_auth_last_refresh": "2026-04-19T21:00:00Z",
                        "last_uploaded_digest": "old-digest",
                    }}}
                )
                + "\n",
                encoding="utf-8",
            )

            with mock.patch("quota_reporters.post_auth_pool_entry", return_value={"ok": True, "entry": {"account_id": "a@example.com"}}):
                with mock.patch("quota_reporters.delete_auth_pool_entry", return_value={"ok": True, "deleted": True}) as delete_auth_pool_entry:
                    result = quota_guard.sync_current_codex_auth_pool(
                        "https://quota-report-hub.vercel.app",
                        "qrp_token",
                        auth_path=auth_path,
                        known_auth_path=known_auth_path,
                    )

        delete_auth_pool_entry.assert_not_called()
        self.assertTrue(result["uploaded"])
        self.assertNotIn("cleanup_result", result)

    def test_sync_current_claude_auth_pool_skips_when_same_auth_is_still_current(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            claude_home = base / ".claude"
            credentials_path = claude_home / ".credentials.json"
            known_auth_path = base / "known_auth.json"
            claude_home.mkdir(parents=True, exist_ok=True)
            credentials_path.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "token",
                            "refreshToken": "refresh",
                            "expiresAt": "2026-04-23T12:00:00Z",
                            "scopes": ["openid"],
                            "subscriptionType": "max",
                            "rateLimitTier": "default_claude_max_20x",
                        }
                    }
                ),
                encoding="utf-8",
            )

            blob_text = json.dumps(
                {
                    "schema": "claude_credentials_v1",
                    "account_id": "claude-derek@stardust.ai",
                    "email": "derek@stardust.ai",
                    "name": "Derek Zen",
                    "plan_name": "Max",
                    "auth_last_refresh": "1776668828033",
                    "credentials": {
                        "claudeAiOauth": {
                            "accessToken": "token",
                            "refreshToken": "refresh",
                            "expiresAt": "2026-04-23T12:00:00Z",
                            "scopes": ["openid"],
                            "subscriptionType": "max",
                            "rateLimitTier": "default_claude_max_20x",
                        }
                    },
                },
                ensure_ascii=False,
            )
            metadata = quota_guard.claude_auth_blob_metadata(blob_text)
            known_auth_path.write_text(
                json.dumps(
                    {"sources": {"claude": {
                        "last_uploaded_account_id": metadata["account_id"],
                        "last_uploaded_auth_last_refresh": metadata["auth_last_refresh"],
                        "last_uploaded_digest": metadata["digest"],
                    }}}
                )
                + "\n",
                encoding="utf-8",
            )

            payload = {
                "source": "claude",
                "account_id": metadata["account_id"],
                "email": "derek@stardust.ai",
                "name": "Derek Zen",
                "plan_name": "Max",
                "windows": {"5h": {"remaining_percent": 80}, "1week": {"remaining_percent": 60}},
            }

            with mock.patch("quota_reporters.build_claude_auth_blob", return_value=(blob_text, payload)):
                with mock.patch("quota_reporters.post_auth_pool_entry", return_value={"ok": True, "entry": {"account_id": metadata["account_id"]}}) as post_auth_pool_entry:
                    result = quota_guard.sync_current_claude_auth_pool(
                        "https://quota-report-hub.vercel.app",
                        "qrp_token",
                        claude_home=claude_home,
                        known_auth_path=known_auth_path,
                    )

        post_auth_pool_entry.assert_called_once()
        self.assertTrue(result["uploaded"])
        self.assertEqual(result["reason"], "reuploaded_existing_auth")
        self.assertNotIn("claude", result)

    def test_sync_current_claude_auth_pool_marks_server_kept_newer_auth(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            claude_home = base / ".claude"
            known_auth_path = base / "known_auth.json"
            claude_home.mkdir(parents=True, exist_ok=True)
            blob_text = json.dumps(
                {
                    "schema": "claude_credentials_v1",
                    "account_id": "claude-derek@stardust.ai",
                    "session_id": "local-session",
                    "email": "derek@stardust.ai",
                    "name": "Derek Zen",
                    "plan_name": "Max",
                    "auth_last_refresh": "1776668828033",
                    "credentials": {"claudeAiOauth": {"accessToken": "token", "refreshToken": "refresh"}},
                },
                ensure_ascii=False,
            )
            payload = {
                "source": "claude",
                "account_id": "claude-derek@stardust.ai",
                "email": "derek@stardust.ai",
                "name": "Derek Zen",
                "plan_name": "Max",
                "windows": {"5h": {"remaining_percent": 80}, "1week": {"remaining_percent": 60}},
            }
            server_entry = {
                "deduplicated": True,
                "account_id": "claude-derek@stardust.ai",
                "auth_last_refresh": "1811579760686",
                "digest": "server-newer-digest",
            }

            with mock.patch("quota_reporters.build_claude_auth_blob", return_value=(blob_text, payload)):
                with mock.patch("quota_reporters.post_auth_pool_entry", return_value={"ok": True, "entry": server_entry}):
                    result = quota_guard.sync_current_claude_auth_pool(
                        "https://quota-report-hub.vercel.app",
                        "qrp_token",
                        claude_home=claude_home,
                        known_auth_path=known_auth_path,
                    )

        self.assertFalse(result["uploaded"])
        self.assertEqual(result["reason"], "server_kept_newer_auth")
        self.assertEqual(result["known_auth"]["last_uploaded_digest"], "server-newer-digest")
        self.assertEqual(result["known_auth"]["last_uploaded_auth_last_refresh"], "1811579760686")
        self.assertEqual(result["known_auth"]["state_source"], "server_kept_newer_auth")

    def test_sync_current_claude_auth_pool_skips_free_plan_uploads(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            claude_home = base / ".claude"
            known_auth_path = base / "known_auth.json"
            claude_home.mkdir(parents=True, exist_ok=True)

            blob_text = json.dumps(
                {
                    "schema": "claude_credentials_v1",
                    "account_id": "claude-free@example.com",
                    "email": "free@example.com",
                    "name": "Free",
                    "plan_name": "Free",
                    "auth_last_refresh": "1776668828033",
                    "credentials": {
                        "claudeAiOauth": {
                            "accessToken": "token",
                            "refreshToken": "refresh",
                            "expiresAt": "2026-04-23T12:00:00Z",
                            "scopes": ["openid"],
                            "subscriptionType": "free",
                            "rateLimitTier": "default_free",
                        }
                    },
                },
                ensure_ascii=False,
            )
            payload = {
                "source": "claude",
                "account_id": "claude-free@example.com",
                "email": "free@example.com",
                "name": "Free",
                "plan_name": "Free",
                "windows": {"5h": {"remaining_percent": 80}, "1week": {"remaining_percent": 60}},
            }

            with mock.patch("quota_reporters.build_claude_auth_blob", return_value=(blob_text, payload)):
                with mock.patch("quota_reporters.post_auth_pool_entry") as post_auth_pool_entry:
                    with mock.patch("quota_reporters.delete_auth_pool_entry", return_value={"ok": True, "deleted": True}) as delete_auth_pool_entry:
                        result = quota_guard.sync_current_claude_auth_pool(
                            "https://quota-report-hub.vercel.app",
                            "qrp_token",
                            claude_home=claude_home,
                            known_auth_path=known_auth_path,
                        )

        post_auth_pool_entry.assert_not_called()
        delete_auth_pool_entry.assert_called_once_with(
            "https://quota-report-hub.vercel.app",
            "qrp_token",
            source="claude",
            account_id="claude-free@example.com",
        )
        self.assertFalse(result["uploaded"])
        self.assertTrue(result["deleted"])
        self.assertEqual(result["reason"], "free_plan_removed_from_auth_pool")
        self.assertEqual(result["known_auth"]["plan_name"], "Free")
        self.assertEqual(result["known_auth"]["state_source"], "free_plan_excluded")

    def test_install_supports_claude_statusline_settings(self):
        self.assertTrue(hasattr(install_quota_guard, "configure_claude_statusline"))
        self.assertTrue(hasattr(install_quota_guard, "CLAUDE_SETTINGS_PATH"))

    def test_claude_statusline_snapshot_preserves_previous_rate_limits_when_input_has_none(self):
        now = datetime(2026, 6, 10, 1, 0, tzinfo=timezone.utc)
        previous = {
            "captured_at": "2026-06-10T00:59:00Z",
            "rate_limits": {
                "five_hour": {"used_percentage": 25, "resets_at": int((now + timedelta(hours=2)).timestamp())},
                "seven_day": {"used_percentage": 40, "resets_at": int((now + timedelta(days=2)).timestamp())},
            },
        }
        payload = {
            "model": {"display_name": "Opus"},
            "rate_limits": None,
            "context_window": {"current_usage": None},
        }

        snapshot = claude_statusline_probe.build_snapshot(payload, previous_snapshot=previous, now=now)

        self.assertEqual(snapshot["rate_limits"], previous["rate_limits"])
        self.assertEqual(snapshot["rate_limits_source"], "previous_snapshot")
        self.assertEqual(snapshot["rate_limits_missing_reason"], "absent_before_first_api_response")

    def test_claude_statusline_snapshot_merges_partial_rate_limits_per_window(self):
        now = datetime(2026, 6, 10, 1, 0, tzinfo=timezone.utc)
        previous = {
            "rate_limits": {
                "five_hour": {"used_percentage": 70, "resets_at": int((now + timedelta(hours=1)).timestamp())},
                "seven_day": {"used_percentage": 45, "resets_at": int((now + timedelta(days=3)).timestamp())},
            },
        }
        payload = {
            "rate_limits": {
                "five_hour": {"used_percentage": 20, "resets_at": int((now + timedelta(hours=4)).timestamp())},
            },
        }

        snapshot = claude_statusline_probe.build_snapshot(payload, previous_snapshot=previous, now=now)

        self.assertEqual(snapshot["rate_limits"]["five_hour"], payload["rate_limits"]["five_hour"])
        self.assertEqual(snapshot["rate_limits"]["seven_day"], previous["rate_limits"]["seven_day"])
        self.assertEqual(snapshot["rate_limits_source"], "merged_current_and_previous")

    def test_claude_statusline_snapshot_does_not_preserve_expired_rate_limits(self):
        now = datetime(2026, 6, 10, 1, 0, tzinfo=timezone.utc)
        previous = {
            "rate_limits": {
                "five_hour": {"used_percentage": 70, "resets_at": int((now - timedelta(minutes=1)).timestamp())},
                "seven_day": {"used_percentage": 45, "resets_at": int((now - timedelta(minutes=1)).timestamp())},
            },
        }

        snapshot = claude_statusline_probe.build_snapshot({"rate_limits": None}, previous_snapshot=previous, now=now)

        self.assertIsNone(snapshot["rate_limits"])
        self.assertEqual(snapshot["rate_limits_source"], "unavailable")

    def test_install_linux_cron_uses_fifteen_minute_interval(self):
        lines = install_quota_guard.cron_lines("/usr/bin/python3", Path("/tmp/quota_guard.py"))
        self.assertTrue(lines[1].startswith("*/15 * * * * /usr/bin/python3 /tmp/quota_guard.py >> "))
        self.assertTrue(lines[1].endswith(" # quota-guard-managed"))

    def test_windows_scheduler_script_includes_startup_and_repetition_triggers(self):
        script = install_quota_guard.windows_scheduler_script(Path(r"C:\Users\derek\.agents\auth\quota-guard-run.ps1"))
        self.assertIn("New-ScheduledTaskTrigger -Once", script)
        self.assertIn("RepetitionInterval (New-TimeSpan -Minutes 15)", script)
        self.assertIn("New-ScheduledTaskTrigger -AtStartup", script)
        self.assertIn("Register-ScheduledTask -TaskName $TaskName", script)

    def test_write_windows_runner_writes_power_shell_wrapper(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            runner_path = Path(temp_dir) / "quota-guard-run.ps1"

            with mock.patch.object(install_quota_guard, "WINDOWS_RUNNER_PATH", runner_path):
                result = install_quota_guard.write_windows_runner(r"/opt/Python/python.exe", Path(r"C:\repo\quota_guard.py"))
            self.assertEqual(result, runner_path)
            content = runner_path.read_text(encoding="utf-8")
            self.assertIn("$ErrorActionPreference = 'Stop'", content)
            self.assertIn(r"& '/opt/Python/python.exe' 'C:\repo\quota_guard.py' >>", content)
            self.assertIn(str(install_quota_guard.LOG_PATH), content)
            self.assertIn(str(install_quota_guard.ERROR_LOG_PATH), content)

    def test_install_windows_task_scheduler_uses_powershell_and_writes_runner(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            runner_path = Path(temp_dir) / "quota-guard-run.ps1"
            with mock.patch.object(install_quota_guard, "WINDOWS_RUNNER_PATH", runner_path):
                with mock.patch("install_quota_guard.shutil.which", return_value="powershell.exe"):
                    with mock.patch("install_quota_guard.subprocess.run") as run_mock:
                        result = install_quota_guard.install_windows_task_scheduler(
                            r"C:\Python\python.exe",
                            Path(r"C:\repo\quota_guard.py"),
                        )
            self.assertEqual(result["scheduler"], "task_scheduler")
            self.assertEqual(result["task_name"], install_quota_guard.WINDOWS_TASK_NAME)
            self.assertTrue(runner_path.exists())
            runner_content = runner_path.read_text(encoding="utf-8")
            self.assertIn("& 'C:\\Python\\python.exe' 'C:\\repo\\quota_guard.py' >>", runner_content)
            self.assertGreaterEqual(run_mock.call_count, 1)
            first_call = run_mock.call_args_list[0][0][0]
            self.assertIn("powershell.exe", first_call[0])
            self.assertIn("-RunnerScript", first_call)
            self.assertIn(str(runner_path), first_call)

    def test_write_config_persists_auth_pool_settings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "quota-reporter.json"

            with mock.patch.object(install_quota_guard, "CONFIG_PATH", config_path):
                install_quota_guard.write_config(
                    "https://quota-report-hub.vercel.app",
                    "derek@stardust.ai",
                    "user-token",
                )

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["auth_pool_url"], "https://quota-report-hub.vercel.app")
            self.assertEqual(saved["auth_pool_user_email"], "derek@stardust.ai")
            self.assertEqual(saved["auth_pool_user_token"], "user-token")

    def test_install_quota_guard_defaults_to_hosted_hub(self):
        parser = install_quota_guard.build_parser()
        args = parser.parse_args([])
        self.assertEqual(args.auth_pool_url, "https://quota-report-hub.fly.dev/")

    def test_install_quota_guard_parser_supports_skip_install_verification(self):
        parser = install_quota_guard.build_parser()
        args = parser.parse_args(["--skip-install-verification"])
        self.assertTrue(args.skip_install_verification)

    def test_verify_linux_crontab_requires_managed_entries(self):
        with mock.patch.object(install_quota_guard.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
            with self.assertRaises(RuntimeError):
                install_quota_guard.verify_linux_crontab_registered()

    def test_run_install_verification_checks_scheduler_and_guard(self):
        worker_script = Path("/tmp/quota_guard.py")
        scheduler_result = {"ok": True, "scheduler": "cron"}
        guard_process = mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")

        with mock.patch.object(install_quota_guard, "verify_linux_crontab_registered", return_value=scheduler_result) as verify_scheduler:
            with mock.patch.object(install_quota_guard.subprocess, "run", return_value=guard_process) as run:
                result = install_quota_guard.run_install_verification("/usr/bin/python3", worker_script, "Linux")

        verify_scheduler.assert_called_once()
        # #4: install no longer passes --skip-self-update, so the freshly-installed machine pulls the
        # latest guard on its first verification run instead of waiting for the next scheduled cycle.
        run.assert_called_once_with(
            ["/usr/bin/python3", str(worker_script), "--no-toast"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result["scheduler"], scheduler_result)
        self.assertTrue(result["guard_run"]["ok"])

    def test_run_install_verification_fails_when_guard_fails(self):
        worker_script = Path("/tmp/quota_guard.py")
        guard_process = mock.Mock(returncode=1, stdout="out", stderr="err")

        with mock.patch.object(install_quota_guard, "verify_linux_crontab_registered", return_value={"ok": True}):
            with mock.patch.object(install_quota_guard.subprocess, "run", return_value=guard_process):
                with self.assertRaises(RuntimeError) as raised:
                    install_quota_guard.run_install_verification("/usr/bin/python3", worker_script, "Linux")

        self.assertIn("verification run failed", str(raised.exception))

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_parses_statusline_snapshot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "statusline-rate-limits.json"
            now = datetime.now(timezone.utc)
            snapshot_path.write_text(
                json.dumps(
                    {
                        "rate_limits": {
                            "five_hour": {"used_percentage": 9, "resets_at": int((now + timedelta(hours=3)).timestamp())},
                            "seven_day": {"used_percentage": 100, "resets_at": int((now + timedelta(days=3)).timestamp())},
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            windows = probe_claude_auth_blob.parse_statusline_snapshot(snapshot_path)

        self.assertEqual(windows["5h"]["remaining_percent"], 91.0)
        self.assertEqual(windows["1week"]["remaining_percent"], 0.0)

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_ignores_expired_statusline_snapshot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "statusline-rate-limits.json"
            now = datetime.now(timezone.utc)
            snapshot_path.write_text(
                json.dumps(
                    {
                        "rate_limits": {
                            "five_hour": {"used_percentage": 9, "resets_at": int((now - timedelta(hours=1)).timestamp())},
                            "seven_day": {"used_percentage": 32, "resets_at": int((now - timedelta(days=1)).timestamp())},
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            windows = probe_claude_auth_blob.parse_statusline_snapshot(snapshot_path)

        self.assertIsNone(windows["5h"])
        self.assertIsNone(windows["1week"])

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_ignores_partial_statusline_snapshot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "statusline-rate-limits.json"
            snapshot_path.write_text("", encoding="utf-8")
            windows = probe_claude_auth_blob.parse_statusline_snapshot(snapshot_path)

        self.assertIsNone(windows["5h"])
        self.assertIsNone(windows["1week"])

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_parses_usage_screen_windows(self):
        usage_text = """
        Status   Config   Usage   Stats

        Current session
        █████                                              10% used
        Resets 9pm (America/Los_Angeles)

        Current week (all models)
        ██████████████████████████████████████████████████ 100% used
        Resets Apr 23, 12pm (America/Los_Angeles)
        """
        windows = probe_claude_auth_blob.parse_usage_windows(
            usage_text,
            now=datetime(2026, 4, 20, 20, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(windows["5h"]["remaining_percent"], 90.0)
        self.assertEqual(windows["5h"]["reset_at"], "2026-04-21T04:00:00Z")
        self.assertEqual(windows["1week"]["remaining_percent"], 0.0)
        self.assertEqual(windows["1week"]["reset_at"], "2026-04-23T19:00:00Z")

    @unittest.skipIf(probe_claude_auth_blob is None, "probe module unavailable")
    def test_probe_claude_auth_blob_report_includes_nullable_fields(self):
        with mock.patch.object(
            probe_claude_auth_blob,
            "warm_statusline_snapshot",
            return_value=({"5h": {"remaining_percent": 80}, "1week": {"remaining_percent": 50}}, None),
        ):
            report = probe_claude_auth_blob.probe_blob(
                {
                    "account_id": "claude-test@example.com",
                    "email": "test@example.com",
                    "name": "Example",
                    "plan_name": "Max",
                    "auth_last_refresh": "1776933220595",
                    "credentials": {"claudeAiOauth": {"accessToken": "token"}},
                },
                claude_bin="claude",
                timeout_seconds=1,
            )
        self.assertIn("auth_path", report)
        self.assertIsNone(report["auth_path"])
        self.assertIn("model_context_window", report)
        self.assertIsNone(report["model_context_window"])

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_materializes_cli_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "home"
            workdir = Path(temp_dir) / "workspace"
            workdir.mkdir(parents=True, exist_ok=True)
            probe_claude_auth_blob.materialize_cli_state(
                home,
                workdir,
                {
                    "claude_cli_state": {
                        "theme": "auto",
                        "projects": {},
                    }
                },
            )
            state = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(state["theme"], "auto")
        self.assertIn(str(workdir), state["projects"])
        self.assertTrue(state["projects"][str(workdir)]["hasTrustDialogAccepted"])

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_uses_fast_statusline_refresh_for_worker(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            probe_claude_auth_blob.write_settings(claude_home)
            settings = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(
            settings["statusLine"]["refreshInterval"],
            probe_claude_auth_blob.PROBE_STATUSLINE_REFRESH_SECONDS,
        )
        self.assertLess(
            settings["statusLine"]["refreshInterval"],
            45,
        )

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_summarizes_ui_noise_errors(self):
        noisy_output = (
            "\x1b]0;✳ Claude Code\x07"
            "Welcome back Derek!\n"
            "Tips for getting started\n"
            "Opus 4.7 (1M context) · Claude Max · Derek Zen\n"
        )
        summary = probe_claude_auth_blob.summarize_probe_error(noisy_output)
        self.assertEqual(summary, "claude probe reached ui but no statusline snapshot was produced")

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_strips_esc7_esc8_and_osc_noise(self):
        noisy_output = (
            "\x1b7\x1b8\x1b]11;?\x07"
            "\x1b7\x1b8\x1b]11;?\x07"
            "\x1b]0;✳ Claude Code\x07"
            "╭───ClaudeCodev2.1.122────────────────────╮\n"
            "│ Welcome back Derek! │ Tips for getting started │\n"
        )
        summary = probe_claude_auth_blob.summarize_probe_error(noisy_output)
        self.assertEqual(summary, "claude probe reached ui but no statusline snapshot was produced")

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_summarizes_flattened_ui_garbage(self):
        noisy_output = "787878╭───ClaudeCodev2.1.122────────────────╮││Tipsforgetting││WelcomebackDerek!│started│"
        summary = probe_claude_auth_blob.summarize_probe_error(noisy_output)
        self.assertEqual(summary, "claude probe reached ui but no statusline snapshot was produced")

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_summarizes_stats_page_noise(self):
        noisy_output = (
            "─────── Status Config Usage Stats Session Total cost: $0.0000 "
            "Toal duration(API):0s Total duration (wall): 11s "
            "Totalcodechanges:0lines added, 0insremove Uage:0input, 0 output,0 cachered, 0 cache write"
        )
        summary = probe_claude_auth_blob.summarize_probe_error(noisy_output)
        self.assertEqual(summary, "claude probe reached ui but no statusline snapshot was produced")

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_summarizes_authentication_errors(self):
        noisy_output = (
            "Please run /login · API Error: 401 "
            '{"type":"error","error":{"type":"authentication_error","message":"Invalid authentication credentials"}}'
        )
        summary = probe_claude_auth_blob.summarize_probe_error(noisy_output)
        self.assertEqual(summary, "claude auth invalid (authentication_error)")

    @unittest.skipIf(CLAUDE_TUI_PROBE_UNAVAILABLE, "pexpect not installed")
    def test_probe_claude_auth_blob_selects_yes_for_trust_prompt(self):
        class FakeChild:
            def __init__(self):
                self.sent = []
                self.before = ""
                self.after = "Do you trust this folder?"

            def expect(self, patterns, timeout=1):
                return 0

            def sendline(self, value):
                self.sent.append(("sendline", value))

            def send(self, value):
                self.sent.append(("send", value))

            def sendcontrol(self, value):
                pass

            def kill(self, sig):
                pass

            def close(self, force=True):
                pass

        fake_child = FakeChild()
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "home"
            workdir = Path(temp_dir) / "workspace"
            workdir.mkdir(parents=True)
            with mock.patch.object(probe_claude_auth_blob.pexpect, "spawn", return_value=fake_child):
                probe_claude_auth_blob.warm_statusline_snapshot(
                    "claude",
                    home,
                    workdir,
                    timeout_seconds=1,
                )
        self.assertIn(("send", "1\r"), fake_child.sent)

    @unittest.skipIf(probe_claude_auth_blob is None, "pexpect not installed")
    def test_probe_claude_auth_blob_prepares_local_claude_binary(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "home"
            binary = Path(temp_dir) / "claude-real"
            binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(0o755)

            prepared = probe_claude_auth_blob.prepare_claude_binary(home, str(binary))

        self.assertEqual(Path(prepared), home / ".local" / "bin" / "claude")

    @unittest.skipIf(probe_claude_auth_blob is None, "probe module unavailable")
    def test_parse_usage_windows_reads_a_window_that_has_not_started(self):
        # A window with nothing consumed prints no "resets" clause at all. Requiring one reported a
        # fully available account as "returned no usage windows" once an hour in production.
        windows = probe_claude_auth_blob.parse_usage_windows(
            "You are currently using your subscription to power your Claude Code usage\n\n"
            "Current session: 0% used\n"
            "Current week (all models): 0% used\n"
            "Current week (Fable): 0% used\n"
        )

        self.assertEqual(windows["5h"]["used_percent"], 0.0)
        self.assertEqual(windows["5h"]["remaining_percent"], 100.0)
        self.assertIsNone(windows["5h"]["reset_at"])
        self.assertEqual(windows["1week"]["used_percent"], 0.0)
        self.assertIsNone(windows["1week"]["reset_at"])

    @unittest.skipIf(probe_claude_auth_blob is None, "probe module unavailable")
    def test_parse_usage_windows_does_not_borrow_a_later_sections_reset(self):
        # The optional reset clause must not reach across into the next window's line.
        windows = probe_claude_auth_blob.parse_usage_windows(
            "Current session: 0% used\n"
            "Current week (all models): 21% used \u00b7 resets Sep 8 at 5am (America/Los_Angeles)\n"
        )

        self.assertEqual(windows["5h"]["used_percent"], 0.0)
        self.assertIsNone(windows["5h"]["reset_at"])
        self.assertEqual(windows["1week"]["used_percent"], 21.0)
        self.assertIsNotNone(windows["1week"]["reset_at"])

    @unittest.skipIf(probe_claude_auth_blob is None, "probe module unavailable")
    def test_write_settings_keeps_probe_sessions_off_claude_ai(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            claude_home = Path(temp_dir) / ".claude"
            probe_claude_auth_blob.write_settings(claude_home)
            settings = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))

        # Each probe runs on a runner that disappears; a registered session becomes an unopenable
        # "host unreachable" entry in the pooled owner's claude.ai history.
        self.assertFalse(settings["remoteControlAtStartup"])
        self.assertFalse(settings["autoUploadSessions"])

    @unittest.skipIf(probe_claude_auth_blob is None, "probe module unavailable")
    def test_materialize_cli_state_drops_state_the_probe_does_not_need(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir) / "home"
            workdir = Path(temp_dir) / "workspace"
            workdir.mkdir(parents=True, exist_ok=True)
            probe_claude_auth_blob.materialize_cli_state(
                home,
                workdir,
                {
                    "claude_cli_state": {
                        "theme": "auto",
                        "hasCompletedOnboarding": True,
                        "mcpServers": {"internal": {"command": "secret"}},
                        "userID": "user-1",
                        "oauthAccount": {"emailAddress": "someone@example.com"},
                        "projects": {"/Users/someone/private-repo": {"hasTrustDialogAccepted": True}},
                    }
                },
            )
            state = json.loads((home / ".claude.json").read_text(encoding="utf-8"))

        self.assertEqual(state["theme"], "auto")
        self.assertTrue(state["hasCompletedOnboarding"])
        self.assertNotIn("mcpServers", state)
        self.assertNotIn("userID", state)
        self.assertNotIn("oauthAccount", state)
        self.assertEqual(list(state["projects"]), [str(workdir)])

    def test_claude_cli_state_for_upload_strips_local_only_keys(self):
        uploaded = quota_reporters.claude_cli_state_for_upload(
            {
                "theme": "auto",
                "hasCompletedOnboarding": True,
                "oauthAccount": {"emailAddress": "someone@example.com"},
                "mcpServers": {"internal": {"command": "secret"}},
                "projects": {"/Users/someone/private-repo": {}},
                "userID": "user-1",
            }
        )

        self.assertEqual(uploaded, {"theme": "auto", "hasCompletedOnboarding": True})
        self.assertIsNone(quota_reporters.claude_cli_state_for_upload(None))

    def test_claude_oauth_token_expired(self):
        self.assertTrue(quota_reporters.claude_oauth_token_expired({"expiresAt": 1000}, now_ms=1_000_000))
        self.assertFalse(quota_reporters.claude_oauth_token_expired({"expiresAt": 10_000_000}, now_ms=1_000_000))
        self.assertFalse(quota_reporters.claude_oauth_token_expired({}, now_ms=1_000_000))

    def test_refresh_claude_oauth_token_success(self):
        resp = mock.MagicMock()
        resp.read.return_value = b'{"access_token":"new-access","refresh_token":"new-refresh","expires_in":3600}'
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        with mock.patch("quota_reporters.urllib.request.urlopen", return_value=resp):
            out = quota_reporters.refresh_claude_oauth_token("old-refresh")
        self.assertTrue(out["ok"])
        self.assertEqual(out["access_token"], "new-access")
        self.assertEqual(out["refresh_token"], "new-refresh")
        self.assertEqual(out["expires_in"], 3600)

    def test_refresh_claude_oauth_token_rejected_is_auth_rejected(self):
        err = urllib.error.HTTPError(
            quota_reporters.CLAUDE_OAUTH_TOKEN_URL, 400, "Bad Request", {},
            io.BytesIO(b'{"error":"invalid_grant"}'),
        )
        with mock.patch("quota_reporters.urllib.request.urlopen", side_effect=err):
            out = quota_reporters.refresh_claude_oauth_token("old-refresh")
        self.assertFalse(out["ok"])
        self.assertTrue(out["auth_rejected"])
        self.assertEqual(out["status"], 400)

    def test_refresh_claude_oauth_token_network_is_transient(self):
        with mock.patch("quota_reporters.urllib.request.urlopen", side_effect=OSError("network down")):
            out = quota_reporters.refresh_claude_oauth_token("old-refresh")
        self.assertFalse(out["ok"])
        self.assertFalse(out["auth_rejected"])

    def test_write_claude_keychain_credentials_verifies_round_trip(self):
        creds = {"claudeAiOauth": {"accessToken": "A1", "refreshToken": "R1"}}
        compact = json.dumps(creds, separators=(",", ":"))
        write_ok = mock.Mock(returncode=0, stdout="", stderr="")
        read_ok = mock.Mock(returncode=0, stdout=compact + "\n", stderr="")
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"):
            with mock.patch.object(quota_reporters, "claude_keychain_account_candidates", return_value=["tester"]):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[write_ok, read_ok]) as run:
                    self.assertTrue(quota_reporters.write_claude_keychain_credentials(creds))
        # the value written must be compact with no trailing whitespace
        written_value = run.call_args_list[0].args[0][-1]
        self.assertEqual(written_value, compact)
        self.assertNotIn("\n", written_value)

    def test_write_claude_keychain_credentials_fails_on_corrupt_readback(self):
        creds = {"claudeAiOauth": {"accessToken": "A1", "refreshToken": "R1"}}
        write_ok = mock.Mock(returncode=0, stdout="", stderr="")
        read_hex = mock.Mock(returncode=0, stdout="7b226d63704f4175", stderr="")  # hex, unparseable
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"):
            with mock.patch.object(quota_reporters, "claude_keychain_account_candidates", return_value=["tester"]):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[write_ok, read_hex]):
                    self.assertFalse(quota_reporters.write_claude_keychain_credentials(creds))

    def test_persist_claude_credentials_writes_file_on_non_darwin(self):
        creds = {"claudeAiOauth": {"accessToken": "A1", "refreshToken": "R1"}}
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(quota_reporters.sys, "platform", "linux"):
                written = quota_reporters.persist_claude_credentials(creds, home, "credentials_file")
            self.assertFalse(written["keychain"])
            self.assertFalse(written["token_cache"])
            self.assertTrue(written["file"])
            data = json.loads((home / ".credentials.json").read_text())
            self.assertEqual(data["claudeAiOauth"]["accessToken"], "A1")

    def test_ensure_fresh_claude_access_token_refreshes_and_persists(self):
        creds = {"claudeAiOauth": {"accessToken": "old", "refreshToken": "r", "expiresAt": 1000}}
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=(creds, "keychain")):
            with mock.patch.object(
                quota_reporters,
                "refresh_claude_oauth_token",
                return_value={"ok": True, "access_token": "fresh", "refresh_token": "r2", "expires_in": 3600},
            ):
                with mock.patch.object(
                    quota_reporters, "persist_claude_credentials", return_value={"keychain": True, "file": False}
                ) as persist:
                    creds_out, source, refresh = quota_reporters.ensure_fresh_claude_access_token(Path("/tmp/claude-home"))
        self.assertEqual(refresh["status"], "refreshed")
        self.assertEqual(creds_out["claudeAiOauth"]["accessToken"], "fresh")
        self.assertEqual(creds_out["claudeAiOauth"]["refreshToken"], "r2")
        persist.assert_called_once()

    def test_ensure_fresh_claude_access_token_skips_valid_token(self):
        creds = {"claudeAiOauth": {"accessToken": "ok", "refreshToken": "r", "expiresAt": 9_999_999_999_000}}
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=(creds, "keychain")):
            with mock.patch.object(quota_reporters, "refresh_claude_oauth_token") as refresh:
                _, _, outcome = quota_reporters.ensure_fresh_claude_access_token(Path("/tmp/claude-home"))
        self.assertEqual(outcome["status"], "not_needed")
        refresh.assert_not_called()

    def test_ensure_fresh_claude_access_token_transient_refresh_does_not_persist(self):
        creds = {"claudeAiOauth": {"accessToken": "old", "refreshToken": "r", "expiresAt": 1000}}
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=(creds, "keychain")):
            with mock.patch.object(
                quota_reporters, "refresh_claude_oauth_token",
                return_value={"ok": False, "auth_rejected": False, "error": "net"},
            ):
                with mock.patch.object(quota_reporters, "persist_claude_credentials") as persist:
                    _, _, outcome = quota_reporters.ensure_fresh_claude_access_token(Path("/tmp/claude-home"))
        self.assertEqual(outcome["status"], "transient_error")
        persist.assert_not_called()

    def test_probe_claude_reports_refresh_token_rejected_when_oauth_refresh_is_rejected(self):
        auth_json = json.dumps({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"})
        auth_text = "Login method: Claude Max account\nOrganization: org-1\nEmail: a@example.com\n"
        auth_status = mock.Mock(returncode=0, stdout=auth_json, stderr="")
        auth_status_text = mock.Mock(returncode=0, stdout=auth_text, stderr="")
        oauth_probe = {
            "available": False,
            "status_code": 401,
            "windows": quota_reporters.empty_windows(),
            "token_refresh": {"status": "auth_rejected", "error": "refresh http 400"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(quota_reporters, "discover_claude_executable", return_value="claude"):
                with mock.patch.object(quota_reporters.subprocess, "run", side_effect=[auth_status, auth_status_text]):
                    with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"accessToken": "AT", "refreshToken": "RT"}}, "keychain")):
                        with mock.patch.object(quota_reporters, "read_claude_stats", return_value=None):
                            with mock.patch.object(quota_reporters, "read_claude_statusline_snapshot", return_value=None):
                                with mock.patch.object(quota_reporters, "probe_claude_rate_limits", return_value=oauth_probe):
                                    payload = quota_reporters.probe_claude(home, now=1_777_000_000, usage_backoff_path=home / "backoff.json")

        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "refresh_token_rejected")
        self.assertEqual(payload["usage_summary"]["token_refresh"]["status"], "auth_rejected")

    def test_parse_claude_oauth_usage_body_reads_percent_and_iso(self):
        payload = {
            "five_hour": {"utilization": 2.0, "resets_at": "2026-06-11T03:39:59.941224+00:00"},
            "seven_day": {"utilization": 7.0, "resets_at": "2026-06-16T11:59:59+00:00"},
        }
        windows = quota_reporters.parse_claude_oauth_usage_body(payload)
        self.assertEqual(windows["5h"]["used_percent"], 2.0)
        self.assertEqual(windows["5h"]["remaining_percent"], 98.0)
        self.assertEqual(windows["5h"]["reset_at"], "2026-06-11T03:39:59Z")
        self.assertEqual(windows["1week"]["used_percent"], 7.0)
        self.assertEqual(windows["1week"]["remaining_percent"], 93.0)

    def test_parse_claude_oauth_usage_body_handles_missing(self):
        self.assertEqual(quota_reporters.parse_claude_oauth_usage_body({}), {"5h": None, "1week": None})
        self.assertEqual(
            quota_reporters.parse_claude_oauth_usage_body({"five_hour": None, "seven_day": "x"}),
            {"5h": None, "1week": None},
        )

    def _claude_auth_mocks(self):
        auth_json = mock.Mock(returncode=0, stdout='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}', stderr="")
        auth_text = mock.Mock(returncode=0, stdout="Login method: Claude Max account\nOrganization: Derek Zen\nEmail: leizhang0121@gmail.com\n", stderr="")
        return auth_json, auth_text

    def test_probe_claude_respects_usage_endpoint_backoff(self):
        auth_json, auth_text = self._claude_auth_mocks()
        token = "current-token"
        fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            quota_reporters.write_claude_usage_backoff(
                5000.0,
                backoff,
                access_token_fingerprint_value=fingerprint,
            )  # future vs now=1000
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                    with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"accessToken": token, "subscriptionType": "max"}}, "credentials_file")):
                        with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                with mock.patch("quota_reporters.probe_claude_rate_limits") as probe:
                                    payload = probe_claude(Path("/tmp/claude-home"), now=1000.0, usage_backoff_path=backoff)
        probe.assert_not_called()
        self.assertEqual(payload["usage_summary"]["quota_source"], "usage_endpoint_backoff")

    def test_probe_claude_reuses_cached_usage_windows_during_backoff(self):
        auth_json, auth_text = self._claude_auth_mocks()
        token = "current-token"
        fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
        cached_windows = {
            "5h": {
                "used_percent": 3.0,
                "remaining_percent": 97.0,
                "window_minutes": 300,
                "reset_at": "2026-08-12T12:00:00Z",
                "reset_in_seconds": 3600,
            },
            "1week": {
                "used_percent": 4.0,
                "remaining_percent": 96.0,
                "window_minutes": 10080,
                "reset_at": "2026-08-18T12:00:00Z",
                "reset_in_seconds": 500000,
            },
        }
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            backoff.write_text(
                json.dumps({"next_allowed_at": 5000.0, "access_token_fingerprint": fingerprint, "windows": cached_windows}),
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                    with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"accessToken": token, "subscriptionType": "max"}}, "credentials_file")):
                        with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                with mock.patch("quota_reporters.probe_claude_rate_limits") as probe:
                                    payload = probe_claude(Path("/tmp/claude-home"), now=1000.0, usage_backoff_path=backoff)

        probe.assert_not_called()
        self.assertEqual(payload["windows"]["5h"]["remaining_percent"], 97.0)
        self.assertEqual(payload["windows"]["1week"]["remaining_percent"], 96.0)
        self.assertEqual(payload["usage_summary"]["quota_source"], "oauth_usage_cache")

    def test_claude_usage_backoff_persists_successful_windows(self):
        windows = {
            "5h": {"remaining_percent": 97.0, "reset_at": "2026-08-12T12:00:00Z"},
            "1week": {"remaining_percent": 96.0, "reset_at": "2026-08-18T12:00:00Z"},
        }
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            quota_reporters.write_claude_usage_backoff(5000.0, backoff, windows=windows)
            state = json.loads(backoff.read_text(encoding="utf-8"))

        self.assertEqual(state["next_allowed_at"], 5000.0)
        self.assertEqual(state["windows"], windows)

    def test_probe_claude_does_not_reuse_expired_cached_usage_windows(self):
        auth_json, auth_text = self._claude_auth_mocks()
        token = "current-token"
        fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            backoff.write_text(
                json.dumps(
                    {
                        "next_allowed_at": 5000.0,
                        "access_token_fingerprint": fingerprint,
                        "windows": {
                            "5h": {"remaining_percent": 97.0, "reset_at": "1970-01-01T00:15:00Z"},
                            "1week": {"remaining_percent": 96.0, "reset_at": "1970-01-01T00:16:00Z"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                    with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"accessToken": token, "subscriptionType": "max"}}, "credentials_file")):
                        with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                with mock.patch("quota_reporters.probe_claude_rate_limits") as probe:
                                    payload = probe_claude(Path("/tmp/claude-home"), now=1000.0, usage_backoff_path=backoff)

        probe.assert_not_called()
        self.assertIsNone(payload["windows"]["5h"])
        self.assertIsNone(payload["windows"]["1week"])
        self.assertEqual(payload["usage_summary"]["quota_source"], "usage_endpoint_backoff")

    def test_probe_claude_records_backoff_on_429(self):
        auth_json, auth_text = self._claude_auth_mocks()
        with tempfile.TemporaryDirectory() as backoff_dir:
            backoff = Path(backoff_dir) / "b.json"
            with mock.patch("quota_reporters.discover_claude_executable", return_value="/usr/local/bin/claude"):
                with mock.patch("quota_reporters.subprocess.run", side_effect=[auth_json, auth_text]):
                    with mock.patch("quota_reporters.read_claude_oauth_credentials", return_value=({"claudeAiOauth": {"subscriptionType": "max"}}, "credentials_file")):
                        with mock.patch("quota_reporters.read_claude_statusline_snapshot", return_value=None):
                            with mock.patch("quota_reporters.read_claude_stats", return_value=None):
                                with mock.patch(
                                    "quota_reporters.probe_claude_rate_limits",
                                    return_value={"available": False, "windows": {"5h": None, "1week": None}, "status_code": 429, "usage_endpoint_throttled": True, "retry_after_seconds": 2000},
                                ):
                                    probe_claude(Path("/tmp/claude-home"), now=1000.0, usage_backoff_path=backoff)
            self.assertEqual(quota_reporters.read_claude_usage_backoff(backoff), 3000.0)

    def test_detect_claude_custom_provider_env_from_process_env(self):
        with mock.patch("quota_reporters.read_claude_settings", return_value={}):
            with mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "sk-xyz"}, clear=False):
                result = quota_reporters.detect_claude_custom_provider_env(Path("/tmp/claude-home"))
            self.assertIsNotNone(result)
            self.assertEqual(result["settings_key"], "process_env")
            with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}, clear=True):
                self.assertIsNone(quota_reporters.detect_claude_custom_provider_env(Path("/tmp/claude-home")))

    def test_applescript_string_keeps_unicode_literal(self):
        # The dialog/notification regression: json.dumps emitted \uXXXX which
        # AppleScript rejects. applescript_string must keep non-ASCII literal.
        self.assertEqual(quota_guard.applescript_string("我知道了"), '"我知道了"')
        self.assertNotIn("\\u", quota_guard.applescript_string("额度守护：需要重新登录"))
        self.assertEqual(quota_guard.applescript_string('a"b\\c'), '"a\\"b\\\\c"')
        self.assertEqual(quota_guard.applescript_string("l1\nl2"), '"l1" & return & "l2"')

    def test_email_from_token_decodes_hub_signed_payload(self):
        payload = base64.urlsafe_b64encode(
            json.dumps({"e": "Derek@Stardust.ai", "n": "nonce", "t": "iat"}).encode("utf-8")
        ).decode("ascii").rstrip("=")
        token = f"qrp.{payload}.signature"
        self.assertEqual(install_quota_guard.email_from_token(token), "derek@stardust.ai")
        self.assertIsNone(install_quota_guard.email_from_token("qrp_legacy_opaque"))
        self.assertIsNone(install_quota_guard.email_from_token(None))

    def test_parse_login_callback_validates_state_and_token(self):
        ok = install_quota_guard.parse_login_callback(
            "/callback?token=qrp.a.b&state=s1&email=Derek%40stardust.ai", "s1"
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["token"], "qrp.a.b")
        self.assertEqual(ok["email"], "derek@stardust.ai")

        self.assertEqual(
            install_quota_guard.parse_login_callback("/callback?token=qrp.a.b&state=wrong", "s1")["error"],
            "state_mismatch",
        )
        self.assertEqual(
            install_quota_guard.parse_login_callback("/callback?state=s1", "s1")["error"],
            "missing_token",
        )
        self.assertEqual(
            install_quota_guard.parse_login_callback("/other?token=x&state=s1", "s1")["error"],
            "not_found",
        )

    def test_browser_available_false_when_disabled(self):
        self.assertFalse(install_quota_guard.browser_available(no_browser=True))

    def test_run_browser_login_completes_via_loopback_callback(self):
        import urllib.request

        def fake_open(url):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            callback = query["callback"][0]
            state = query["state"][0]
            redirect = callback + "?" + urllib.parse.urlencode(
                {"token": "qrp.payload.sig", "state": state, "email": "derek@stardust.ai"}
            )
            urllib.request.urlopen(redirect, timeout=5).read()
            return True

        with mock.patch.object(install_quota_guard.webbrowser, "open", side_effect=fake_open):
            result = install_quota_guard.run_browser_login("https://hub.example.com/", timeout=5)

        self.assertIsNotNone(result)
        self.assertEqual(result["token"], "qrp.payload.sig")
        self.assertEqual(result["email"], "derek@stardust.ai")


class AtOnlyLocalSyncTests(unittest.TestCase):
    def test_auth_json_is_stripped_detects_placeholders(self):
        codex = json.dumps({"tokens": {"refresh_token": quota_reporters.STRIPPED_CODEX_REFRESH_TOKEN, "access_token": "AT"}})
        claude = json.dumps({"credentials": {"claudeAiOauth": {"refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}})
        self.assertTrue(quota_reporters.auth_json_is_stripped("codex", codex))
        self.assertTrue(quota_reporters.auth_json_is_stripped("claude", claude))
        self.assertFalse(quota_reporters.auth_json_is_stripped("codex", json.dumps({"tokens": {"refresh_token": "rt.1.REAL"}})))
        self.assertFalse(quota_reporters.auth_json_is_stripped("claude", json.dumps({"credentials": {"claudeAiOauth": {"refreshToken": "REAL"}}})))
        self.assertFalse(quota_reporters.auth_json_is_stripped("codex", "not json"))
        # Empty / whitespace / absent RT must ALSO count as stripped (the Claude Desktop app rewrites
        # the keychain credential access-token-only, refreshToken=""), so the guard never uploads it.
        self.assertTrue(quota_reporters.auth_json_is_stripped("claude", json.dumps({"credentials": {"claudeAiOauth": {"refreshToken": "", "accessToken": "AT"}}})))
        self.assertTrue(quota_reporters.auth_json_is_stripped("claude", json.dumps({"credentials": {"claudeAiOauth": {"accessToken": "AT"}}})))
        self.assertTrue(quota_reporters.auth_json_is_stripped("claude", json.dumps({"credentials": {"claudeAiOauth": {"refreshToken": "   "}}})))
        self.assertTrue(quota_reporters.auth_json_is_stripped("codex", json.dumps({"tokens": {"refresh_token": "", "access_token": "AT"}})))
        self.assertTrue(quota_reporters.auth_json_is_stripped("codex", json.dumps({"tokens": {"access_token": "AT"}})))

    def test_upload_reported_disabled_refresh_token_reads_top_level_flag(self):
        # The /api/auth/upload response puts disabled_refresh_token at the TOP LEVEL (sibling of entry),
        # NOT nested under entry. The Phase-4 strip must fire off that, or it never strips at upload.
        self.assertTrue(quota_reporters.upload_reported_disabled_refresh_token(
            {"ok": True, "entry": {"account_id": "x"}, "disabled_refresh_token": True}))
        self.assertFalse(quota_reporters.upload_reported_disabled_refresh_token(
            {"ok": True, "entry": {"account_id": "x"}, "disabled_refresh_token": False}))
        self.assertFalse(quota_reporters.upload_reported_disabled_refresh_token({"ok": True, "entry": {}}))
        # legacy nested-under-entry shape still honored
        self.assertTrue(quota_reporters.upload_reported_disabled_refresh_token(
            {"entry": {"disabled_refresh_token": True}}))

    def test_sync_codex_skips_at_only_local_auth(self):
        with tempfile.TemporaryDirectory() as d:
            auth_path = Path(d) / "auth.json"
            auth_path.write_text(
                json.dumps({"tokens": {"refresh_token": quota_reporters.STRIPPED_CODEX_REFRESH_TOKEN, "access_token": "AT"}}),
                encoding="utf-8",
            )
            with mock.patch.object(quota_reporters, "sync_current_auth_pool_entry") as upload:
                result = quota_reporters.sync_current_codex_auth_pool(
                    "https://hub", "tok", auth_path=auth_path, known_auth_path=Path(d) / "known.json"
                )
            self.assertFalse(result["uploaded"])
            self.assertEqual(result["reason"], "local_auth_is_at_only")
            upload.assert_not_called()

    def test_cache_entry_membership_follows_inference_scope_not_client_id(self):
        """The strip used to filter on the hub's client id. A second grant on the same account with
        user:inference kept a real RT and Claude.app re-minted from it within minutes — measured
        2026-08-29, and stripping that grant stopped it. Membership is the capability, not the id."""
        hub = quota_reporters.CLAUDE_OAUTH_CLIENT_ID
        base = quota_reporters.CLAUDE_DEFAULT_BASE_URL

        # the hub's own grant: always in, whatever its scopes
        self.assertTrue(quota_reporters.claude_cache_entry_can_mint_inference(f"{hub}:{base}:user:profile"))
        # a DIFFERENT client that can still run inference on this account: in
        self.assertTrue(quota_reporters.claude_cache_entry_can_mint_inference(
            f"a473d7bb-x:{base}:user:inference user:profile user:sessions:claude_code"))
        # a different client with no inference capability: left alone
        self.assertFalse(quota_reporters.claude_cache_entry_can_mint_inference(f"a473d7bb-x:{base}:user:profile"))
        self.assertFalse(quota_reporters.claude_cache_entry_can_mint_inference("not-a-key"))
        self.assertFalse(quota_reporters.claude_cache_entry_can_mint_inference(None))

    def test_strip_covers_another_clients_inference_grant_and_spares_profile_only(self):
        hub = quota_reporters.CLAUDE_OAUTH_CLIENT_ID
        base = quota_reporters.CLAUDE_DEFAULT_BASE_URL
        cache = {
            f"{hub}:{base}:user:inference user:profile": {"token": "AT1", "refreshToken": "REAL_HUB"},
            f"other-client:{base}:user:inference user:sessions:claude_code": {"token": "AT2", "refreshToken": "REAL_OTHER"},
            f"other-client:{base}:user:profile": {"token": "AT3", "refreshToken": "REAL_PROFILE"},
        }
        written = {}
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / ".claude"
            home.mkdir(parents=True)
            cfg = quota_reporters.claude_application_config_path(home)
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(json.dumps({"oauth:tokenCacheV2": "ENC"}), encoding="utf-8")
            with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
                 mock.patch.object(quota_reporters, "read_claude_safe_storage_secret", return_value=b"k"), \
                 mock.patch.object(quota_reporters, "decrypt_claude_safe_storage_json", return_value=cache), \
                 mock.patch.object(quota_reporters, "encrypt_claude_safe_storage_json",
                                   side_effect=lambda c, s: written.update(c) or "ENC2"):
                out = quota_reporters.strip_claude_token_cache_refresh_tokens(home, "oauth:tokenCacheV2")

        self.assertEqual(out["stripped_entries"], 2)
        ph = quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN
        self.assertEqual(written[f"{hub}:{base}:user:inference user:profile"]["refreshToken"], ph)
        self.assertEqual(written[f"other-client:{base}:user:inference user:sessions:claude_code"]["refreshToken"], ph)
        # profile-only belongs to another desktop feature; stripping it buys nothing
        self.assertEqual(written[f"other-client:{base}:user:profile"]["refreshToken"], "REAL_PROFILE")
        # access tokens are never swapped underneath a running Claude Code
        self.assertEqual(written[f"{hub}:{base}:user:inference user:profile"]["token"], "AT1")

    def test_sync_claude_uploads_an_at_only_local_auth_as_supply(self):
        """An access-token-only credential used to be skipped outright. It is now uploaded: the hub
        keeps its own refresh token and takes the access token only if it outlives the pooled one, so
        a machine holding the only live token of a dead-RT account can keep that account circulating."""
        blob = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "x",
            "email": "x@stardust.ai",
            "credentials": {"claudeAiOauth": {"refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "accessToken": "AT"}},
        })
        # strip_local_claude_refresh_token must be mocked: the at-only branch calls it for real, and
        # it writes EVERY local credential store — including this developer's actual macOS keychain,
        # which is how a run of this suite once replaced a live credential with `accessToken: "AT"`
        # and left `claude auth status` reporting loggedIn=false.
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(quota_reporters, "build_claude_auth_blob", return_value=(blob, {"status": "ok"})), \
             mock.patch.object(quota_reporters, "strip_local_claude_refresh_token", return_value={"stripped": True}), \
             mock.patch.object(quota_reporters, "sync_current_auth_pool_entry", return_value={"ok": True, "uploaded": True, "reason": "uploaded_to_auth_pool"}) as upload:
            result = quota_reporters.sync_current_claude_auth_pool(
                "https://hub", "tok", claude_home=Path(d) / ".claude", known_auth_path=Path(d) / "known.json"
            )
        upload.assert_called_once()
        self.assertEqual(upload.call_args.kwargs["auth_json_text"], blob)
        self.assertTrue(result["uploaded"])
        self.assertTrue(result["local_auth_is_at_only"])


class Phase2NearExpiryTests(unittest.TestCase):
    NOW = 1_000_000.0

    def _known(self, d, source, state_source):
        known = Path(d) / "known.json"
        known.write_text(json.dumps({"sources": {source: {"state_source": state_source}}}), encoding="utf-8")
        return known

    def _id_token(self, exp):
        payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
        return f"h.{payload}.s"

    def test_claude_near_expiry_true_only_within_skew(self):
        with tempfile.TemporaryDirectory() as d:
            known = self._known(d, "claude", "fetched_from_auth_pool")
            with mock.patch.object(quota_reporters, "read_claude_oauth_credentials",
                                   return_value=({"claudeAiOauth": {"expiresAt": int((self.NOW + 600) * 1000)}}, "keychain")):
                self.assertTrue(quota_reporters.fetched_auth_near_expiry("claude", known, claude_home=Path("/x"), now=self.NOW))
            with mock.patch.object(quota_reporters, "read_claude_oauth_credentials",
                                   return_value=({"claudeAiOauth": {"expiresAt": int((self.NOW + 3600) * 1000)}}, "keychain")):
                self.assertFalse(quota_reporters.fetched_auth_near_expiry("claude", known, claude_home=Path("/x"), now=self.NOW))

    def test_near_expiry_requires_fetched_state(self):
        with tempfile.TemporaryDirectory() as d:
            known = self._known(d, "claude", "owner_local")
            with mock.patch.object(quota_reporters, "read_claude_oauth_credentials",
                                   return_value=({"claudeAiOauth": {"expiresAt": int((self.NOW + 60) * 1000)}}, "keychain")):
                self.assertFalse(quota_reporters.fetched_auth_near_expiry("claude", known, claude_home=Path("/x"), now=self.NOW))

    def test_codex_near_expiry_reads_id_token_exp(self):
        with tempfile.TemporaryDirectory() as d:
            known = self._known(d, "codex", "fetched_from_auth_pool")
            auth = Path(d) / "auth.json"
            auth.write_text(json.dumps({"tokens": {"id_token": self._id_token(int(self.NOW + 600))}}), encoding="utf-8")
            self.assertTrue(quota_reporters.fetched_auth_near_expiry("codex", known, codex_auth_path=auth, now=self.NOW))
            auth.write_text(json.dumps({"tokens": {"id_token": self._id_token(int(self.NOW + 3600))}}), encoding="utf-8")
            self.assertFalse(quota_reporters.fetched_auth_near_expiry("codex", known, codex_auth_path=auth, now=self.NOW))

    def test_maybe_replace_codex_refresh_current_when_near_expiry(self):
        config = {"auth_pool_url": "https://hub", "auth_pool_user_token": "tok"}
        codex_payload = {"account_id": "acct", "reporter_name": "r", "status": "ok",
                         "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 90}}}
        with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=True):
            with mock.patch.object(quota_guard, "fetch_best_auth", return_value={"replacement": None, "repair_auth": None}) as fb:
                quota_guard.maybe_replace_codex_auth(
                    config, codex_payload, Path("/tmp/auth.json"), Path("/tmp/known.json"),
                    threshold_percent=20.0, weekly_threshold_percent=5.0)
        fb.assert_called_once()
        self.assertTrue(fb.call_args.kwargs["refresh_current"])

    def test_maybe_replace_claude_takes_a_borrowed_account_rather_than_sit_on_a_dead_token(self):
        """The different-account deferral is justified only while the current token still has life.
        A rejected AT-only token has none, and deferring every cycle is what kept this machine on a
        401 for 80 minutes: refresh_current declines the borrowed account, the hub cannot refresh the
        dead one in place, and nothing ever escalates."""
        config = {"auth_pool_url": "https://hub", "auth_pool_user_token": "tok"}
        payload = {
            "account_id": "claude-mine@example.com",
            "email": "mine@example.com",
            "status": "error",
            "error": quota_reporters.CLAUDE_AT_ONLY_TOKEN_REJECTED,
            "windows": {"5h": None, "1week": None},
        }
        replacement_blob = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "claude-other@example.com",
            "credentials": {"claudeAiOauth": {"accessToken": "BORROWED_AT", "refreshToken": "RT"}},
        })
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None), \
                 mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=False), \
                 mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                     "replacement": {"account_id": "claude-other@example.com", "email": "other@example.com",
                                     "auth_json": replacement_blob}}), \
                 mock.patch.object(quota_guard, "install_claude_credentials", return_value={"installed": True}), \
                 mock.patch.object(quota_guard, "claude_auth_blob_metadata", return_value={
                     "digest": "d", "account_id": "claude-other@example.com", "auth_last_refresh": "1"}), \
                 mock.patch.object(quota_guard, "write_known_auth_state", return_value={"digest": "d"}):
                result = quota_guard.maybe_replace_claude_auth(
                    config, payload, Path(d) / ".claude", Path(d) / "known.json",
                    threshold_percent=20.0, weekly_threshold_percent=5.0)
        self.assertTrue(result["replaced"])
        self.assertNotEqual(result.get("reason"), "kept_current_refresh_deferred")

    def test_maybe_replace_claude_still_defers_while_the_token_has_life(self):
        """A merely near-expiry token is still usable, so the churn guard must still hold: do not
        swap a healthy owned account onto a borrowed one just because the hub could not refresh yet."""
        config = {"auth_pool_url": "https://hub", "auth_pool_user_token": "tok"}
        payload = {
            "account_id": "claude-mine@example.com",
            "email": "mine@example.com",
            "status": "ok",
            "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 90}},
        }
        with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None), \
             mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=True), \
             mock.patch.object(quota_guard, "local_access_token_seconds_left", return_value=18 * 60), \
             mock.patch.object(quota_guard, "fetch_best_auth", return_value={
                 "replacement": {"account_id": "claude-other@example.com", "auth_json": "{}"}}):
            result = quota_guard.maybe_replace_claude_auth(
                config, payload, Path("/tmp/x"), Path("/tmp/known.json"),
                threshold_percent=20.0, weekly_threshold_percent=5.0)
        self.assertEqual(result["reason"], "kept_current_refresh_deferred")

    def test_maybe_replace_claude_at_only_rejection_asks_to_refresh_the_same_account(self):
        """A rejected AT-only token must fetch with refresh_current=True: this account needs a fresh
        access token, not somebody else's credential. refresh_current also engages the
        different-account guard, so the hub cannot swap a healthy owned account onto a borrowed one."""
        config = {"auth_pool_url": "https://hub", "auth_pool_user_token": "tok"}
        payload = {
            "account_id": "claude-mine@example.com",
            "email": "mine@example.com",
            "status": "error",
            "error": quota_reporters.CLAUDE_AT_ONLY_TOKEN_REJECTED,
            "windows": {"5h": None, "1week": None},
        }
        with mock.patch.object(quota_guard, "detect_claude_custom_provider_env", return_value=None), \
             mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=False), \
             mock.patch.object(quota_guard, "fetch_best_auth", return_value={"replacement": None, "repair_auth": None}) as fb:
            result = quota_guard.maybe_replace_claude_auth(
                config, payload, Path("/tmp/x"), Path("/tmp/known.json"),
                threshold_percent=20.0, weekly_threshold_percent=5.0)
        fb.assert_called_once()
        self.assertTrue(fb.call_args.kwargs["refresh_current"])
        self.assertEqual(fb.call_args.kwargs["current_account_id"], "claude-mine@example.com")
        self.assertTrue(result["ok"])

    def test_maybe_replace_codex_stays_healthy_when_not_near_expiry(self):
        config = {"auth_pool_url": "https://hub", "auth_pool_user_token": "tok"}
        codex_payload = {"account_id": "acct", "reporter_name": "r", "status": "ok",
                         "windows": {"5h": {"remaining_percent": 90}, "1week": {"remaining_percent": 90}}}
        with mock.patch.object(quota_guard, "fetched_auth_near_expiry", return_value=False):
            with mock.patch.object(quota_guard, "fetch_best_auth") as fb:
                result = quota_guard.maybe_replace_codex_auth(
                    config, codex_payload, Path("/tmp/auth.json"), Path("/tmp/known.json"),
                    threshold_percent=20.0, weekly_threshold_percent=5.0)
        fb.assert_not_called()
        self.assertEqual(result["reason"], "healthy")


class CodexActivitySnapshotTests(unittest.TestCase):
    def test_activity_snapshot_requires_a_recent_explicit_idle_state(self):
        with tempfile.TemporaryDirectory() as d:
            snapshot = Path(d) / "codex-activity.json"
            snapshot.write_text(json.dumps({
                "schema_version": 1,
                "source": "codex_desktop_app_tools",
                "status": "idle",
                "observed_at_ms": 1_700_000_000_000,
                "active_thread_count": 0,
            }), encoding="utf-8")
            self.assertEqual(
                quota_guard.codex_app_server_activity(snapshot, now_epoch=1_700_000_060),
                {"status": "idle", "reason": "fresh_snapshot"},
            )
            self.assertEqual(
                quota_guard.codex_app_server_activity(snapshot, now_epoch=1_700_000_121)["status"],
                "unknown",
            )

    def test_activity_snapshot_preserves_exporter_bound_app_server_pid(self):
        with tempfile.TemporaryDirectory() as d:
            snapshot = Path(d) / "codex-activity.json"
            snapshot.write_text(json.dumps({
                "schema_version": 1,
                "source": "codex_desktop_app_tools",
                "status": "idle",
                "observed_at_ms": 1_700_000_000_000,
                "active_thread_count": 0,
                "app_server_pid": 202,
            }), encoding="utf-8")

            self.assertEqual(
                quota_guard.codex_app_server_activity(snapshot, now_epoch=1_700_000_060),
                {"status": "idle", "reason": "fresh_snapshot", "app_server_pid": 202},
            )

    def test_activity_snapshot_active_and_malformed_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            snapshot = Path(d) / "codex-activity.json"
            snapshot.write_text(json.dumps({
                "schema_version": 1,
                "source": "codex_desktop_app_tools",
                "status": "active",
                "observed_at_ms": 1_700_000_000_000,
                "active_thread_count": 1,
            }), encoding="utf-8")
            self.assertEqual(
                quota_guard.codex_app_server_activity(snapshot, now_epoch=1_700_000_001)["status"],
                "active",
            )
            snapshot.write_text("not json", encoding="utf-8")
            self.assertEqual(
                quota_guard.codex_app_server_activity(snapshot, now_epoch=1_700_000_001)["status"],
                "unknown",
            )

    def test_current_codex_app_server_requires_snapshot_pid_match(self):
        processes = [
            {"pid": 101, "started_at_epoch": 1_699_999_900, "args": "codex app-server --listen stdio://"},
            {"pid": 202, "started_at_epoch": 1_699_999_950, "args": "codex app-server --listen stdio://"},
        ]
        activity = {"status": "idle", "reason": "fresh_snapshot", "app_server_pid": 202}

        current = quota_guard.current_codex_app_server(activity, processes)

        self.assertEqual(current["status"], "known")
        self.assertEqual(current["pid"], 202)
        self.assertEqual(current["process"]["pid"], 202)

    def test_current_codex_app_server_fails_closed_without_or_with_stale_snapshot_pid(self):
        processes = [{"pid": 101, "started_at_epoch": 1_699_999_900, "args": "codex app-server"}]

        missing = quota_guard.current_codex_app_server(
            {"status": "idle", "reason": "fresh_snapshot"}, processes
        )
        stale = quota_guard.current_codex_app_server(
            {"status": "idle", "reason": "fresh_snapshot", "app_server_pid": 999}, processes
        )

        self.assertEqual(missing, {"status": "unknown", "reason": "app_server_identity_missing"})
        self.assertEqual(stale, {"status": "unknown", "reason": "app_server_pid_not_running", "pid": 999})


class Phase4StripLocalRtTests(unittest.TestCase):
    META = {"account_id": "x", "digest": "dg", "email": "x@stardust.ai", "name": None,
            "plan_name": None, "auth_last_refresh": None, "auth_path": "/tmp/auth.json"}

    def test_strip_local_codex_refresh_token(self):
        with tempfile.TemporaryDirectory() as d:
            auth = Path(d) / "auth.json"
            auth.write_text(json.dumps({"tokens": {"access_token": "AT", "refresh_token": "rt.1.REAL", "account_id": "x"}}), encoding="utf-8")
            result = quota_reporters.strip_local_codex_refresh_token(auth)
            self.assertTrue(result["stripped"])
            blob = json.loads(auth.read_text(encoding="utf-8"))
            self.assertEqual(blob["tokens"]["access_token"], "AT")
            self.assertEqual(blob["tokens"]["refresh_token"], quota_reporters.STRIPPED_CODEX_REFRESH_TOKEN)
            self.assertFalse(quota_reporters.strip_local_codex_refresh_token(auth)["stripped"])

    def test_strip_local_claude_refresh_token(self):
        creds = {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "REAL"}}
        persisted = {"keychain": True, "file": False, "token_cache": False, "verified": True, "unstripped_stores": []}
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=(creds, "keychain")):
            with mock.patch.object(quota_reporters, "strip_claude_refresh_token_from_all_stores", return_value=persisted) as persist:
                result = quota_reporters.strip_local_claude_refresh_token(Path("/x"))
        self.assertTrue(result["stripped"])
        self.assertEqual(persist.call_args.args[0]["claudeAiOauth"]["refreshToken"], "REAL")

    def test_strip_local_claude_refresh_token_reports_a_strip_that_did_not_take(self):
        """A write returning True is not proof. If a real RT survives the read-back the strip must
        report failure, so the caller does not mark this machine AT-only while it can still refresh."""
        creds = {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "REAL"}}
        persisted = {"keychain": True, "token_cache": True, "file": False,
                     "verified": False, "unstripped_stores": ["token_cache_v2"]}
        with mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=(creds, "token_cache_v2")), \
             mock.patch.object(quota_reporters, "strip_claude_refresh_token_from_all_stores", return_value=persisted):
            result = quota_reporters.strip_local_claude_refresh_token(Path("/x"))
        self.assertFalse(result["stripped"])
        self.assertEqual(result["reason"], "strip_not_sticking")
        self.assertEqual(result["unstripped_stores"], ["token_cache_v2"])

    def test_strip_local_claude_refresh_token_strips_all_macos_stores(self):
        creds = {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "REAL"}}
        with tempfile.TemporaryDirectory() as d:
            claude_home = Path(d) / ".claude"
            claude_home.mkdir()
            (claude_home / ".credentials.json").write_text(json.dumps(creds), encoding="utf-8")
            with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
                 mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=(creds, "token_cache_v2")), \
                 mock.patch.object(quota_reporters, "strip_claude_token_cache_refresh_tokens", return_value={"written": True, "reason": None, "stripped_entries": 1}) as strip_cache, \
                 mock.patch.object(quota_reporters, "claude_stores_with_real_refresh_token", return_value=[]), \
                 mock.patch.object(quota_reporters, "write_claude_keychain_credentials", return_value=True) as write_keychain, \
                 mock.patch.object(quota_reporters, "write_claude_credentials_file", return_value=True) as write_file:
                result = quota_reporters.strip_local_claude_refresh_token(claude_home)
        self.assertTrue(result["stripped"])
        cache_fields = [call.args[1] for call in strip_cache.call_args_list]
        self.assertEqual(cache_fields, ["oauth:tokenCacheV2", "oauth:tokenCache"])
        self.assertEqual(write_keychain.call_args.args[0]["claudeAiOauth"]["refreshToken"], quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN)
        self.assertEqual(write_file.call_args.args[0]["claudeAiOauth"]["refreshToken"], quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN)

    def test_strip_claude_token_cache_strips_every_hub_client_entry(self):
        """The cache holds one entry per scope set. Stripping only the highest-scored one leaves a
        sibling with a real RT — a second custodian that rotates the pooled family."""
        client = quota_reporters.CLAUDE_OAUTH_CLIENT_ID
        cache = {
            f"{client}:https://api.anthropic.com:user:inference user:profile": {"token": "AT1", "refreshToken": "REAL1"},
            f"{client}:https://api.anthropic.com:user:inference": {"token": "AT2", "refreshToken": "REAL2"},
            "other-client-id:https://api.anthropic.com:user:profile": {"token": "AT3", "refreshToken": "REAL3"},
        }
        written = {}

        def fake_encrypt(payload, secret):
            written.update(payload)
            return "ENCODED"

        with tempfile.TemporaryDirectory() as d:
            claude_home = Path(d) / ".claude"
            claude_home.mkdir(parents=True)
            config = claude_home / "config.json"
            config.write_text(json.dumps({"oauth:tokenCacheV2": "BLOB"}), encoding="utf-8")
            with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
                 mock.patch.object(quota_reporters, "claude_application_config_path", return_value=config), \
                 mock.patch.object(quota_reporters, "read_claude_safe_storage_secret", return_value=b"s"), \
                 mock.patch.object(quota_reporters, "decrypt_claude_safe_storage_json", return_value=cache), \
                 mock.patch.object(quota_reporters, "encrypt_claude_safe_storage_json", side_effect=fake_encrypt):
                outcome = quota_reporters.strip_claude_token_cache_refresh_tokens(claude_home, "oauth:tokenCacheV2")

        self.assertTrue(outcome["written"])
        self.assertEqual(outcome["stripped_entries"], 2)
        hub_entries = [v for k, v in written.items() if k.startswith(client + ":")]
        self.assertTrue(all(e["refreshToken"] == quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN for e in hub_entries))
        # A different OAuth client owns a different token family — leave it alone.
        self.assertEqual(written["other-client-id:https://api.anthropic.com:user:profile"]["refreshToken"], "REAL3")
        # The access token in the cache is what Claude Code is using right now; do not swap it.
        self.assertEqual(written[f"{client}:https://api.anthropic.com:user:inference"]["token"], "AT2")

    def test_sync_codex_strips_rt_after_upload_when_flag_on(self):
        with tempfile.TemporaryDirectory() as d:
            auth = Path(d) / "auth.json"
            auth.write_text(json.dumps({"tokens": {"access_token": "AT", "refresh_token": "rt.1.REAL", "account_id": "x"}}), encoding="utf-8")
            known = Path(d) / "known.json"
            known.write_text(json.dumps({"sources": {"codex": {"state_source": "owner_local", "account_id": "x"}}}), encoding="utf-8")
            refreshed = json.dumps({"tokens": {"access_token": "NEW_AT", "id_token": "FRESH_ID",
                                               "refresh_token": quota_reporters.STRIPPED_CODEX_REFRESH_TOKEN,
                                               "account_id": "x"}})
            with mock.patch.object(quota_reporters, "auth_metadata", return_value=self.META):
                with mock.patch.object(quota_reporters, "sync_current_auth_pool_entry",
                                       return_value={"ok": True, "uploaded": True,
                                                     "entry": {"disabled_refresh_token": True,
                                                               "refreshed_auth_json": refreshed}}):
                    result = quota_reporters.sync_current_codex_auth_pool(
                        "https://hub", "tok", auth_path=auth, known_auth_path=known)
            self.assertTrue(result["refreshed_auth_installed"]["installed"])
            # the hub's fresh id_token is what the codex CLI reads to time its own refresh
            self.assertEqual(json.loads(auth.read_text(encoding="utf-8"))["tokens"]["id_token"], "FRESH_ID")
            # The installed blob is already AT-only, so the strip reports "already_stripped". What
            # matters is that no real RT remains and the machine is marked pool-fetched — without
            # that state the near-expiry refresh never runs for it.
            self.assertEqual(json.loads(auth.read_text(encoding="utf-8"))["tokens"]["refresh_token"], quota_reporters.STRIPPED_CODEX_REFRESH_TOKEN)
            self.assertEqual(json.loads(known.read_text(encoding="utf-8"))["sources"]["codex"]["state_source"], "fetched_from_auth_pool")

    def test_sync_codex_withholds_the_strip_when_the_hub_returns_nothing(self):
        """Same interlock as claude: an older hub sends no refreshed blob, and stripping anyway would
        leave this machine AT-only on a credential the hub's verification refresh just rotated."""
        with tempfile.TemporaryDirectory() as d:
            auth = Path(d) / "auth.json"
            auth.write_text(json.dumps({"tokens": {"access_token": "AT", "refresh_token": "rt.1.REAL", "account_id": "x"}}), encoding="utf-8")
            known = Path(d) / "known.json"
            known.write_text(json.dumps({"sources": {"codex": {"state_source": "owner_local", "account_id": "x"}}}), encoding="utf-8")
            with mock.patch.object(quota_reporters, "auth_metadata", return_value=self.META):
                with mock.patch.object(quota_reporters, "sync_current_auth_pool_entry",
                                       return_value={"ok": True, "uploaded": True, "entry": {"disabled_refresh_token": True}}):
                    result = quota_reporters.sync_current_codex_auth_pool(
                        "https://hub", "tok", auth_path=auth, known_auth_path=known)
            self.assertEqual(result["local_refresh_token_stripped"]["reason"], "strip_withheld_no_working_at")
            # the real RT is kept, so the machine can still refresh its way out next cycle
            self.assertEqual(json.loads(auth.read_text(encoding="utf-8"))["tokens"]["refresh_token"], "rt.1.REAL")

    def test_sync_codex_does_not_strip_when_flag_off(self):
        with tempfile.TemporaryDirectory() as d:
            auth = Path(d) / "auth.json"
            auth.write_text(json.dumps({"tokens": {"access_token": "AT", "refresh_token": "rt.1.REAL", "account_id": "x"}}), encoding="utf-8")
            known = Path(d) / "known.json"
            with mock.patch.object(quota_reporters, "auth_metadata", return_value=self.META):
                with mock.patch.object(quota_reporters, "sync_current_auth_pool_entry",
                                       return_value={"ok": True, "uploaded": True, "entry": {"disabled_refresh_token": False}}):
                    result = quota_reporters.sync_current_codex_auth_pool(
                        "https://hub", "tok", auth_path=auth, known_auth_path=known)
            self.assertNotIn("local_refresh_token_stripped", result)
            self.assertEqual(json.loads(auth.read_text(encoding="utf-8"))["tokens"]["refresh_token"], "rt.1.REAL")

    def test_sync_claude_strips_rt_after_upload_when_flag_on(self):
        blob = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "claude-x@stardust.ai",
            "session_id": "s",
            "email": "x@stardust.ai",
            "credentials": {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "REAL", "expiresAt": 1780000000000}},
        })
        with tempfile.TemporaryDirectory() as d:
            known = Path(d) / "known.json"
            known.write_text(json.dumps({"sources": {"claude": {"state_source": "owner_local", "account_id": "claude-x@stardust.ai"}}}), encoding="utf-8")
            refreshed = json.dumps({"credentials": {"claudeAiOauth": {
                "accessToken": "NEW_AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}}})
            with mock.patch.object(quota_reporters, "build_claude_auth_blob", return_value=(blob, {"status": "ok"})), \
                 mock.patch.object(quota_reporters, "sync_current_auth_pool_entry",
                                   return_value={"ok": True, "uploaded": True, "disabled_refresh_token": True,
                                                 "refreshed_auth_json": refreshed}), \
                 mock.patch.object(quota_reporters, "install_claude_credentials", return_value={"installed": True}), \
                 mock.patch.object(quota_reporters, "strip_local_claude_refresh_token", return_value={"stripped": True}) as strip:
                result = quota_reporters.sync_current_claude_auth_pool(
                    "https://hub", "tok", claude_home=Path(d) / ".claude", known_auth_path=known)
            self.assertTrue(result["local_refresh_token_stripped"]["stripped"])
            strip.assert_called_once()
            self.assertEqual(json.loads(known.read_text(encoding="utf-8"))["sources"]["claude"]["state_source"], "fetched_from_auth_pool")

    def test_sync_claude_installs_the_hub_refreshed_at_before_stripping(self):
        """The hub refreshes the blob to verify it, which revokes the AT this machine is running on.
        Install the returned AT-only blob FIRST; stripping first leaves a revoked token and a
        placeholder RT — dead, and unable to refresh its way out."""
        blob = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "claude-x@stardust.ai",
            "credentials": {"claudeAiOauth": {"accessToken": "OLD_AT", "refreshToken": "REAL"}},
        })
        refreshed = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "claude-x@stardust.ai",
            "credentials": {"claudeAiOauth": {"accessToken": "NEW_AT",
                                              "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}},
        })
        calls = []
        with tempfile.TemporaryDirectory() as d:
            known = Path(d) / "known.json"
            known.write_text(json.dumps({"sources": {"claude": {"state_source": "owner_local", "account_id": "claude-x@stardust.ai"}}}), encoding="utf-8")
            with mock.patch.object(quota_reporters, "build_claude_auth_blob", return_value=(blob, {"status": "ok"})), \
                 mock.patch.object(quota_reporters, "sync_current_auth_pool_entry",
                                   return_value={"ok": True, "uploaded": True,
                                                 "entry": {"disabled_refresh_token": True,
                                                           "refreshed_auth_json": refreshed}}), \
                 mock.patch.object(quota_reporters, "install_claude_credentials",
                                   side_effect=lambda c, h: calls.append(("install", c)) or {"installed": True}), \
                 mock.patch.object(quota_reporters, "strip_local_claude_refresh_token",
                                   side_effect=lambda h: calls.append(("strip", None)) or {"stripped": True}):
                result = quota_reporters.sync_current_claude_auth_pool(
                    "https://hub", "tok", claude_home=Path(d) / ".claude", known_auth_path=known)

        self.assertTrue(result["refreshed_auth_installed"]["installed"])
        self.assertEqual([name for name, _ in calls], ["install", "strip"])
        self.assertEqual(calls[0][1]["claudeAiOauth"]["accessToken"], "NEW_AT")

    def test_sync_claude_strips_immediately_when_the_hub_only_probed(self):
        """The hub now verifies claude uploads by probing the access token, so nothing was rotated
        and the credential we hold is still live. The interlock exists because a refresh revokes what
        we hold and the hub then owes us a replacement; on this path it owes us nothing, and refusing
        to strip would leave the machine a second custodian forever."""
        blob = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "claude-x@stardust.ai",
            "credentials": {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "REAL"}},
        })
        with tempfile.TemporaryDirectory() as d:
            known = Path(d) / "known.json"
            known.write_text(json.dumps({"sources": {"claude": {"state_source": "owner_local"}}}), encoding="utf-8")
            with mock.patch.object(quota_reporters, "build_claude_auth_blob", return_value=(blob, {"status": "ok"})), \
                 mock.patch.object(quota_reporters, "sync_current_auth_pool_entry",
                                   return_value={"ok": True, "uploaded": True,
                                                 "entry": {"disabled_refresh_token": True,
                                                           "local_auth_untouched": True}}), \
                 mock.patch.object(quota_reporters, "install_claude_credentials") as install, \
                 mock.patch.object(quota_reporters, "strip_local_claude_refresh_token",
                                   return_value={"stripped": True}) as strip:
                result = quota_reporters.sync_current_claude_auth_pool(
                    "https://hub", "tok", claude_home=Path(d) / ".claude", known_auth_path=known)

            strip.assert_called_once()
            install.assert_not_called()      # nothing to install; ours is the working token
            self.assertTrue(result["local_refresh_token_stripped"]["stripped"])
            self.assertEqual(result["refreshed_auth_installed"]["reason"], "not_needed_hub_did_not_refresh")
            self.assertEqual(json.loads(known.read_text(encoding="utf-8"))["sources"]["claude"]["state_source"],
                             "fetched_from_auth_pool")

    def test_sync_claude_reports_when_the_hub_returns_no_refreshed_auth(self):
        blob = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "claude-x@stardust.ai",
            "credentials": {"claudeAiOauth": {"accessToken": "AT", "refreshToken": "REAL"}},
        })
        with tempfile.TemporaryDirectory() as d:
            known = Path(d) / "known.json"
            known.write_text(json.dumps({"sources": {"claude": {"state_source": "owner_local"}}}), encoding="utf-8")
            with mock.patch.object(quota_reporters, "build_claude_auth_blob", return_value=(blob, {"status": "ok"})), \
                 mock.patch.object(quota_reporters, "sync_current_auth_pool_entry",
                                   return_value={"ok": True, "uploaded": True, "disabled_refresh_token": True}), \
                 mock.patch.object(quota_reporters, "strip_local_claude_refresh_token", return_value={"stripped": True}):
                result = quota_reporters.sync_current_claude_auth_pool(
                    "https://hub", "tok", claude_home=Path(d) / ".claude", known_auth_path=known)
        self.assertEqual(result["refreshed_auth_installed"]["reason"], "hub_returned_no_refreshed_auth")
        # ...and it must NOT strip: the hub's verification refresh already revoked the token we hold,
        # so removing the RT too would take away the only way back. This interlock is what makes the
        # rollout order (hub before clients) not matter.
        self.assertEqual(result["local_refresh_token_stripped"]["reason"], "strip_withheld_no_working_at")

    def test_install_claude_credentials_reports_a_write_the_token_cache_shadows(self):
        """Every write can return True while the cache keeps answering with the old token — that is
        how the guard "installed" a fetched AT every cycle and nothing ever changed."""
        creds = {"claudeAiOauth": {"accessToken": "NEW_AT", "refreshToken": "X"}}
        stale = ({"claudeAiOauth": {"accessToken": "OLD_AT"}}, "token_cache_v2")
        with tempfile.TemporaryDirectory() as d:
            claude_home = Path(d) / ".claude"
            claude_home.mkdir(parents=True)
            with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
                 mock.patch.object(quota_reporters, "write_claude_token_cache_credentials", return_value=True), \
                 mock.patch.object(quota_reporters, "write_claude_keychain_credentials", return_value=True), \
                 mock.patch.object(quota_reporters, "read_claude_oauth_credentials", return_value=stale):
                result = quota_reporters.install_claude_credentials(creds, claude_home)
        self.assertFalse(result["installed"])
        self.assertEqual(result["reason"], "shadowed_by_token_cache_v2")

    def test_sync_claude_at_only_still_strips_backup_stores(self):
        blob = json.dumps({
            "schema": "claude_credentials_v1",
            "account_id": "claude-x@stardust.ai",
            "session_id": "s",
            "email": "x@stardust.ai",
            "credentials": {"claudeAiOauth": {"accessToken": "AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN}},
        })
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(quota_reporters, "build_claude_auth_blob", return_value=(blob, {"status": "ok"})), \
                 mock.patch.object(quota_reporters, "sync_current_auth_pool_entry") as upload, \
                 mock.patch.object(quota_reporters, "strip_local_claude_refresh_token", return_value={"stripped": True}) as strip:
                result = quota_reporters.sync_current_claude_auth_pool(
                    "https://hub", "tok", claude_home=Path(d) / ".claude", known_auth_path=Path(d) / "known.json")
        # the upload now happens, and the backup-store hygiene still runs alongside it
        self.assertTrue(result["local_auth_is_at_only"])
        self.assertTrue(result["local_refresh_token_stripped"]["stripped"])
        upload.assert_called_once()
        strip.assert_called_once()


class ClaudeInferenceCapableSelectionTests(unittest.TestCase):
    """2026-09-17, measured on this machine: a terminal `claude auth login` put a working token in the
    keychain (quota reported 5H 88% at 06:39). Claude.app then restored its own grant -- whose token
    the provider refuses for inference -- into tokenCacheV2 with a real refresh token. A real RT
    outranked everything, so the guard picked the app's token, uploaded it, and stripped it into every
    store, overwriting the login in the keychain (06:55). Capability has to outrank rotatability:
    a credential that cannot do the job is not the better credential."""

    def setUp(self):
        quota_reporters.reset_claude_inference_cache()
        self.addCleanup(quota_reporters.reset_claude_inference_cache)

    @staticmethod
    def _verdicts(mapping):
        def probe(access_token):
            verdict = mapping.get(access_token)
            if verdict is None:
                return {"checked": False, "status_code": None, "lacks_inference": False}
            return {"checked": True, "status_code": 403 if verdict else 200, "lacks_inference": verdict}
        return probe

    def test_a_token_refused_for_inference_loses_to_one_that_works(self):
        working = {"claudeAiOauth": {"accessToken": "GOOD", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 1_000}}
        refused = {"claudeAiOauth": {"accessToken": "NO_INFERENCE", "refreshToken": "sk-ant-ort01-REAL", "expiresAt": 9_000_000}}
        with mock.patch("quota_reporters.probe_claude_inference_access",
                        side_effect=self._verdicts({"GOOD": False, "NO_INFERENCE": True})):
            self.assertGreater(quota_reporters.claude_credential_rank(working), quota_reporters.claude_credential_rank(refused))
            with mock.patch("quota_reporters.sys.platform", "darwin"), \
                 mock.patch("quota_reporters.read_claude_token_cache_credentials", return_value=(refused, "token_cache_v2")), \
                 mock.patch("quota_reporters.read_claude_keychain_credentials", return_value=working), \
                 mock.patch("quota_reporters.read_claude_credentials", return_value=None):
                credentials, source = quota_reporters.read_claude_oauth_credentials(Path("/tmp/claude-home"))
        self.assertEqual(source, "keychain")
        self.assertEqual(credentials["claudeAiOauth"]["accessToken"], "GOOD")

    def test_an_unreachable_provider_never_demotes_a_credential(self):
        """Offline is not evidence. Without an answer the old ranking must stand, or a laptop on a
        plane would rank every store equal and start shuffling tokens between them."""
        rotatable = {"claudeAiOauth": {"accessToken": "A", "refreshToken": "sk-ant-ort01-REAL", "expiresAt": 1}}
        stripped = {"claudeAiOauth": {"accessToken": "B", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 9}}
        with mock.patch("quota_reporters.probe_claude_inference_access",
                        return_value={"checked": False, "status_code": None, "lacks_inference": False}):
            self.assertGreater(quota_reporters.claude_credential_rank(rotatable), quota_reporters.claude_credential_rank(stripped))

    def test_a_throttled_or_failed_answer_is_not_evidence_of_capability(self):
        for status in (401, 429, 503):
            quota_reporters.reset_claude_inference_cache()
            with mock.patch("quota_reporters.probe_claude_inference_access",
                            return_value={"checked": True, "status_code": status, "lacks_inference": False}):
                self.assertEqual(quota_reporters.claude_credential_can_infer({"claudeAiOauth": {"accessToken": "T"}}), 0, status)

    def test_each_token_is_asked_about_once_per_run(self):
        creds = {"claudeAiOauth": {"accessToken": "SAME", "refreshToken": "R"}}
        with mock.patch("quota_reporters.probe_claude_inference_access",
                        side_effect=self._verdicts({"SAME": False})) as probe:
            for _ in range(4):
                quota_reporters.claude_credential_rank(creds)
        self.assertEqual(probe.call_count, 1)


class ClaudeTokenCacheSlotTests(unittest.TestCase):
    """Claude.app keeps one cache entry per scope set, and a credential read from an entry takes that
    entry's scopes as its own (claude_token_cache_scopes). On 2026-09-17 the `user:profile`-only entry
    held the same token as the inference entries. An entry that cannot hold an inference credential is
    never a credential this guard may read, upload or install into: read as one, its label becomes the
    blob's `scopes`, and those are the scopes the hub's refresh asks for."""

    PREFIX = f"{quota_reporters.CLAUDE_OAUTH_CLIENT_ID}:user:https://api.anthropic.com:"

    def setUp(self):
        quota_reporters.reset_claude_inference_cache()
        self.addCleanup(quota_reporters.reset_claude_inference_cache)

    def test_a_profile_only_entry_is_never_selected_even_with_the_only_real_refresh_token(self):
        cache = {
            self.PREFIX + "user:profile": {"token": "PROFILE_AT", "refreshToken": "sk-ant-ort01-REAL", "expiresAt": 9_999_999_999_999},
            self.PREFIX + "user:inference user:profile user:sessions:claude_code": {
                "token": "INFER_AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 1,
            },
        }
        with mock.patch("quota_reporters.probe_claude_inference_access",
                        return_value={"checked": True, "status_code": 200, "lacks_inference": False}):
            cache_key, entry = quota_reporters.select_claude_token_cache_entry(cache)
        self.assertEqual(entry["token"], "INFER_AT")
        self.assertIn("user:inference", cache_key)

    def test_among_inference_entries_the_one_the_provider_accepts_wins(self):
        cache = {
            self.PREFIX + "user:inference user:profile user:sessions:claude_code": {
                "token": "REFUSED_AT", "refreshToken": "sk-ant-ort01-REAL", "expiresAt": 9_999_999_999_999,
            },
            self.PREFIX + "user:file_upload user:inference user:profile user:sessions:claude_code": {
                "token": "WORKING_AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 1,
            },
        }

        def probe(access_token):
            refused = access_token == "REFUSED_AT"
            return {"checked": True, "status_code": 403 if refused else 200, "lacks_inference": refused}

        with mock.patch("quota_reporters.probe_claude_inference_access", side_effect=probe):
            _, entry = quota_reporters.select_claude_token_cache_entry(cache)
        self.assertEqual(entry["token"], "WORKING_AT")

    def test_an_install_never_writes_into_the_profile_only_entry(self):
        cache = {
            self.PREFIX + "user:profile": {"token": "PROFILE_AT", "refreshToken": "sk-ant-ort01-APP", "expiresAt": 9_999_999_999_999},
            self.PREFIX + "user:inference user:profile user:sessions:claude_code": {
                "token": "OLD_AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 1,
            },
        }
        captured = {}
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "config.json"
            config.write_text(json.dumps({"oauth:tokenCacheV2": "enc"}), encoding="utf-8")
            with mock.patch("quota_reporters.sys.platform", "darwin"), \
                 mock.patch("quota_reporters.claude_application_config_path", return_value=config), \
                 mock.patch("quota_reporters.read_claude_safe_storage_secret", return_value="secret"), \
                 mock.patch("quota_reporters.decrypt_claude_safe_storage_json", side_effect=lambda *_: cache), \
                 mock.patch("quota_reporters.encrypt_claude_safe_storage_json",
                            side_effect=lambda payload, _secret: captured.setdefault("cache", json.loads(json.dumps(payload))) and "enc"), \
                 mock.patch("quota_reporters.probe_claude_inference_access",
                            return_value={"checked": True, "status_code": 200, "lacks_inference": False}):
                quota_reporters.write_claude_token_cache_credentials(
                    {"claudeAiOauth": {"accessToken": "NEW_AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 5}},
                    Path(d), "token_cache_v2",
                )
        written = captured["cache"]
        self.assertEqual(written[self.PREFIX + "user:profile"]["token"], "PROFILE_AT")
        self.assertEqual(written[self.PREFIX + "user:inference user:profile user:sessions:claude_code"]["token"], "NEW_AT")


class ClaudeStripKeepsEachStoresOwnTokenTests(unittest.TestCase):
    """The strip used to write ONE credential -- whichever store won the read -- into every store. That
    is how the app's refused token reached the keychain and replaced a working login (2026-09-17). A
    strip removes the refresh token; it is not a credential install and must not move an access token
    between stores."""

    def test_the_keychain_keeps_its_own_access_token(self):
        picked = {"claudeAiOauth": {"accessToken": "FROM_CACHE", "refreshToken": "sk-ant-ort01-REAL"}}
        keychain_before = {"claudeAiOauth": {"accessToken": "KEYCHAIN_OWN", "refreshToken": "sk-ant-ort01-OTHER"}}
        written = {}
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            with mock.patch("quota_reporters.sys.platform", "darwin"), \
                 mock.patch("quota_reporters.strip_claude_token_cache_refresh_tokens", return_value={"written": True}), \
                 mock.patch("quota_reporters.read_claude_keychain_credentials", return_value=keychain_before), \
                 mock.patch("quota_reporters.write_claude_keychain_credentials",
                            side_effect=lambda c: written.setdefault("keychain", c) is None or True), \
                 mock.patch("quota_reporters.claude_stores_with_real_refresh_token", return_value=[]):
                quota_reporters.strip_claude_refresh_token_from_all_stores(picked, home)
        oauth = written["keychain"]["claudeAiOauth"]
        self.assertEqual(oauth["accessToken"], "KEYCHAIN_OWN", "the strip must not install the picked store's token")
        self.assertEqual(oauth["refreshToken"], quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN)


class ClaudeCredentialSourceOrderTests(unittest.TestCase):
    KEYCHAIN = {"claudeAiOauth": {"refreshToken": "LIVE_RT", "accessToken": "LIVE_AT"}}
    TOKEN_CACHE = {"claudeAiOauth": {"refreshToken": "CACHE_RT", "accessToken": "CACHE_AT"}}
    FILE = {"claudeAiOauth": {"refreshToken": "disabled-by-hub-refresh-token", "accessToken": "STALE_AT"}}

    def test_macos_prefers_token_cache_over_keychain_and_stale_file(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "read_claude_token_cache_credentials", return_value=(self.TOKEN_CACHE, "token_cache_v2")), \
             mock.patch.object(quota_reporters, "read_claude_keychain_credentials", return_value=self.KEYCHAIN), \
             mock.patch.object(quota_reporters, "read_claude_credentials", return_value=self.FILE):
            creds, src = quota_reporters.read_claude_oauth_credentials()
        self.assertEqual(src, "token_cache_v2")
        self.assertEqual(creds["claudeAiOauth"]["refreshToken"], "CACHE_RT")

    def test_macos_prefers_keychain_over_stale_file_when_token_cache_empty(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "read_claude_token_cache_credentials", return_value=(None, "unavailable")), \
             mock.patch.object(quota_reporters, "read_claude_keychain_credentials", return_value=self.KEYCHAIN), \
             mock.patch.object(quota_reporters, "read_claude_credentials", return_value=self.FILE):
            creds, src = quota_reporters.read_claude_oauth_credentials()
        self.assertEqual(src, "keychain")
        self.assertEqual(creds["claudeAiOauth"]["refreshToken"], "LIVE_RT")

    def test_macos_falls_back_to_file_when_keychain_empty(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "read_claude_keychain_credentials", return_value=None), \
             mock.patch.object(quota_reporters, "read_claude_token_cache_credentials", return_value=(None, "unavailable")), \
             mock.patch.object(quota_reporters, "read_claude_credentials", return_value=self.FILE):
            creds, src = quota_reporters.read_claude_oauth_credentials()
        self.assertEqual(src, "credentials_file")

    def test_non_darwin_prefers_file(self):
        with mock.patch.object(quota_reporters.sys, "platform", "linux"), \
             mock.patch.object(quota_reporters, "read_claude_credentials", return_value=self.FILE), \
             mock.patch.object(quota_reporters, "read_claude_keychain_credentials", return_value=self.KEYCHAIN):
            creds, src = quota_reporters.read_claude_oauth_credentials()
        self.assertEqual(src, "credentials_file")


class ClaudeTwoInstallationCredentialTests(unittest.TestCase):
    """Two Claude Code installations on one Mac do not share a credential store.

    The standalone CLI (~/.local/bin/claude) keeps its OAuth record in the keychain item; the copy
    the desktop app bundles runs against the desktop's own user-data dir and safe storage. Reading
    by store order alone picks whichever store happens to be first, not whichever holds the
    credential a human just created.
    """

    # What the desktop store held on 2026-09-12: a credential the guard had already stripped to
    # access-token-only days earlier. It is a valid OAuth record, so store order returned it.
    DESKTOP_STRIPPED = {
        "claudeAiOauth": {
            "accessToken": "DESKTOP_AT",
            "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN,
            "expiresAt": 1789879427427,  # 2026-09-20
        }
    }
    # What a fresh `claude auth login` in the terminal had just put in the keychain.
    TERMINAL_FRESH = {
        "claudeAiOauth": {
            "accessToken": "TERMINAL_AT",
            "refreshToken": "REAL_RT",
            "expiresAt": 1790000000000,
        }
    }

    def test_a_real_refresh_token_outranks_a_stripped_store_that_comes_first(self):
        # The forcing case: four terminal logins in a row were invisible to the guard because the
        # desktop store won every read, so no working refresh token ever reached the pool.
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "read_claude_token_cache_credentials", return_value=(self.DESKTOP_STRIPPED, "token_cache_v2")), \
             mock.patch.object(quota_reporters, "read_claude_keychain_credentials", return_value=self.TERMINAL_FRESH), \
             mock.patch.object(quota_reporters, "read_claude_credentials", return_value=None):
            creds, src = quota_reporters.read_claude_oauth_credentials()
        self.assertEqual(src, "keychain")
        self.assertEqual(creds["claudeAiOauth"]["refreshToken"], "REAL_RT")

    def test_all_stores_stripped_falls_back_to_the_later_access_token(self):
        # After a strip every store is access-token-only; there is no refresh token to prefer, so the
        # longer-lived access token wins rather than whichever store is listed first.
        older = {"claudeAiOauth": {"accessToken": "OLD", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 1_000}}
        newer = {"claudeAiOauth": {"accessToken": "NEW", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 2_000}}
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "read_claude_token_cache_credentials", return_value=(older, "token_cache_v2")), \
             mock.patch.object(quota_reporters, "read_claude_keychain_credentials", return_value=newer), \
             mock.patch.object(quota_reporters, "read_claude_credentials", return_value=None):
            creds, src = quota_reporters.read_claude_oauth_credentials()
        self.assertEqual(src, "keychain")
        self.assertEqual(creds["claudeAiOauth"]["accessToken"], "NEW")

    def test_an_empty_refresh_token_counts_as_stripped(self):
        # Claude Desktop rewrites the CLI keychain credential access-token-only (refreshToken=""),
        # which must not outrank a store that still holds a real one.
        empty_rt = {"claudeAiOauth": {"accessToken": "EMPTY_RT_AT", "refreshToken": "   ", "expiresAt": 9_999_999_999_999}}
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "read_claude_token_cache_credentials", return_value=(empty_rt, "token_cache_v2")), \
             mock.patch.object(quota_reporters, "read_claude_keychain_credentials", return_value=self.TERMINAL_FRESH), \
             mock.patch.object(quota_reporters, "read_claude_credentials", return_value=None):
            creds, src = quota_reporters.read_claude_oauth_credentials()
        self.assertEqual(src, "keychain")


class ClaudeKeychainAccountRankingTests(unittest.TestCase):
    """One keychain service, several account entries, only one of them current.

    `Claude Code-credentials` holds a separate item per account name: the older/desktop lineage
    writes "unknown", a current standalone CLI writes the login name. Returning the first account
    that parses is the same mistake as returning the first store that parses.
    """

    STRIPPED = json.dumps({"claudeAiOauth": {"accessToken": "AT", "refreshToken": quota_reporters.STRIPPED_CLAUDE_REFRESH_TOKEN, "expiresAt": 1789879427427}})
    REAL = json.dumps({"claudeAiOauth": {"accessToken": "AT2", "refreshToken": "REAL_RT", "expiresAt": 1757692682935}})

    def _security(self, by_account):
        def run(argv, **kwargs):
            account = argv[argv.index("-a") + 1]
            payload = by_account.get(account)
            return types.SimpleNamespace(returncode=0 if payload else 1, stdout=payload or "", stderr="")
        return run

    def test_the_account_holding_a_real_refresh_token_wins_over_an_earlier_stripped_one(self):
        # 2026-09-12: "unknown" held a credential the guard had stripped, the login name held the
        # refresh token four terminal logins had produced. "unknown" is tried first, so every read
        # returned the stripped one and the real token sat unseen on the same machine.
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "claude_keychain_account_candidates", return_value=["unknown", "derek"]), \
             mock.patch.object(quota_reporters.subprocess, "run", side_effect=self._security({"unknown": self.STRIPPED, "derek": self.REAL})):
            credentials = quota_reporters.read_claude_keychain_credentials()
        self.assertEqual(credentials["claudeAiOauth"]["refreshToken"], "REAL_RT")

    def test_a_single_account_is_returned_unchanged(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "claude_keychain_account_candidates", return_value=["unknown", "derek"]), \
             mock.patch.object(quota_reporters.subprocess, "run", side_effect=self._security({"unknown": self.STRIPPED})):
            credentials = quota_reporters.read_claude_keychain_credentials()
        self.assertEqual(credentials["claudeAiOauth"]["accessToken"], "AT")

    def test_no_matching_item_reads_as_absent(self):
        with mock.patch.object(quota_reporters.sys, "platform", "darwin"), \
             mock.patch.object(quota_reporters, "claude_keychain_account_candidates", return_value=["unknown"]), \
             mock.patch.object(quota_reporters.subprocess, "run", side_effect=self._security({})):
            self.assertIsNone(quota_reporters.read_claude_keychain_credentials())


class ProbeHeartbeatTest(unittest.TestCase):
    """The heartbeat exists so a guard that runs and fails is distinguishable from one that never
    runs. Before it, a probe that could not produce a reportable payload sent the hub nothing at
    all, which looked exactly like a machine that was switched off -- and the same payload was
    treated as "healthy" locally, so it did not rotate either."""

    CONFIG = {
        "auth_pool_url": "https://quota-report-hub.vercel.app",
        "auth_pool_user_token": "qrp_token",
    }

    def test_failed_probe_still_heartbeats_without_a_quota_payload(self):
        payload = quota_guard.source_probe_error_payload(
            "codex",
            urllib.error.URLError("[Errno 8] nodename nor servname provided"),
        )

        with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True}) as post:
            result = quota_guard.report_current_quota_to_auth_pool(self.CONFIG, "codex", payload)

        self.assertFalse(result["reported"])
        self.assertIsNone(post.call_args.kwargs["quota_payload"])
        heartbeat = post.call_args.kwargs["heartbeat"]
        self.assertEqual(heartbeat["status"], "error")
        self.assertIn("nodename nor servname", heartbeat["error"])
        self.assertEqual(heartbeat["client_version"], quota_guard.CLIENT_VERSION)
        self.assertTrue(heartbeat["reporter_name"])
        self.assertTrue(heartbeat["hostname"])

    def test_rate_limited_probe_without_confirmed_exhaustion_counts_as_a_failure(self):
        # This is the shape that hid a real 0% from the hub: codex is refusing to serve, but the
        # probe could not confirm exhaustion, so there is no quota to report. It must not read as ok.
        payload = {
            "source": "codex",
            "status": "error",
            "error": "codex rate limited but quota exhaustion was not confirmed",
            "account_id": "acct-1",
            "reporter_name": "u@host",
            "hostname": "host",
            "windows": {"5h": None, "1week": None},
        }

        with mock.patch.object(quota_guard, "post_auth_pool_quota", return_value={"ok": True}) as post:
            quota_guard.report_current_quota_to_auth_pool(self.CONFIG, "codex", payload)

        heartbeat = post.call_args.kwargs["heartbeat"]
        self.assertEqual(heartbeat["status"], "error")
        self.assertEqual(heartbeat["error"], "codex rate limited but quota exhaustion was not confirmed")
        self.assertEqual(heartbeat["account_id"], "acct-1")

    def test_missing_auth_pool_config_sends_nothing(self):
        with mock.patch.object(quota_guard, "post_auth_pool_quota") as post:
            result = quota_guard.report_current_quota_to_auth_pool({}, "codex", {"status": "ok"})
        self.assertEqual(result["reason"], "missing_auth_pool_config")
        post.assert_not_called()

    def _failing_report(self, error="codex probe failed"):
        return {"codex": {"heartbeat": {"status": "error", "error": error}}}

    def test_toast_waits_for_the_failure_threshold_then_holds_off_until_the_repeat_window(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "probe-failures.json"
            with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                for run in range(1, quota_guard.PROBE_FAILURE_NOTIFY_THRESHOLD):
                    quota_guard.notify_probe_failures(self._failing_report(), now=1000.0 + run, state_path=state_path)
                notify.assert_not_called()

                result = quota_guard.notify_probe_failures(self._failing_report(), now=2000.0, state_path=state_path)
                self.assertEqual(result["shown"], ["codex:failing"])
                self.assertEqual(notify.call_count, 1)
                self.assertIn("codex probe failed", notify.call_args.args[1])

                # Still failing on the next run, but nagging every 15 minutes trains people to
                # dismiss the toast without reading it.
                quota_guard.notify_probe_failures(self._failing_report(), now=2900.0, state_path=state_path)
                self.assertEqual(notify.call_count, 1)

                quota_guard.notify_probe_failures(
                    self._failing_report(),
                    now=2000.0 + quota_guard.PROBE_FAILURE_REPEAT_SECONDS,
                    state_path=state_path,
                )
                self.assertEqual(notify.call_count, 2)

    def test_recovery_is_announced_once_and_clears_the_streak(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "probe-failures.json"
            with mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
                for run in range(quota_guard.PROBE_FAILURE_NOTIFY_THRESHOLD):
                    quota_guard.notify_probe_failures(self._failing_report(), now=1000.0 + run, state_path=state_path)
                self.assertEqual(notify.call_count, 1)

                healthy = {"codex": {"heartbeat": {"status": "ok"}}}
                result = quota_guard.notify_probe_failures(healthy, now=3000.0, state_path=state_path)
                self.assertEqual(result["shown"], ["codex:recovered"])
                self.assertEqual(result["state"]["codex"], {"consecutive": 0})

                # A recovered source stays quiet on subsequent healthy runs.
                quota_guard.notify_probe_failures(healthy, now=4000.0, state_path=state_path)
                self.assertEqual(notify.call_count, 2)


class SelfUpdateVisibilityTest(unittest.TestCase):
    """The updater's outcome has to leave the machine.

    A guard whose updater has been failing for weeks looked exactly like one that was already
    current: the result was computed before the guard ran and thrown away, and the field that would
    have told them apart lived in the very version the machine had not taken."""

    def test_a_failed_update_is_recorded_without_disturbing_the_applied_sha(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "self-update.json"
            quota_guard.write_self_update_state({"last_applied_sha": "a" * 40}, state_path)
            with mock.patch.object(quota_guard, "github_latest_sha", side_effect=RuntimeError("rate limited")):
                outcome = quota_guard.self_update_skill(
                    state_path=state_path, now=lambda: "2026-09-06T18:00:00Z"
                )
            state = quota_guard.read_self_update_state(state_path)
        self.assertFalse(outcome["ok"])
        self.assertFalse(state["last_ok"])
        self.assertIn("rate limited", state["last_error"])
        self.assertEqual(state["last_checked_at"], "2026-09-06T18:00:00Z")
        # The sha still describes the tree on disk; a failed update is not a downgrade.
        self.assertEqual(state["last_applied_sha"], "a" * 40)

    def test_an_already_current_check_still_records_that_it_ran(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "self-update.json"
            quota_guard.write_self_update_state({"last_applied_sha": "b" * 40}, state_path)
            with mock.patch.object(quota_guard, "github_latest_sha", return_value="b" * 40):
                outcome = quota_guard.self_update_skill(
                    state_path=state_path, now=lambda: "2026-09-06T18:15:00Z"
                )
            state = quota_guard.read_self_update_state(state_path)
        self.assertEqual(outcome["reason"], "already_current")
        self.assertTrue(state["last_ok"])
        self.assertIsNone(state["last_error"])
        self.assertEqual(state["last_checked_at"], "2026-09-06T18:15:00Z")

    def test_the_heartbeat_carries_the_updater_state_beside_the_version(self):
        state = {
            "last_applied_sha": "c" * 40,
            "last_ok": False,
            "last_error": "HTTP Error 403: rate limit exceeded",
            "last_checked_at": "2026-09-06T18:30:00Z",
        }
        with mock.patch.object(quota_guard, "read_self_update_state", return_value=state):
            heartbeat = quota_guard.build_probe_heartbeat("codex", {"status": "ok"})
        self.assertEqual(heartbeat["client_sha"], "c" * 40)
        self.assertFalse(heartbeat["self_update_ok"])
        self.assertEqual(heartbeat["self_update_error"], "HTTP Error 403: rate limit exceeded")
        self.assertEqual(heartbeat["self_update_checked_at"], "2026-09-06T18:30:00Z")


class HubUpgradeDemandTest(unittest.TestCase):
    """A refusal the client only logs is a refusal nobody acts on."""

    def test_the_demand_is_read_from_a_reason_a_notice_or_a_wrapped_result(self):
        self.assertTrue(quota_guard.hub_demands_upgrade({"reason": "reporter_upgrade_required"}))
        self.assertTrue(quota_guard.hub_demands_upgrade(
            {"notices": [{"code": "reporter_upgrade_required", "message": "..."}]}
        ))
        self.assertTrue(quota_guard.hub_demands_upgrade(
            {"ok": True, "result": {"reason": "reporter_upgrade_required"}}
        ))
        self.assertFalse(quota_guard.hub_demands_upgrade({"reason": "healthy"}))
        self.assertFalse(quota_guard.hub_demands_upgrade({"notices": [{"code": "quota_low"}]}))
        self.assertFalse(quota_guard.hub_demands_upgrade(None))

    def test_a_refusal_forces_the_update_past_the_already_current_shortcut(self):
        calls = []
        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "self-update.json"
            outcome = quota_guard.enforce_hub_upgrade_demand(
                {"reason": "reporter_upgrade_required"},
                updater=lambda **kwargs: calls.append(kwargs) or {"ok": True, "updated": True},
                state_path=state_path,
                now=1000.0,
            )
            # force, because the recorded sha claimed we were current and the hub just proved otherwise
            self.assertEqual(calls, [{"force": True}])
            self.assertTrue(outcome["updated"])

            # Every path in the run is refused, so the expensive re-copy is rate limited; the cheap
            # already-current check still runs. A tarball per hub response, four times a run, every
            # fifteen minutes, across a fleet, is how an updater ends up rate limited by GitHub.
            quota_guard.enforce_hub_upgrade_demand(
                {"reason": "reporter_upgrade_required"},
                updater=lambda **kwargs: calls.append(kwargs) or {"ok": True, "updated": False},
                state_path=state_path,
                now=1200.0,
            )
            self.assertEqual(calls[-1], {"force": False})

            # ... and an hour later a machine still being refused tries the full re-copy again.
            quota_guard.enforce_hub_upgrade_demand(
                {"reason": "reporter_upgrade_required"},
                updater=lambda **kwargs: calls.append(kwargs) or {"ok": True, "updated": True},
                state_path=state_path,
                now=1000.0 + quota_guard.SELF_UPDATE_FORCE_INTERVAL_SECONDS + 1,
            )
            self.assertEqual(calls[-1], {"force": True})

    def test_an_update_that_cannot_run_reaches_the_only_person_who_can_fix_it(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(quota_guard, "show_desktop_notification", return_value=True) as notify:
            outcome = quota_guard.enforce_hub_upgrade_demand(
                {"reason": "reporter_upgrade_required"},
                updater=lambda **_: {"ok": False, "updated": False, "error": "HTTP Error 403"},
                state_path=Path(temp_dir) / "self-update.json",
            )
        self.assertFalse(outcome["updated"])
        notify.assert_called_once()
        self.assertIn("HTTP Error 403", notify.call_args.args[1])

    def test_an_ordinary_response_neither_updates_nor_notifies(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                mock.patch.object(quota_guard, "show_desktop_notification") as notify:
            outcome = quota_guard.enforce_hub_upgrade_demand(
                {"ok": True, "reason": "healthy"},
                updater=lambda **_: self.fail("must not run the updater"),
                state_path=Path(temp_dir) / "self-update.json",
            )
        self.assertEqual(outcome, {"demanded": False})
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
