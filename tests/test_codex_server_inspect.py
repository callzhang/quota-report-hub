import sys
import os
import struct
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "skills/quota-reporter/scripts")
)
import codex_server_inspect as inspect


class TestCodexServerInspect(unittest.TestCase):
    def run_inspect(self, states, cursor=None):
        ws = mock.Mock()
        ws.pid = 42
        ws.deadline = time.monotonic() + 30

        def call(_, method, params):
            if method == "initialize":
                return {}
            if method == "account/read":
                return {"account": {"email": "test@example.invalid"}}
            if method == "thread/loaded/list":
                return {"data": list(states), "nextCursor": cursor}
            if method == "thread/read":
                return {"thread": {"status": {"type": states[params["threadId"]]}}}
            raise AssertionError(method)

        ws.call.side_effect = call
        peer = mock.MagicMock()
        peer.__enter__.return_value.getsockopt.return_value = struct.pack(
            "3i", 42, os.getuid(), 0
        )
        with (
            mock.patch.object(inspect, "LocalWebSocket", return_value=ws),
            mock.patch.object(inspect.socket, "socket", return_value=peer),
            mock.patch.object(inspect.socket, "SO_PEERCRED", 17, create=True),
        ):
            result = inspect.inspect_managed_server("/tmp/test.sock")
        ws.sock.close.assert_called_once()
        return result

    def test_live_thread_blocks_restart(self):
        result = self.run_inspect({"a": "idle", "b": "active"})
        self.assertEqual(result["status"], "active")
        self.assertEqual(result["active_thread_count"], 1)
        self.assertEqual(result["app_server_pid"], 42)

    def test_idle_and_system_error_are_not_running(self):
        result = self.run_inspect({"a": "idle", "b": "systemError"})
        self.assertEqual(result["status"], "idle")

    def test_unrecognized_status_is_not_treated_as_idle(self):
        self.assertEqual(self.run_inspect({"a": "futureStatus"})["status"], "active")

    def test_incomplete_thread_inventory_is_unknown(self):
        self.assertEqual(self.run_inspect({}, cursor="next")["status"], "unknown")

    def test_missing_thread_inventory_fails_closed(self):
        ws = mock.Mock()
        ws.call.side_effect = [{}, {"account": {}}, {}]
        with mock.patch.object(inspect, "LocalWebSocket", return_value=ws):
            with self.assertRaises(ValueError):
                inspect.inspect_managed_server("/tmp/test.sock")
        ws.sock.close.assert_called_once()
