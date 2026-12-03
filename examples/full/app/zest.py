"""One zestdb client per node and user, shared by the app's threads.

Every call is recorded in `trace` with its node, return code and duration, so each page can show what it sent.
"""
import contextvars
import enum
import threading
import time
import warnings
from typing import Any

import zestdb

# The app talks to the nodes over the Compose network, without TLS
warnings.filterwarnings("ignore", category=zestdb.InsecureConnectionWarning)

trace: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar("trace", default=None)


def _show(value: Any) -> str:
    return f"{type(value).__name__}.{value.name}" if isinstance(value, enum.Enum) else repr(value)


def _describe(name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    parts = [_show(a) for a in args] + [f"{k}={_show(v)}" for k, v in kwargs.items()]
    return f"{name}({', '.join(parts)})"[:160]


def _code(result: Any) -> int | None:
    if isinstance(result, zestdb.ZestError):
        return result.code
    return int(result.code) if isinstance(result, zestdb.Reply) else 0


def _record(node: str, calls: list[str], results: list[Any], start: float) -> None:
    log = trace.get()
    if log is not None:
        ms = round((time.perf_counter() - start) * 1000, 2)
        log.extend({"node": node, "command": call, "code": _code(result), "ms": ms} for call, result in zip(calls, results))


class _Calls:
    """Runs the methods of `target()` at once and records each call."""

    def __init__(self, node: "Node", target: Any, prefix: str = "") -> None:
        self._node, self._target, self._prefix = node, target, prefix

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            method = getattr(self._target(), name)
            start, result = time.perf_counter(), None
            try:
                result = method(*args, **kwargs)
                return result
            except zestdb.ZestError as e:
                result = e
                raise
            finally:
                _record(self._node.name, [_describe(self._prefix + name, args, kwargs)], [result], start)
        return call


class Batch:
    """A zestdb pipeline whose commands are recorded when it runs: they share one round trip."""

    def __init__(self, node: "Node", raise_on_error: bool) -> None:
        self._node = node
        self._pipe = node.client.pipeline(raise_on_error=raise_on_error)
        self._calls: list[str] = []
        self.admin = _Queue(self, self._pipe.admin, "admin.")

    def __getattr__(self, name: str) -> Any:
        return getattr(_Queue(self, self._pipe, ""), name)

    def execute(self) -> list[Any]:
        start, results = time.perf_counter(), []
        try:
            results = self._pipe.execute()
            return results
        except zestdb.ZestError as e:
            results = e.results or []
            raise
        finally:
            _record(self._node.name, self._calls, results, start)
            self._calls = []


class _Queue:
    def __init__(self, batch: Batch, target: Any, prefix: str) -> None:
        self._batch, self._target, self._prefix = batch, target, prefix

    def __getattr__(self, name: str) -> Any:
        def queue(*args: Any, **kwargs: Any) -> Batch:
            getattr(self._target, name)(*args, **kwargs)
            self._batch._calls.append(_describe(self._prefix + name, args, kwargs))
            return self._batch
        return queue


class Node(_Calls):
    """A node of the cluster, reached as one user. Connects on first use: the node may not be up yet."""

    def __init__(self, name: str, address: str, user: str, password: str) -> None:
        super().__init__(self, lambda: self.client)
        host, port = address.rsplit(":", 1)
        self.name = name
        self._args = (host, int(port), user, password)
        self._client: zestdb.Client | None = None
        self._lock = threading.Lock()
        self.admin = _Calls(self, lambda: self.client.admin, "admin.")

    @property
    def client(self) -> zestdb.Client:
        with self._lock:
            if self._client is None:
                host, port, user, password = self._args
                self._client = zestdb.connect(host, port=port, username=user, password=password, timeout=5, connect_timeout=5)
            return self._client

    def pipeline(self, *, raise_on_error: bool = True) -> Batch:
        return Batch(self, raise_on_error)
