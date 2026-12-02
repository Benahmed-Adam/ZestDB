import argparse
import json
import statistics
import time
import warnings

import zestdb

# The benchmark talks to a local test server: the warning about an unencrypted or unverified connection is expected
warnings.filterwarnings("ignore", category=zestdb.InsecureConnectionWarning)


def base_parser(description: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=7321)
    p.add_argument("--user", default="bob")
    p.add_argument("--password", default="bob")
    p.add_argument("--ssl", action="store_true", help="connect over TLS (server started with useSSL: true); the certificate is not verified")
    p.add_argument("--json", metavar="PATH", help="also write the results to this JSON file")
    return p


def conn_args(args: argparse.Namespace) -> tuple:
    """Plain values (picklable for worker processes) to pass to connect_with(*conn_args(args))."""
    return (args.host, args.port, args.user, args.password, args.ssl)


def connect_with(host: str, port: int, user: str, password: str, tls: bool) -> zestdb.Client:
    # No reply timeout: a 250,000-command batch or a restore can take longer than the default
    return zestdb.connect(host, port=port, username=user, password=password, tls=tls, timeout=None)


def connect(args: argparse.Namespace) -> zestdb.Client:
    return connect_with(*conn_args(args))


def timed(pipe: zestdb.Pipeline) -> tuple[float, list]:
    """Send the queued commands, return (latency in ms, results; failed commands as exceptions)."""
    t0 = time.perf_counter()
    results = pipe.execute()
    return (time.perf_counter() - t0) * 1000.0, results


def summarize(latencies_ms: list[float]) -> dict:
    s = sorted(latencies_ms)
    n = len(s)
    return {
        "count": n,
        "avg": statistics.mean(s),
        "med": statistics.median(s),
        "p95": s[min(n - 1, int(n * 0.95))],
        "p99": s[min(n - 1, int(n * 0.99))],
        "best": s[0],
        "worst": s[-1],
    }


def int_list(text: str) -> list[int]:
    return [int(x.replace("_", "")) for x in text.split(",")]


def write_json(path: str | None, results: list[dict]) -> None:
    if path:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
        print(f"Results written to {path}")
