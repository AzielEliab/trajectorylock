"""Dependency-light local HTTP workbench. Loopback by default (127.0.0.1:8874)."""

from __future__ import annotations

import argparse
import errno
import os
import sys
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .example import EXAMPLE_CASE
from .integrity import canonical_hash, sha256_file
from .pipeline import analyze_case
from .scope import AUTHOR, DEFAULT_PORT, GUARDRAIL, LIMITATION, LOOPBACK, SPEC, __version__


def port_number(value: str) -> int:
    """argparse type for --port: a whole number from 0 to 65535 (0 = OS-picked free port).

    Rejects out-of-range values up front with a usage error (exit 2) instead of
    letting the bind fail later with OverflowError.
    """
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"port must be a whole number from 0 to 65535 (got {value!r})"
        ) from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(
            f"port must be a whole number from 0 to 65535 (got {port})"
        )
    return port

STATIC = Path(__file__).with_name("static")
MAX_BODY = 10_000_000


class Handler(BaseHTTPRequestHandler):
    server_version = "TrajectoryLock/0.1"

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_BODY:
            raise ValueError("request exceeds 10 MB")
        return json.loads(self.rfile.read(length) or b"{}")

    def _health(self) -> dict:
        return {
            "status": "ok",
            "ok": True,
            "version": __version__,
            "spec": SPEC,
            "loopback": True,
            "telemetry": False,
            "certified_instrument": False,
            "author": AUTHOR,
            "limitation": LIMITATION,
            "guardrail": GUARDRAIL,
        }

    def _wants_json(self) -> bool:
        accept = (self.headers.get("Accept") or "").lower()
        if "text/html" in accept:
            return False
        return "application/json" in accept

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            return self._json(200, self._health())
        if path == "/api/example":
            return self._json(200, EXAMPLE_CASE)
        if path == "/api/doctor":
            from .doctor import run_doctor
            import io
            import contextlib

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = run_doctor(as_json=True)
            payload = json.loads(buf.getvalue() or "{}")
            payload["exit_code"] = code
            return self._json(200 if code == 0 else 500, payload)
        if path in ("/", "/index.html"):
            if path == "/" and self._wants_json():
                return self._json(200, self._health())
            return self._bytes(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/style.css" and (STATIC / "style.css").is_file():
            return self._bytes(200, (STATIC / "style.css").read_bytes(), "text/css; charset=utf-8")
        self._json(404, {"error": "not found"})

    def do_POST(self):
        try:
            body = self._body()
            path = urlparse(self.path).path
            if path == "/api/analyze":
                result = analyze_case(body)
                return self._json(200, result)
            if path == "/api/imagery":
                from .imagery import pull_for_case

                return self._json(200, pull_for_case(body.get("case", body)))
            if path == "/api/review":
                from .imagery import review_case

                return self._json(200, review_case(body))
            if path == "/api/hash":
                return self._json(200, {"files": [sha256_file(p) for p in body.get("paths", [])]})
            if path == "/api/fingerprint":
                case = body.get("case", body)
                return self._json(
                    200,
                    {
                        "sha256": canonical_hash(case),
                        "certified_instrument": False,
                        "guardrail": GUARDRAIL,
                    },
                )
            self._json(404, {"error": "not found"})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc), "guardrail": GUARDRAIL})
        except Exception:  # pragma: no cover - server boundary
            self._json(500, {"error": "internal error", "guardrail": GUARDRAIL})

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}")


# --- Port fallback (ARCH-001 port collisions) ---------------------------------
# The documented default port stays the first try. When the caller did not pick a
# port and the default is taken (EADDRINUSE on bind), bind the next free port in
# default..default+PORT_FALLBACK_SPAN directly (no connect_ex probe). An explicit
# --port never moves: it fails with an accurate "already in use" message.
PORT_FALLBACK_SPAN = 20


def port_in_use(exc: OSError) -> bool:
    return exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048


def bind_with_fallback(factory, host: str, port: int, fallback: bool):
    """Call factory(host, candidate) which binds; return (server, bound_port).

    factory must raise OSError (or the app's own bind error) when the port is taken.
    """
    port = int(port)
    if not fallback or port <= 0:
        return factory(host, port), port
    last_exc: OSError | None = None
    for candidate in range(port, min(port + PORT_FALLBACK_SPAN, 65535) + 1):
        try:
            return factory(host, candidate), candidate
        except OSError as exc:
            if not port_in_use(exc):
                raise
            last_exc = exc
    raise OSError(
        errno.EADDRINUSE,
        f"no free port in {port}-{min(port + PORT_FALLBACK_SPAN, 65535)} ({last_exc})",
    )


def cli_port_choice(port, default_port: int, argv=None, env_names=()):
    """Return (port, fallback). fallback is False when --port (or a port env var) was given."""
    # argv=None means the process arguments; pass the argv that argparse parsed.
    args = list(sys.argv[1:] if argv is None else argv)
    if any(a == "--port" or a.startswith("--port=") for a in args):
        return (default_port if port is None else int(port)), False
    for name in env_names:
        raw = (os.environ.get(name) or "").strip()
        if raw:
            try:
                return int(raw), False
            except ValueError:
                raise ValueError(f"{name} must be an integer port (got {raw!r}).") from None
    return (default_port if port is None else int(port)), True
# --- end port fallback --------------------------------------------------------


def make_server(host: str, port: int) -> ThreadingHTTPServer:
    if host not in LOOPBACK:
        raise ValueError(f"UI binds loopback only ({', '.join(sorted(LOOPBACK))}); refused {host!r}")
    return ThreadingHTTPServer((host, port), Handler)


def serve(host: str = "127.0.0.1", port: int = DEFAULT_PORT, *, fallback: bool = False) -> None:
    requested_port = port
    server, _bound = bind_with_fallback(make_server, host, port, fallback)
    bound_port = int(server.server_address[1])
    if bound_port != int(requested_port):
        print(
            f"Port {requested_port} is already in use (by TrajectoryLock or another local app); "
            f"using port {bound_port} instead."
        )
    port = bound_port
    print(f"Open http://{host}:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="TrajectoryLock local workbench (loopback).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=port_number, default=DEFAULT_PORT)
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Permit non-loopback bind (Docker). Default refuses 0.0.0.0.",
    )
    args = parser.parse_args(argv)
    port, fallback = cli_port_choice(args.port, DEFAULT_PORT, argv=argv)
    if args.allow_non_loopback:
        server, _bound = bind_with_fallback(
            lambda h, p: ThreadingHTTPServer((h, p), Handler), args.host, port, fallback
        )
        bound_port = int(server.server_address[1])
        if bound_port != port:
            print(
                f"Port {port} is already in use (by TrajectoryLock or another local app); "
                f"using port {bound_port} instead."
            )
        print(f"Open http://{args.host}:{bound_port}/")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    serve(host=args.host, port=port, fallback=fallback)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
