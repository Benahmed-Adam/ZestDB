"""A minimal ZestDB client: one TCP connection per node and user, shared by the app's threads.

Every command is recorded in `trace` with its node, code and duration, so each page can show what it sent.
"""
import contextvars
import hashlib
import json
import socket
import struct
import threading
import time

trace: contextvars.ContextVar[list | None] = contextvars.ContextVar("trace", default=None)


class ZestError(Exception):
    def __init__(self, code: int, reply: dict):
        message = reply.get("response") if isinstance(reply.get("response"), str) else ""
        super().__init__(f"ZestDB returned code {code}" + (f": {message}" if message else ""))
        self.code = code
        self.reply = reply


def quote(value: str) -> str:
    """A value between double quotes, as every command expects it."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _item(data: bytes) -> bytes:
    return struct.pack("!I", len(data)) + data


class Zest:
    def __init__(self, node: str, address: str, user: str, password: str):
        host, port = address.rsplit(":", 1)
        self.node = node
        self.address = (host, int(port))
        self.token = f"{user}.{hashlib.sha256((user + password).encode()).hexdigest()}"
        self.lock = threading.Lock()
        self.sock = None

    def _connect(self) -> None:
        self.sock = socket.create_connection(self.address, timeout=5)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        reply = self._send([f"Authorization: {self.token}"])[0]
        if reply["code"] != 0:
            self.sock.close()
            self.sock = None
            raise ZestError(reply["code"], reply)

    def _send(self, commands: list[str]) -> list[dict]:
        payload = b"".join(_item(c.encode()) for c in commands)
        self.sock.sendall(_item(payload))
        buf = b""
        while not buf.endswith(b"}\n"):
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise ConnectionError(f"{self.node} closed the connection")
            buf += chunk
        return [json.loads(part) for part in buf.decode().strip().split("\r\n\r\n")]

    def batch(self, commands: list[str]) -> list[dict]:
        """Runs the commands in one round trip and returns their replies, without raising on error codes."""
        start = time.perf_counter()
        with self.lock:
            # Reconnect once: the server closes idle connections after IdleTimeout, and a restarted node drops them.
            # shortcut: a link lost after the server ran the batch runs it twice; fine for a demo, not for incr in production
            for attempt in (1, 2):
                try:
                    if self.sock is None:
                        self._connect()
                    replies = self._send(commands)
                    break
                except (OSError, ConnectionError):
                    self.sock = None
                    if attempt == 2:
                        raise
        log = trace.get()
        if log is not None:
            ms = (time.perf_counter() - start) * 1000
            for command, reply in zip(commands, replies):
                log.append({"node": self.node, "command": command[:160], "code": reply["code"], "ms": round(ms, 2)})
        return replies

    def run(self, command: str, ok: tuple[int, ...] = (0,)) -> dict:
        """Runs one command; raises ZestError unless its code is in `ok`."""
        reply = self.batch([command])[0]
        if reply["code"] not in ok:
            raise ZestError(reply["code"], reply)
        return reply

    def value(self, command: str, ok: tuple[int, ...] = (0,)):
        """The response of one command."""
        return self.run(command, ok)["response"]
