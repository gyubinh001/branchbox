"""HTTP service tests: the JSON API and the metrics endpoint."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from branchbox.core import Engine
from branchbox.service import BranchboxServer
from branchbox.store import Store
from tests.fake_virtax import FakeCluster


@pytest.fixture()
def server(cluster: FakeCluster, tmp_path):
    engine = Engine(cluster, Store(tmp_path / "state.json"))
    srv = BranchboxServer(("127.0.0.1", 0), engine)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    host, port = srv.server_address
    base = f"http://{host}:{port}"
    try:
        yield base, engine, cluster
    finally:
        srv.shutdown()
        srv.server_close()


def call(base: str, method: str, path: str, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "json" in ctype else raw.decode())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_dashboard_and_health(server):
    base, _, _ = server
    status, body = call(base, "GET", "/")
    assert status == 200 and "branchbox" in body
    status, body = call(base, "GET", "/healthz")
    assert status == 200 and body["ok"] is True


def test_full_box_lifecycle_over_http(server):
    base, engine, cluster = server
    cluster.exec_results["sh -lc echo hi"] = (0, "hi\n")

    status, box = call(base, "POST", "/v1/boxes", {"name": "web"})
    assert status == 201 and box["name"] == "web"
    box_id = box["id"]

    status, res = call(base, "POST", f"/v1/boxes/{box_id}/run", {"cmd": "echo hi"})
    assert status == 200
    assert res["exit_code"] == 0 and res["rolled_back"] is False
    assert res["output"] == "hi\n"

    cluster.exec_results["sh -lc exit 7"] = (7, "oops")
    status, res = call(base, "POST", f"/v1/boxes/{box_id}/run", {"cmd": ["sh", "-lc", "exit 7"]})
    assert status == 200 and res["rolled_back"] is True and res["exit_code"] == 7

    status, snap = call(base, "POST", f"/v1/boxes/{box_id}/snapshot", {"label": "v1"})
    assert status == 200 and snap["point"]["kind"] == "snapshot"

    status, child = call(base, "POST", f"/v1/boxes/{box_id}/fork", {"name": "web-branch"})
    assert status == 200 and child["parent"] == box_id

    status, rewound = call(base, "POST", f"/v1/boxes/{box_id}/rewind", {})
    assert status == 200 and rewound["machine"] != box["machine"]

    status, slept = call(base, "POST", f"/v1/boxes/{box_id}/sleep", {})
    assert status == 200 and slept["state"] == "asleep"
    status, woke = call(base, "POST", f"/v1/boxes/{box_id}/wake", {})
    assert status == 200 and woke["state"] == "running"

    status, listing = call(base, "GET", "/v1/boxes")
    assert status == 200 and len(listing["boxes"]) == 2

    status, metrics = call(base, "GET", "/metrics")
    assert status == 200
    assert "branchbox_runs_total" in metrics and "branchbox_rollbacks_total" in metrics
    assert 'result="rolled_back"' in metrics

    status, gone = call(base, "DELETE", f"/v1/boxes/{box_id}")
    assert status == 200 and gone["box"] == box_id
    status, err = call(base, "GET", f"/v1/boxes/{box_id}")
    assert status == 404

    status, _ = call(base, "POST", "/v1/boxes/nope/run", {"cmd": "true"})
    assert status == 404
    status, err = call(base, "POST", f"/v1/boxes/{child['id']}/run", {"cmd": []})
    assert status == 400 and "cmd" in err["error"]
