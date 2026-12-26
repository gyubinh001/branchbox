"""Unit tests for the Branchbox engine against the in-memory FakeCluster."""

from __future__ import annotations

import time

import pytest

from branchbox.core import BranchboxError, BoxNotFound, Engine
from branchbox.store import Store
from tests.fake_virtax import FakeCluster


@pytest.fixture()
def engine(cluster: FakeCluster, tmp_path) -> Engine:
    store = Store(tmp_path / "state.json")
    return Engine(cluster, store)


def test_template_builds_a_point_and_removes_the_template_machine(cluster, engine):
    tpl = engine.ensure_template()
    assert tpl["point"] in cluster.points
    assert cluster.points[tpl["point"]]["ready"] is True
    # the template machine is gone, but its disk stays (the point's disk)
    assert cluster.machines == {}
    assert tpl["boot_disk"] in cluster.disks
    # a network was created for the sandboxes
    assert len(cluster.networks) == 1
    # a second call does not rebuild
    calls_before = len(cluster.calls)
    assert engine.ensure_template()["point"] == tpl["point"]
    assert len(cluster.calls) == calls_before


def test_create_box_forks_from_the_template_point(cluster, engine):
    tpl = engine.ensure_template()
    box = engine.create_box(name="alpha")
    assert box["machine"] in cluster.machines
    assert box["points"][0]["id"] == tpl["point"]
    assert box["points"][0]["owned"] is False
    m = cluster.machines[box["machine"]]
    assert m["from"] == tpl["point"]
    assert m["name"] == "alpha"
    # the box's net device: same name as the point's, our network, egress closed by default
    net = [d for d in m["devices"] if hasattr(d, "network")][0]
    assert net.name == "eth0"
    assert net.egress is False
    # the copy-on-write boot disk is a copy of the template disk, not the template disk
    assert m["disks"][0] != tpl["boot_disk"]
    assert cluster.disks[m["disks"][0]]["copy_of"] == tpl["boot_disk"]


def test_transactional_run_commits_on_success(cluster, engine):
    box = engine.create_box(name="alpha")
    cluster.exec_results["echo hi"] = (0, "hi\n")
    res = engine.run(box["id"], ["echo", "hi"])
    assert res["exit_code"] == 0
    assert res["rolled_back"] is False
    assert res["output"] == "hi\n"
    assert res["checkpoint"] in cluster.points
    assert res["timings"]["capture_ms"] >= 0
    rec = engine.get_box(box["id"])
    assert rec["machine"] == box["machine"]
    assert [p["kind"] for p in rec["points"]] == ["base", "checkpoint"]
    assert rec["points"][-1]["owned"] is True


def test_transactional_run_rolls_back_on_failure(cluster, engine):
    box = engine.create_box(name="alpha")
    old_machine = box["machine"]
    old_disk = cluster.machines[old_machine]["disks"][0]
    cluster.exec_results["sh -c exit 3"] = (3, "boom\n")
    res = engine.run(box["id"], ["sh", "-c", "exit 3"])
    assert res["exit_code"] == 3
    assert res["rolled_back"] is True
    assert res["output"] == "boom\n"
    rec = engine.get_box(box["id"])
    assert rec["machine"] != old_machine
    assert old_machine not in cluster.machines
    assert old_disk not in cluster.disks  # removed with the damaged machine
    # the new machine came from the checkpoint captured before the command
    new_m = cluster.machines[rec["machine"]]
    assert new_m["from"] == res["checkpoint"]
    assert new_m["phase"] == "running"
    run_event = [e for e in rec["events"] if e["op"] == "run"][-1]
    assert run_event["rolled_back"] is True
    assert run_event["timings"]["rollback_ms"] >= 0


def test_non_transactional_run_keeps_the_machine(cluster, engine):
    box = engine.create_box(name="alpha")
    cluster.exec_results["sh -c exit 3"] = (3, "boom")
    res = engine.run(box["id"], ["sh", "-c", "exit 3"], txn=False)
    assert res["exit_code"] == 3
    assert res["rolled_back"] is False
    rec = engine.get_box(box["id"])
    assert rec["machine"] == box["machine"]


