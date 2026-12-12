import base64
import json
import os
import socket
import struct
import time


class LocalWebSocket:
    def __init__(self, path, timeout=8):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.deadline = time.monotonic() + timeout
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.pid, uid, _ = struct.unpack(
            "3i", self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if uid != os.getuid() or self.pid <= 0:
            raise ValueError("socket peer mismatch")
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (
                "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: "
                + key
                + "\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        header = b""
        while not header.endswith(b"\r\n\r\n"):
            header += self.read_exact(1)
            if len(header) > 16384:
                raise ValueError("upgrade response too large")
        if not header.startswith(b"HTTP/1.1 101 "):
            raise ValueError("websocket upgrade failed")

    def read_exact(self, n):
        out = b""
        while len(out) < n:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("app-server inspection timed out")
            self.sock.settimeout(remaining)
            b = self.sock.recv(n - len(out))
            if not b:
                raise EOFError("socket closed")
            out += b
        return out

    def send(self, payload, opcode=1):
        data = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, separators=(",", ":")).encode()
        )
        n = len(data)
        mask = os.urandom(4)
        head = bytes([0x80 | opcode]) + (
            bytes([0x80 | n])
            if n < 126
            else bytes([0x80 | 126]) + struct.pack("!H", n)
            if n < 65536
            else bytes([0x80 | 127]) + struct.pack("!Q", n)
        )
        self.sock.sendall(
            head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        )

    def receive(self):
        chunks = []
        while True:
            a, b = self.read_exact(2)
            size = b & 127
            if size == 126:
                size = struct.unpack("!H", self.read_exact(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self.read_exact(8))[0]
            if size > 4 * 1024 * 1024 or b & 128:
                raise ValueError("invalid frame")
            data = self.read_exact(size)
            opcode = a & 15
            if opcode == 9:
                self.send(data, 10)
                continue
            if opcode == 8:
                raise EOFError("closed")
            if opcode not in (0, 1):
                continue
            chunks.append(data)
            if a & 128:
                return json.loads(b"".join(chunks))

    def call(self, i, method, params):
        self.send({"id": i, "method": method, "params": params})
        while True:
            msg = self.receive()
            if msg.get("id") == i:
                if "error" in msg:
                    raise RuntimeError("RPC rejected " + method)
                return msg["result"]


def inspect_managed_server(path, timeout=8):
    ws = LocalWebSocket(path, timeout)
    try:
        ws.call(
            1, "initialize", {"clientInfo": {"name": "quota-guard", "version": "1"}}
        )
        ws.send({"method": "initialized", "params": {}})
        identity = ws.call(2, "account/read", {"refreshToken": False})
        account = identity.get("account") or {}
        workspace = identity.get("workspaceRouting") or {}
        loaded = ws.call(3, "thread/loaded/list", {"limit": 100})
        if not isinstance(loaded, dict) or not isinstance(loaded.get("data"), list):
            raise ValueError("invalid thread inventory")
        if loaded.get("nextCursor"):
            return {"status": "unknown", "reason": "too_many_threads"}
        states = []
        for i, tid in enumerate(loaded["data"], 4):
            states.append(
                ws.call(i, "thread/read", {"threadId": tid, "includeTurns": False})[
                    "thread"
                ]["status"]["type"]
            )
        active = sum(s not in ("idle", "systemError", "notLoaded") for s in states)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(max(0.01, ws.deadline - time.monotonic()))
            peer.connect(str(path))
            current_pid, current_uid, _ = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
        if current_pid != ws.pid or current_uid != os.getuid():
            return {"status": "unknown", "reason": "socket_peer_changed"}
        return {
            "status": "active" if active else "idle",
            "reason": "app_server_read",
            "app_server_pid": ws.pid,
            "active_thread_count": active,
            "email": account.get("email"),
            "workspace_id": workspace.get("chatgptAccountId"),
        }
    finally:
        ws.sock.close()
