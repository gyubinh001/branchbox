"""The Branchbox engine: branchable, transactional sandboxes on Virtax.

A *box* is one Virtax machine plus the timeline of *points* (snapshots with
memory) it was in along the way. Every state-changing operation is built from
four Virtax primitives:

* ``machine.capture``  — a point of the running machine (copy-on-write, fast)
* ``disk.copy``        — a copy-on-write boot disk of the point
* ``machine.create``   — a machine started from a point (a fork) in ~0.1–0.3 s
* ``machine.hibernate`` / ``wake`` — put an idle box to sleep, bring it back

``run`` is *transactional*: it captures a point first, runs the command, and
when the command fails (non-zero exit, signal, or timeout) it starts a fresh
machine from that point and throws the damaged one away, so a failed step can
never leave a sandbox half-broken.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Iterable, Sequence

import virtax

from .metrics import Metrics
from .store import Store

KEEPALIVE = ["sh", "-c", "while :; do sleep 3600; done"]
MAX_OUTPUT = 256 * 1024


class BranchboxError(Exception):
    """Base class for errors Branchbox reports to its callers."""


class BoxNotFound(BranchboxError):
    pass


class TemplateMissing(BranchboxError):
    pass


class NotReady(BranchboxError):
    pass


class ClusterError(BranchboxError):
    pass


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 1)


def _name_of(device: Any) -> str:
    return getattr(device, "name", None) or ""


def _is_net(device: Any) -> bool:
    return hasattr(device, "network")


class Engine:
    """Branchbox's orchestration over a Virtax control plane.

    ``client`` is a ``virtax.Client`` (or, in tests, a stand-in with the same
    surface for the few calls used here). ``store`` persists boxes and points.
    """

    def __init__(
        self,
        client: Any,
        store: Store,
        *,
        template_image: str = "docker.io/library/alpine:3.20",
        network_name: str = "branchbox",
        egress: bool = False,
        template_cpus: int = 1,
        template_memory: int = 1 * virtax.GiB,
        template_keepalive: Sequence[str] = KEEPALIVE,
        capture_retries: int = 6,
    ) -> None:
        self.client = client
        self.store = store
        self.template_image = template_image
        self.network_name = network_name
        self.egress = egress
        self.template_cpus = template_cpus
        self.template_memory = template_memory
        self.template_keepalive = list(template_keepalive)
        self.capture_retries = capture_retries
        self.metrics = Metrics()
        self._network_id: str | None = store.get_network()
        # One lock per box: operations on the same box are serialised, boxes
        # are independent of each other and run concurrently. The setup lock
        # guards the once-only steps (network, template).
        self._locks_guard = threading.Lock()
        self._box_locks: dict[str, threading.RLock] = {}
        self._setup_lock = threading.RLock()

    def _box_guard(self, box_id: str) -> threading.RLock:
        """The re-entrant lock for one box (created on first use)."""
        with self._locks_guard:
            lock = self._box_locks.get(box_id)
            if lock is None:
                lock = threading.RLock()
                self._box_locks[box_id] = lock
            return lock

    # ------------------------------------------------------------------ helpers
    def _now(self) -> float:
        return time.time()

    @property
    def network_id(self) -> str:
        if self._network_id:
            return self._network_id
        net = self._ensure_network()
        return net

    def _ensure_network(self) -> str:
        with self._setup_lock:
            return self._ensure_network_locked()

    def _ensure_network_locked(self) -> str:
        existing = self.client.network.list(name=self.network_name)
        if existing:
            net_id = str(existing[0].id)
        else:
            net = self.client.network.create(name=self.network_name)
            net_id = str(net.id)
        self._network_id = net_id
        self.store.set_network(net_id)
        return net_id

    def _box(self, box_id: str) -> dict[str, Any]:
        self.store.refresh()
        box = self.store.box(box_id)
        if box is None:
            # allow a unique prefix
            matches = [b for bid, b in self.store.boxes().items() if bid.startswith(box_id)]
            if len(matches) == 1:
                return matches[0]
            raise BoxNotFound(f"no box {box_id!r}")
        return box

    def _ready_point(self, point_id: str) -> Any:
        point = self.client.point.get(point_id)
        if not point.ready:
            point = self.client.point.ready(point_id)
        return point

    def _capture(self, machine_id: str, *, box_id: str | None = None, kind: str = "point",
                 label: str = "") -> Any:
        """Capture a point and wait until it is ready.

        A capture can be refused for a moment while the machine is moving or a
        disk is still being let go (``virtax.Conflict``); those are retried.
        """
        labels = {"branchbox.kind": kind}
        if box_id:
            labels["branchbox.box"] = box_id
        t0 = time.perf_counter()
        last_error: Exception | None = None
        for attempt in range(self.capture_retries):
            try:
                point = self.client.machine.capture(
                    machine_id, name=label or None, labels=labels, wait=True
                )
                self.metrics.observe("branchbox_capture_seconds", time.perf_counter() - t0)
                return point
            except virtax.Conflict as error:  # "ask again a moment later"
                last_error = error
                time.sleep(0.25 * (attempt + 1))
        raise ClusterError(f"capture of {machine_id} kept being refused: {last_error}")

    def _arrived(self, arrival: Any) -> Any:
        """Unwrap an ``Arrival`` from a ``wait=True`` call into a machine."""
        if isinstance(arrival, virtax.Arrived):
            return arrival.machine
        if isinstance(arrival, virtax.CalledOff):
            raise ClusterError(f"machine was called off: {arrival.why}")
        if isinstance(arrival, virtax.Overtaken):
            machine = arrival.machine
            return self.client.machine.until(machine.id, "running")
        if hasattr(arrival, "id"):  # an unwaited Placed
            return self.client.machine.until(arrival.id, "running")
        raise ClusterError(f"unexpected arrival from Virtax: {arrival!r}")

    def _fork_machine(self, point_id: str, *, box_id: str, name: str) -> tuple[str, dict[str, float]]:
        """Start a new machine from a point: copy its disks, create, wait."""
        timings: dict[str, float] = {}
        t0 = time.perf_counter()
        point = self._ready_point(point_id)
        timings["point_ready_ms"] = _ms(t0)

        t0 = time.perf_counter()
        point_disks = {d.name: str(d.disk) for d in point.disks}
        boot_src = point_disks.get("boot")
        if boot_src is None and point.disks:
            boot_src = str(point.disks[0].disk)
        if boot_src is None:
            raise ClusterError(f"point {point_id} has no disks")
        boot = self.client.disk.copy(
            boot_src, name=f"{box_id}-boot", labels={"branchbox.box": box_id}, wait=True
        )
        devices: list[Any] = []
        for device in point.shape.devices:
            if _is_net(device):
                egress = self.egress
                devices.append(
                    virtax.NetDevice(name=_name_of(device), network=self.network_id, egress=egress)
                )
            elif _name_of(device) == "boot":
                continue  # the boot disk is the copy given to image.point()
            elif _name_of(device) and _name_of(device) in point_disks:
                copy = self.client.disk.copy(
                    point_disks[_name_of(device)],
                    name=f"{box_id}-{_name_of(device)}",
                    labels={"branchbox.box": box_id},
                    wait=True,
                )
                devices.append(
                    virtax.BlockDevice(
                        name=_name_of(device),
                        disk=str(copy.id),
                        mount_at=getattr(device, "mount_at", None),
                    )
                )
        timings["disk_copy_ms"] = _ms(t0)

        t0 = time.perf_counter()
        start = self.client.image.point(point, disk=str(boot.id))
        arrival = self.client.machine.create(
            start,
            name=name,
            devices=devices,
            labels={"branchbox.box": box_id},
            wait=True,
        )
        machine = self._arrived(arrival)
        timings["start_ms"] = _ms(t0)
        timings["total_ms"] = round(
            timings["point_ready_ms"] + timings["disk_copy_ms"] + timings["start_ms"], 1
        )
        self.metrics.observe("branchbox_fork_seconds", timings["total_ms"] / 1000.0)
        self.metrics.inc("branchbox_forks_total")
        return str(machine.id), timings

    def _phase(self, machine_id: str) -> str:
        try:
            return str(self.client.machine.get(machine_id).phase)
        except virtax.Missing:
            return "gone"

    def _stop_and_remove(self, machine_id: str, *, disks: str | None = "all") -> None:
        try:
            phase = self._phase(machine_id)
            if phase not in ("stopped", "gone"):
                try:
                    self.client.machine.stop(machine_id, force=True, wait=True)
                except virtax.VirtaxError:
                    pass
            if phase != "gone":
                self.client.machine.remove(machine_id, disks=disks)
        except virtax.Missing:
            pass

    # ----------------------------------------------------------------- template
    def ensure_template(self, *, rebuild: bool = False) -> dict[str, Any]:
        """Make sure the base point every box starts from exists."""
        with self._setup_lock:
            return self._ensure_template_locked(rebuild=rebuild)

    def _ensure_template_locked(self, *, rebuild: bool = False) -> dict[str, Any]:
        self.store.refresh()
        tpl = self.store.get_template()
        if tpl and not rebuild:
            return tpl
        if tpl and rebuild:
            self._drop_template_points(tpl)

        t0 = time.perf_counter()
        image = self.client.image.oci(self.template_image)
        disk_id = str(image.disk)
        network = self.network_id
        arrival = self.client.machine.create(
            image,
            name="branchbox-template",
            command=self.template_keepalive[:1],
            args=self.template_keepalive[1:],
            cpus=self.template_cpus,
            memory=self.template_memory,
            devices=[virtax.NetDevice(name="eth0", network=network, egress=True)],
            labels={"branchbox.role": "template"},
            wait=True,
        )
        machine = self._arrived(arrival)
        try:
            point = self._capture(str(machine.id), kind="base", label="branchbox-template-base")
            tpl = {
                "image": self.template_image,
                "point": str(point.id),
                "boot_disk": disk_id,
                "cpus": int(machine.shape.cpus),
                "memory": int(machine.shape.memory),
                "created_at": self._now(),
                "prepare_ms": _ms(t0),
            }
        finally:
            # The point keeps what it needs; the template machine itself is not
            # used again. Its disk stays because the point's disk is that disk.
            self._stop_and_remove(str(machine.id), disks=None)
        self.store.set_template(tpl)
        self.metrics.inc("branchbox_template_built_total")
        return tpl

    def _drop_template_points(self, tpl: dict[str, Any]) -> None:
        try:
            self.client.point.remove(tpl["point"])
        except virtax.Missing:
            pass

    # -------------------------------------------------------------------- boxes
    def _new_box_id(self) -> str:
        self.store.refresh()
        while True:
            box_id = "bx_" + secrets.token_hex(4)
            if self.store.box(box_id) is None:
                return box_id

    def create_box(
        self,
        *,
        name: str | None = None,
        from_point: str | None = None,
        base_point: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Start a new box from the template point (or another point)."""
        if from_point is None:
            tpl = self.ensure_template()
            from_point = tpl["point"]
            base_point = base_point or from_point
        box_id = self._new_box_id()
        box_name = name or box_id
        machine_id, timings = self._fork_machine(from_point, box_id=box_id, name=box_name)
        now = self._now()
        box = {
            "id": box_id,
            "name": box_name,
            "machine": machine_id,
            "state": "running",
            "base_point": base_point,
            "created_at": now,
            "updated_at": now,
            "points": [
                {
                    "id": from_point,
                    "kind": "base",
                    "label": "base",
                    "created_at": now,
                    "owned": False,  # the template point (or a parent box's point) is shared
                }
            ],
            "events": [
                {"op": "create", "at": now, "from_point": from_point, "timings": timings, "note": note}
            ],
        }
        self.store.put_box(box)
        self.metrics.inc("branchbox_boxes_created_total")
        self.metrics.gauge("branchbox_boxes", len(self.store.boxes()))
        return box

    def get_box(self, box_id: str, *, refresh: bool = True) -> dict[str, Any]:
        box = self._box(box_id)
        if refresh and box.get("machine"):
            phase = self._phase(box["machine"])
            if phase == "hibernated":
                box["state"] = "asleep"
            elif phase == "running":
                box["state"] = "running"
            elif phase == "gone":
                box["state"] = "gone"
            box["phase"] = phase
        return box

    def list_boxes(self) -> list[dict[str, Any]]:
        self.store.refresh()
        return sorted(self.store.boxes().values(), key=lambda b: b["created_at"])

    def _record_point(self, box: dict[str, Any], point_id: str, *, kind: str, label: str = "") -> dict[str, Any]:
        rec = {"id": point_id, "kind": kind, "label": label, "created_at": self._now(), "owned": True}
        box["points"].append(rec)
        box["updated_at"] = self._now()
        return rec

    # ------------------------------------------------------------- exec / run
    def _exec(
        self,
        machine_id: str,
        cmd: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        user: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        chunks: list[bytes] = []
        code: int | None = None
        signal: str | None = None
        timed_out = False
        try:
            kwargs: dict[str, Any] = {}
            if cwd:
                kwargs["cwd"] = cwd
            if env:
                kwargs["env"] = env
            if user:
                kwargs["user"] = user
            if timeout:
                kwargs["timeout"] = timedelta(seconds=timeout)
            with self.client.inside.exec(machine_id, list(cmd), **kwargs) as command:
                command.end()
                for written in command:
                    if isinstance(written, virtax.Output):
                        chunks.append(bytes(written.bytes))
                    elif isinstance(written, virtax.Exited):
                        code = int(written.code)
                    elif isinstance(written, virtax.Signalled):
                        signal = str(written.signal)
                        code = 128 if code is None else code
                    elif isinstance(written, virtax.Taken):
                        pass
        except virtax.VirtaxError as error:
            return {
                "exit_code": 125,
                "signal": None,
                "timed_out": False,
                "output": f"virtax error: {error}",
                "exec_ms": _ms(t0),
            }
        output = b"".join(chunks).decode("utf-8", "replace")
        if len(output) > MAX_OUTPUT:
            output = output[:MAX_OUTPUT] + "\n…[output truncated]"
        elapsed = _ms(t0)
        if code is None:
            code = 124 if timeout else 1
            if timeout:
                timed_out = True
        return {
            "exit_code": code,
            "signal": signal,
            "timed_out": timed_out,
            "output": output,
            "exec_ms": elapsed,
        }

    def run(
        self,
        box_id: str,
        cmd: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        txn: bool = True,
        label: str = "",
    ) -> dict[str, Any]:
        """Run a command in a box, transactionally by default.

        With ``txn=True`` a point is captured before the command. If the command
        succeeds the point stays on the box's timeline as a place to rewind to.
        If it fails (non-zero exit, signal, timeout) the box is rewound to that
        point: a machine is started from it, the damaged machine is removed, and
        the caller learns ``rolled_back: true``.

        Operations on one box are serialised (a per-box lock); different boxes
        run concurrently.
        """
        box = self._box(box_id)
        with self._box_guard(box["id"]):
            return self._run(box["id"], cmd, cwd=cwd, env=env, timeout=timeout, txn=txn, label=label)

    def _run(
        self,
        box_id: str,
        cmd: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        txn: bool = True,
        label: str = "",
    ) -> dict[str, Any]:
        box = self._box(box_id)
        if box.get("state") == "asleep":
            self.wake(box["id"])
            box = self._box(box["id"])
        t_all = time.perf_counter()
        machine_id = box["machine"]
        timings: dict[str, float] = {}

        pre_point_id: str | None = None
        if txn:
            t0 = time.perf_counter()
            pre = self._capture(machine_id, box_id=box["id"], kind="pre-run", label=f"{box['id']}-pre")
            pre_point_id = str(pre.id)
            timings["capture_ms"] = _ms(t0)

        result = self._exec(machine_id, cmd, cwd=cwd, env=env, timeout=timeout)
        timings["exec_ms"] = result["exec_ms"]

        ok = result["exit_code"] == 0
        rolled_back = False
        if txn and not ok:
            t0 = time.perf_counter()
            new_machine, fork_timings = self._fork_machine(
                pre_point_id, box_id=box["id"], name=box["name"]
            )
            self._stop_and_remove(machine_id, disks="all")
            box["machine"] = new_machine
            box["state"] = "running"
            rolled_back = True
            timings["rollback_ms"] = _ms(t0)
            timings["rollback_fork"] = fork_timings
            self.metrics.inc("branchbox_rollbacks_total")

        timings["total_ms"] = _ms(t_all)
        if txn:
            self._record_point(box, pre_point_id, kind="checkpoint", label=label)
        box["events"].append(
            {
                "op": "run",
                "at": self._now(),
                "cmd": list(cmd),
                "exit_code": result["exit_code"],
                "signal": result["signal"],
                "timed_out": result["timed_out"],
                "rolled_back": rolled_back,
                "txn": txn,
                "timings": timings,
            }
        )
        box["updated_at"] = self._now()
        self.store.put_box(box)
        self.metrics.inc("branchbox_runs_total", result="rolled_back" if rolled_back else ("ok" if ok else "failed"))
        self.metrics.observe("branchbox_run_seconds", timings["total_ms"] / 1000.0)

        return {
            "box": box["id"],
            "machine": box["machine"],
            "exit_code": result["exit_code"],
            "signal": result["signal"],
            "timed_out": result["timed_out"],
            "output": result["output"],
            "rolled_back": rolled_back,
            "txn": txn,
            "checkpoint": pre_point_id,
            "timings": timings,
        }

    # ------------------------------------------------------------- snapshots
    def snapshot(self, box_id: str, *, label: str = "") -> dict[str, Any]:
        box = self._box(box_id)
        with self._box_guard(box["id"]):
            return self._snapshot(box["id"], label=label)

    def _snapshot(self, box_id: str, *, label: str = "") -> dict[str, Any]:
        box = self._box(box_id)
        if box.get("state") == "asleep":
            self.wake(box["id"])
            box = self._box(box["id"])
        t0 = time.perf_counter()
        point = self._capture(box["machine"], box_id=box["id"], kind="snapshot", label=label or f"{box['id']}-snap")
        rec = self._record_point(box, str(point.id), kind="snapshot", label=label)
        rec["ms"] = _ms(t0)
        box["events"].append({"op": "snapshot", "at": self._now(), "point": str(point.id), "label": label})
        self.store.put_box(box)
        self.metrics.inc("branchbox_snapshots_total")
        return {"box": box["id"], "point": rec}

    def fork_box(
        self,
        box_id: str,
        *,
        name: str | None = None,
        from_point: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Branch a box: a new box starting from this box's current state
        (captured as a point now) or from a point already on its timeline."""
        box = self._box(box_id)
        with self._box_guard(box["id"]):
            return self._fork_box(box["id"], name=name, from_point=from_point, note=note)

    def _fork_box(
        self,
        box_id: str,
        *,
        name: str | None = None,
        from_point: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        box = self._box(box_id)
        if from_point is None:
            if box.get("state") == "asleep":
                self.wake(box["id"])
                box = self._box(box["id"])
            point = self._capture(box["machine"], box_id=box["id"], kind="branch", label=f"{box['id']}-branch")
            from_point = str(point.id)
            self._record_point(box, from_point, kind="branch", label=name or "branch")
            box["events"].append({"op": "fork", "at": self._now(), "point": from_point, "name": name})
            self.store.put_box(box)
        child = self.create_box(name=name, from_point=from_point, base_point=box.get("base_point"), note=note)
        child["parent"] = box["id"]
        child["events"].append({"op": "forked-from", "at": self._now(), "box": box["id"], "point": from_point})
        self.store.put_box(child)
        self.metrics.inc("branchbox_branches_total")
        return child

    def rewind(self, box_id: str, *, point_id: str | None = None) -> dict[str, Any]:
        """Put a box back to a point on its timeline (default: the latest one)."""
        box = self._box(box_id)
        with self._box_guard(box["id"]):
            return self._rewind(box["id"], point_id=point_id)

    def _rewind(self, box_id: str, *, point_id: str | None = None) -> dict[str, Any]:
        box = self._box(box_id)
        if point_id is None:
            if not box["points"]:
                raise BranchboxError("box has no point to rewind to")
            point_id = box["points"][-1]["id"]
        elif point_id not in {rec["id"] for rec in box.get("points", [])}:
            raise BranchboxError(f"point {point_id!r} is not on box {box['id']}'s timeline")
        t0 = time.perf_counter()
        old_machine = box["machine"]
        new_machine, timings = self._fork_machine(point_id, box_id=box["id"], name=box["name"])
        self._stop_and_remove(old_machine, disks="all")
        box["machine"] = new_machine
        box["state"] = "running"
        box["events"].append(
            {"op": "rewind", "at": self._now(), "point": point_id, "timings": timings,
             "ms": _ms(t0), "from_machine": old_machine}
        )
        box["updated_at"] = self._now()
        # a rewind is not itself a new snapshot; keep the timeline as it was
        self.store.put_box(box)
        self.metrics.inc("branchbox_rewinds_total")
        return box

    # ---------------------------------------------------------- sleep / wake
    def sleep(self, box_id: str) -> dict[str, Any]:
        box = self._box(box_id)
        with self._box_guard(box["id"]):
            return self._sleep(box["id"])

    def _sleep(self, box_id: str) -> dict[str, Any]:
        box = self._box(box_id)
        t0 = time.perf_counter()
        arrival = self.client.machine.hibernate(box["machine"], wait=True)
        self._arrived(arrival)
        box["state"] = "asleep"
        box["events"].append({"op": "sleep", "at": self._now(), "ms": _ms(t0)})
        box["updated_at"] = self._now()
        self.store.put_box(box)
        self.metrics.inc("branchbox_sleeps_total")
        self.metrics.observe("branchbox_sleep_seconds", (time.perf_counter() - t0))
        return {"box": box["id"], "state": "asleep", "ms": _ms(t0)}

    def wake(self, box_id: str) -> dict[str, Any]:
        box = self._box(box_id)
        with self._box_guard(box["id"]):
            return self._wake(box["id"])

    def _wake(self, box_id: str) -> dict[str, Any]:
        box = self._box(box_id)
        t0 = time.perf_counter()
        arrival = self.client.machine.wake(box["machine"], wait=True)
        self._arrived(arrival)
        box["state"] = "running"
        box["events"].append({"op": "wake", "at": self._now(), "ms": _ms(t0)})
        box["updated_at"] = self._now()
        self.store.put_box(box)
        self.metrics.inc("branchbox_wakes_total")
        self.metrics.observe("branchbox_wake_seconds", (time.perf_counter() - t0))
        return {"box": box["id"], "state": "running", "ms": _ms(t0)}

    # --------------------------------------------------------------- destroy
    def destroy(self, box_id: str, *, purge_points: bool = True) -> dict[str, Any]:
        box = self._box(box_id)
        with self._box_guard(box["id"]):
            return self._destroy(box["id"], purge_points=purge_points)

    def _destroy(self, box_id: str, *, purge_points: bool = True) -> dict[str, Any]:
        box = self._box(box_id)
        removed_points: list[str] = []
        self._stop_and_remove(box["machine"], disks="all")
        candidates = list(dict.fromkeys(rec["id"] for rec in box.get("points", [])))
        self.store.drop_box(box["id"])
        if purge_points:
            # A point is kept if the template or another box's timeline still
            # points at it (a fork's base is the parent's branch point).
            template_point = (self.store.get_template() or {}).get("point")
            still_used: set[str] = set()
            for other in self.store.boxes().values():
                for rec in other.get("points", []):
                    still_used.add(rec["id"])
            for pid in candidates:
                if pid == template_point or pid in still_used:
                    continue
                try:
                    self.client.point.remove(pid)
                    removed_points.append(pid)
                except virtax.Missing:
                    pass
        self.metrics.inc("branchbox_destroyed_total")
        self.metrics.gauge("branchbox_boxes", len(self.store.boxes()))
        return {"box": box["id"], "removed_points": removed_points, "machine": box["machine"]}

    # ------------------------------------------------------------- reconcile
    def orphans(self) -> list[dict[str, str]]:
        """Machines in the cluster labelled for a box that the store no longer has."""
        self.store.refresh()
        known = {b["machine"] for b in self.store.boxes().values()}
        out: list[dict[str, str]] = []
        try:
            machines = self.client.machine.list()
        except virtax.VirtaxError:
            return out
        for machine in machines:
            labels = getattr(machine, "labels", {}) or {}
            box_id = labels.get("branchbox.box")
            if box_id and str(machine.id) not in known:
                out.append({"machine": str(machine.id), "box": box_id, "name": getattr(machine, "name", "") or ""})
        return out

    def prune_orphans(self) -> list[str]:
        removed: list[str] = []
        for orphan in self.orphans():
            self._stop_and_remove(orphan["machine"], disks="all")
            removed.append(orphan["machine"])
        return removed

    # ------------------------------------------------------------- benchmark
    def benchmark(self, rounds: int = 3) -> dict[str, Any]:
        """Measure the primitives Branchbox leans on, on this cluster."""
        tpl = self.ensure_template()
        box = self.create_box(name="bb-bench", note="benchmark")
        results: dict[str, Any] = {"create_fork_ms": [], "snapshot_ms": [], "txn_exec_ms": [],
                                    "rollback_ms": [], "sleep_ms": [], "wake_ms": [], "rewind_ms": []}
        try:
            for ev in box["events"]:
                if ev["op"] == "create":
                    results["create_fork_ms"].append(ev["timings"]["total_ms"])
            for _ in range(rounds):
                snap = self.snapshot(box["id"], label="bench")
                results["snapshot_ms"].append(snap["point"].get("ms", 0.0))
                ok = self.run(box["id"], ["true"], label="bench-ok")
                results["txn_exec_ms"].append(ok["timings"]["total_ms"])
                bad = self.run(box["id"], ["sh", "-c", "echo boom > /tmp/boom; exit 3"], label="bench-bad")
                results["rollback_ms"].append(bad["timings"].get("rollback_ms", 0.0))
            # sleep / wake
            s = self.sleep(box["id"]); results["sleep_ms"].append(s["ms"])
            w = self.wake(box["id"]); results["wake_ms"].append(w["ms"])
            # rewind to a snapshot
            snap = self.snapshot(box["id"], label="bench-rewind")
            t0 = time.perf_counter()
            self.rewind(box["id"], point_id=snap["point"]["id"])
            results["rewind_ms"].append(_ms(t0))
        finally:
            self.destroy(box["id"])
        return results

    def benchmark_parallel(self, boxes: int = 4, rounds: int = 1) -> dict[str, Any]:
        """Run several boxes at the same time and measure wall-clock time.

        Creates ``boxes`` boxes concurrently, then on every box runs ``rounds``
        successful transactional commands and one failing command (rolled back),
        all boxes in parallel. The result reports the wall time of each phase
        next to the per-operation time each box saw.
        """
        if boxes < 2:
            raise BranchboxError("a parallel benchmark needs at least 2 boxes")
        self.ensure_template()
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=boxes) as pool:
            created = list(pool.map(
                lambda i: self.create_box(name=f"bb-par-{i}", note="benchmark-parallel"),
                range(boxes),
            ))
        create_wall = _ms(t0)
        ids = [b["id"] for b in created]
        create_ms = [ev["timings"]["total_ms"] for b in created
                     for ev in b["events"] if ev["op"] == "create"]
        ok_ms: list[float] = []
        rollback_ms: list[float] = []
        run_wall = 0.0
        destroy_wall = 0.0

        def work(i: int) -> tuple[list[float], list[float]]:
            ok: list[float] = []
            for _ in range(rounds):
                res = self.run(ids[i], ["true"], label="bench-par-ok")
                ok.append(res["timings"]["total_ms"])
            bad = self.run(ids[i], ["sh", "-c", "echo boom > /tmp/boom; exit 3"], label="bench-par-bad")
            return ok, [bad["timings"].get("rollback_ms", 0.0)]

        try:
            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=boxes) as pool:
                out = list(pool.map(work, range(boxes)))
            run_wall = _ms(t0)
            for ok, rb in out:
                ok_ms.extend(ok)
                rollback_ms.extend(rb)
        finally:
            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=boxes) as pool:
                list(pool.map(self.destroy, ids))
            destroy_wall = _ms(t0)
        operations = boxes * (rounds + 1)
        return {
            "boxes": boxes,
            "rounds": rounds,
            "create_wall_ms": create_wall,
            "create_ms": create_ms,
            "run_wall_ms": run_wall,
            "txn_ok_ms": ok_ms,
            "rollback_ms": rollback_ms,
            "destroy_wall_ms": destroy_wall,
            "operations": operations,
            "ops_per_second": round(operations / (run_wall / 1000.0), 2) if run_wall > 0 else 0.0,
        }