def test_rewind_defaults_to_the_latest_point(cluster, engine):
    box = engine.create_box(name="alpha")
    cluster.exec_results["echo hi"] = (0, "hi\n")
    engine.run(box["id"], ["echo", "hi"])
    rec = engine.get_box(box["id"])
    latest = rec["points"][-1]["id"]
    old_machine = rec["machine"]
    rewind = engine.rewind(box["id"])
    assert rewind["machine"] != old_machine
    assert cluster.machines[rewind["machine"]]["from"] == latest
    assert old_machine not in cluster.machines


def test_snapshot_fork_and_branch_lineage(cluster, engine):
    box = engine.create_box(name="alpha")
    snap = engine.snapshot(box["id"], label="v1")
    assert snap["point"]["kind"] == "snapshot"
    child = engine.fork_box(box["id"], name="beta")
    assert child["parent"] == box["id"]
    assert child["id"] != box["id"]
    assert cluster.machines[child["machine"]]["from"] == child["points"][0]["id"]
    # the branch point was captured on the parent and recorded there too
    parent = engine.get_box(box["id"])
    kinds = [p["kind"] for p in parent["points"]]
    assert "snapshot" in kinds and "branch" in kinds
    # forking from an explicit old point works too
    child2 = engine.fork_box(box["id"], name="gamma", from_point=snap["point"]["id"])
    assert child2["points"][0]["id"] == snap["point"]["id"]


def test_sleep_and_wake(cluster, engine):
    box = engine.create_box(name="alpha")
    res = engine.sleep(box["id"])
    assert res["state"] == "asleep"
    assert cluster.machines[box["machine"]]["phase"] == "hibernated"
    assert engine.get_box(box["id"])["state"] == "asleep"
    res = engine.wake(box["id"])
    assert res["state"] == "running"
    assert cluster.machines[box["machine"]]["phase"] == "running"


def test_run_auto_wakes_an_asleep_box(cluster, engine):
    box = engine.create_box(name="alpha")
    engine.sleep(box["id"])
    res = engine.run(box["id"], ["true"])
    assert res["exit_code"] == 0
    assert cluster.machines[box["machine"]]["phase"] == "running"


def test_destroy_removes_machine_and_owned_points_but_not_the_template(cluster, engine):
    tpl = engine.ensure_template()
    box = engine.create_box(name="alpha")
    engine.run(box["id"], ["true"])
    snap = engine.snapshot(box["id"], label="s")
    machine = box["machine"]
    owned = [p["id"] for p in engine.get_box(box["id"])["points"] if p["owned"]]
    assert snap["point"]["id"] in owned and len(owned) == 2

    res = engine.destroy(box["id"])
    assert machine not in cluster.machines
    for pid in owned:
        assert pid not in cluster.points
    assert tpl["point"] in cluster.points  # shared template point stays
    assert set(res["removed_points"]) == set(owned)
    with pytest.raises(BoxNotFound):
        engine.get_box(box["id"])


