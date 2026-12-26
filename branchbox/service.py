"""HTTP service in front of a Branchbox :class:`Engine`.

Standard library only (``http.server.ThreadingHTTPServer``), JSON in and out.
Every route maps to one Engine call; nothing is done here that the ``bb`` CLI
cannot do, so the service is just another front for the same engine.

Routes

    GET    /                       dashboard (a tiny live page)
    GET    /healthz                liveness + cluster build
    GET    /metrics                Prometheus text
    GET    /v1/boxes               every box and the template
    POST   /v1/boxes               {"name", "from_point", "note"} -> box
    GET    /v1/boxes/{id}          one box (phase refreshed)
    DELETE /v1/boxes/{id}          destroy a box
    POST   /v1/boxes/{id}/run      {"cmd": [...], "cwd", "env", "timeout", "txn", "label"}
    POST   /v1/boxes/{id}/snapshot {"label"}
    POST   /v1/boxes/{id}/fork     {"name", "from_point", "note"}
    POST   /v1/boxes/{id}/rewind   {"point"}
    POST   /v1/boxes/{id}/sleep    {}
    POST   /v1/boxes/{id}/wake     {}
"""

from __future__ import annotations

import json
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import virtax

from .core import BoxNotFound, BranchboxError, Engine
from .dashboard import DASHBOARD_HTML

BOX_PATH = re.compile(r"^/v1/boxes/([A-Za-z0-9_\-]+)(?:/([a-z]+))?/?$")


class BranchboxServer(ThreadingHTTPServer):
    """One HTTP thread per request. Locking lives in the Engine: operations on
    the same box are serialised by that box's lock, while different boxes are
    served concurrently."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], engine: Engine):
        super().__init__(address, Handler)
        self.engine = engine


class Handler(BaseHTTPRequestHandler):
    server: BranchboxServer
    protocol_version = "HTTP/1.1"

    # -- plumbing -----------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # quieter log
        if self.server.engine is not None:
            print("http:", fmt % args, flush=True)

    def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, default=str).encode("utf-8"))

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError as error:
            raise BranchboxError(f"body is not JSON: {error}") from error
        if not isinstance(parsed, dict):
            raise BranchboxError("body must be a JSON object")
        return parsed

    # -- verbs --------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        engine = self.server.engine
        try:
            if path in ("/", "/index.html"):
                return self._send(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/healthz":
                build = None
                try:
                    build = engine.client.cluster.version().build
                except Exception:  # noqa: BLE001 — health should answer anyway
                    build = None
                return self._json(200, {"ok": True, "cluster_build": build})
            if path == "/metrics":
                return self._send(200, engine.metrics.render().encode("utf-8"),
                                  "text/plain; version=0.0.4; charset=utf-8")
            if path == "/v1/boxes":
                return self._json(200, {
                    "template": engine.store.get_template(),
                    "boxes": [engine.get_box(b["id"]) for b in engine.list_boxes()],
                })
            match = BOX_PATH.match(path)
            if match and not match.group(2):
                return self._json(200, engine.get_box(match.group(1)))
            return self._json(404, {"error": "not found"})
        except BoxNotFound as error:
            return self._json(404, {"error": str(error)})
        except BranchboxError as error:
            return self._json(400, {"error": str(error)})
        except virtax.VirtaxError as error:
            return self._json(502, {"error": f"virtax: {error}", "kind": type(error).__name__})
        except Exception as error:  # noqa: BLE001
            return self._json(500, {"error": f"{type(error).__name__}: {error}"})

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        engine = self.server.engine
        try:
            body = self._body()
            if path == "/v1/boxes":
                box = engine.create_box(
                    name=body.get("name"),
                    from_point=body.get("from_point"),
                    note=body.get("note", ""),
                )
                return self._json(201, box)
            match = BOX_PATH.match(path)
            if not match:
                return self._json(404, {"error": "not found"})
            box_id, action = match.group(1), match.group(2)
            if action is None:
                return self._json(405, {"error": "method not allowed"})
            # The Engine takes the per-box lock; other boxes are not blocked.
            if action == "run":
                cmd = body.get("cmd")
                if isinstance(cmd, str):
                    cmd = ["sh", "-lc", cmd]
                if not isinstance(cmd, list) or not cmd:
                    raise BranchboxError('"cmd" must be a non-empty list, or a string for sh -lc')
                result = engine.run(
                    box_id, [str(c) for c in cmd],
                    cwd=body.get("cwd"), env=body.get("env"),
                    timeout=body.get("timeout"),
                    txn=bool(body.get("txn", True)),
                    label=body.get("label", ""),
                )
            elif action == "snapshot":
                result = engine.snapshot(box_id, label=body.get("label", ""))
            elif action == "fork":
                result = engine.fork_box(box_id, name=body.get("name"),
                                         from_point=body.get("from_point"),
                                         note=body.get("note", ""))
            elif action == "rewind":
                result = engine.rewind(box_id, point_id=body.get("point") or body.get("point_id"))
            elif action == "sleep":
                result = engine.sleep(box_id)
            elif action == "wake":
                result = engine.wake(box_id)
            elif action == "destroy":
                result = engine.destroy(box_id)
            else:
                return self._json(404, {"error": f"unknown action {action!r}"})
            return self._json(200, result)
        except BoxNotFound as error:
            return self._json(404, {"error": str(error)})
        except BranchboxError as error:
            return self._json(400, {"error": str(error)})
        except virtax.VirtaxError as error:
            return self._json(502, {"error": f"virtax: {error}", "kind": type(error).__name__})
        except Exception as error:  # noqa: BLE001
            return self._json(500, {"error": f"{type(error).__name__}: {error}"})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        engine = self.server.engine
        try:
            match = BOX_PATH.match(path)
            if not match or match.group(2):
                return self._json(404, {"error": "not found"})
            return self._json(200, engine.destroy(match.group(1)))
        except BoxNotFound as error:
            return self._json(404, {"error": str(error)})
        except BranchboxError as error:
            return self._json(400, {"error": str(error)})
        except virtax.VirtaxError as error:
            return self._json(502, {"error": f"virtax: {error}"})
        except Exception as error:  # noqa: BLE001
            return self._json(500, {"error": f"{type(error).__name__}: {error}"})


def serve(engine: Engine, host: str = "127.0.0.1", port: int = 8787) -> None:
    server = BranchboxServer((host, port), engine)
    print(f"branchbox listening on http://{host}:{port}  (dashboard at /)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