def test_capture_conflict_is_retried(cluster, engine, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    cluster.fail_capture_conflicts = 2
    tpl = engine.ensure_template()
    assert tpl["point"] in cluster.points


def test_state_survives_a_restart(cluster, tmp_path):
    store = Store(tmp_path / "state.json")
    engine = Engine(cluster, store)
    box = engine.create_box(name="alpha")
    again = Engine(cluster, Store(tmp_path / "state.json"))
    assert again.get_box(box["id"])["name"] == "alpha"
    assert again.store.get_template()["point"] == engine.store.get_template()["point"]


def test_destroy_keeps_points_another_box_still_uses(cluster, engine):
    parent = engine.create_box(name="alpha")
    child = engine.fork_box(parent["id"], name="beta")
    branch_point = child["points"][0]["id"]
    engine.destroy(parent["id"])
    assert branch_point in cluster.points  # the child still forks from it
    engine.destroy(child["id"])
    assert branch_point not in cluster.points  # last reference gone: removed with the child


def test_orphans_lists_machines_labelled_for_forgotten_boxes(cluster, engine):
    box = engine.create_box(name="alpha")
    # simulate a crash after the machine was made and before the store knew it
    engine.store.drop_box(box["id"])
    orphans = engine.orphans()
    assert [o["machine"] for o in orphans] == [box["machine"]]
    removed = engine.prune_orphans()
    assert removed == [box["machine"]]
    assert box["machine"] not in cluster.machines


def test_store_sees_changes_written_by_another_process(cluster, tmp_path):
    path = tmp_path / "state.json"
    a = Engine(cluster, Store(path))
    b = Engine(cluster, Store(path))
    box = a.create_box(name="alpha")
    # b was loaded before the box existed; a refresh picks it up
    assert b.get_box(box["id"])["name"] == "alpha"
    assert [x["id"] for x in b.list_boxes()] == [box["id"]]


def test_rewind_rejects_a_point_that_is_not_on_the_timeline(cluster, engine):
    box = engine.create_box(name="alpha")
    other = engine.create_box(name="beta")
    snap = engine.snapshot(other["id"], label="other")
    with pytest.raises(BranchboxError, match="timeline"):
        engine.rewind(box["id"], point_id=snap["point"]["id"])
    # nothing was touched
    assert engine.get_box(box["id"])["machine"] == box["machine"]


def test_timeout_is_a_failure_and_rolls_back(cluster, engine):
    box = engine.create_box(name="alpha")
    old_machine = box["machine"]
    cluster.exec_results["sleep 30"] = (None, "partial output")
    res = engine.run(box["id"], ["sleep", "30"], timeout=0.5)
    assert res["exit_code"] == 124
    assert res["timed_out"] is True
    assert res["rolled_back"] is True
    rec = engine.get_box(box["id"])
    assert rec["machine"] != old_machine
    event = [e for e in rec["events"] if e["op"] == "run"][-1]
    assert event["timed_out"] is True
    assert "total_ms" in event["timings"]


def test_signal_is_a_failure_and_rolls_back(cluster, engine):
    box = engine.create_box(name="alpha")
    cluster.exec_signals["kill me"] = "SIGKILL"
    res = engine.run(box["id"], ["kill", "me"])
    assert res["signal"] == "SIGKILL"
    assert res["exit_code"] == 128
    assert res["rolled_back"] is True


def test_many_threads_asking_for_the_template_build_it_once(cluster, engine):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        points = list(pool.map(lambda _: engine.ensure_template()["point"], range(4)))
    assert len(set(points)) == 1
    assert sum(1 for call in cluster.calls if call[0] == "image.oci") == 1


def test_operations_on_different_boxes_run_at_the_same_time(cluster, engine):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    a = engine.create_box(name="a")
    b = engine.create_box(name="b")
    barrier = threading.Barrier(2, timeout=5)
    cluster.exec_hooks["echo both"] = lambda machine, command: barrier.wait()
    with ThreadPoolExecutor(max_workers=2) as pool:
        ra = pool.submit(engine.run, a["id"], ["echo", "both"])
        rb = pool.submit(engine.run, b["id"], ["echo", "both"])
        assert ra.result(timeout=10)["exit_code"] == 0
        assert rb.result(timeout=10)["exit_code"] == 0


def test_operations_on_one_box_are_serialised(cluster, engine):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    box = engine.create_box(name="alpha")
    state = {"active": 0, "max": 0}
    guard = threading.Lock()

    def hook(machine, command):
        with guard:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.05)
        with guard:
            state["active"] -= 1

    cluster.exec_hooks["echo same"] = hook
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(engine.run, box["id"], ["echo", "same"]) for _ in range(2)]
        for future in futures:
            assert future.result(timeout=10)["exit_code"] == 0
    assert state["max"] == 1


def test_parallel_benchmark_measures_wall_time_and_cleans_up(cluster, engine):
    res = engine.benchmark_parallel(boxes=3, rounds=2)
    assert res["boxes"] == 3
    assert res["operations"] == 9
    assert len(res["create_ms"]) == 3
    assert len(res["txn_ok_ms"]) == 6
    assert len(res["rollback_ms"]) == 3
    assert res["run_wall_ms"] > 0 and res["ops_per_second"] > 0
    assert engine.list_boxes() == []
    assert cluster.machines == {}
    assert len(cluster.points) == 1  # only the template point is left
