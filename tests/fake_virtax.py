"""An in-memory stand-in for ``virtax.Client`` used by the unit tests.

It models just the calls Branchbox makes: OCI images and disks, machines,
points (capture/ready/remove), disks copies, networks and ``inside.exec``.
Every created machine/point/disk is kept in dicts the tests can inspect.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import Any

import virtax


class FakeCommand:
    def __init__(self, code: int | None, output: str, signal: str | None = None):
        self._items: list[Any] = []
        if output:
            self._items.append(virtax.Output(bytes=output.encode()))
        if signal is not None:
            self._items.append(virtax.Signalled(signal=signal))
        elif code is not None:
            self._items.append(virtax.Exited(code=code))

    def __enter__(self) -> "FakeCommand":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def end(self) -> None:
        return None

    def close(self) -> None:
        return None

    def __iter__(self) -> "FakeCommand":
        return self

    def __next__(self) -> Any:
        if not self._items:
            raise StopIteration
        return self._items.pop(0)


class _Image:
    def __init__(self, c: "FakeCluster"):
        self.c = c

    def oci(self, image: str, **_: Any):
        self.c.calls.append(("image.oci", image))
        disk_id = self.c.new_id("dsk")
        self.c.disks[disk_id] = {"id": disk_id, "ready": True, "size": 100, "name": f"{image}-boot"}
        return SimpleNamespace(disk=disk_id, image=image)

    def point(self, point: Any, *, disk: Any = None, **_: Any):
        pid = point if isinstance(point, str) else getattr(point, "id", None)
        if pid not in self.c.points:
            raise virtax.Missing(virtax.NoSuchPoint(point=str(pid)), "no such point")
        return SimpleNamespace(point=pid, disk=str(disk))


class _Disk:
    def __init__(self, c: "FakeCluster"):
        self.c = c

    def copy(self, disk: str, *, name: str | None = None, labels: dict | None = None, wait: bool = False):
        self.c.calls.append(("disk.copy", disk, name))
        if disk not in self.c.disks:
            raise virtax.Missing(virtax.NoSuchDisk(disk=disk), "no such disk")
        new = self.c.new_id("dsk")
        self.c.disks[new] = {"id": new, "ready": True, "size": self.c.disks[disk]["size"], "name": name,
                             "labels": dict(labels or {}), "copy_of": disk}
        return SimpleNamespace(id=new, name=name, ready=True, size=self.c.disks[new]["size"])

    def get(self, disk: str):
        if disk not in self.c.disks:
            raise virtax.Missing(virtax.NoSuchDisk(disk=disk), "no such disk")
        d = self.c.disks[disk]
        return SimpleNamespace(id=disk, ready=d["ready"], size=d["size"], name=d.get("name"))

    def remove(self, disk: str) -> str:
        self.c.calls.append(("disk.remove", disk))
        if disk in self.c.disks:
            del self.c.disks[disk]
        return disk


class _Point:
    def __init__(self, c: "FakeCluster"):
        self.c = c

    def get(self, point: str):
        self.c.calls.append(("point.get", point))
        if point not in self.c.points:
            raise virtax.Missing(virtax.NoSuchPoint(point=point), "no such point")
        return self.c.point_view(point)

    def ready(self, point: str):
        return self.get(point)

    def remove(self, point: str) -> str:
        self.c.calls.append(("point.remove", point))
        if point not in self.c.points:
            raise virtax.Missing(virtax.NoSuchPoint(point=point), "no such point")
        del self.c.points[point]
        return point

    def list(self, **_: Any):
        return [self.c.point_view(pid) for pid in self.c.points]


class _Network:
    def __init__(self, c: "FakeCluster"):
        self.c = c

    def list(self, *, name: str | None = None, **_: Any):
        return [SimpleNamespace(id=nid, name=n["name"])
                for nid, n in self.c.networks.items() if name is None or n["name"] == name]

    def create(self, *, name: str | None = None, **_: Any):
        nid = self.c.new_id("net")
        self.c.networks[nid] = {"id": nid, "name": name}
        return SimpleNamespace(id=nid, name=name)


class _Machine:
    def __init__(self, c: "FakeCluster"):
        self.c = c

    # create(start, ...) — start is FromOci-like (has .disk only) or FromPoint-like (has .point and .disk)
    def create(self, start: Any, **kwargs: Any):
        c = self.c
        point_id = getattr(start, "point", None)
        disk = start.disk
        devices = list(kwargs.get("devices") or [])
        if point_id is not None:
            if point_id not in c.points:
                raise virtax.Missing(virtax.NoSuchPoint(point=point_id), "no such point")
            point = c.points[point_id]
            if not point["ready"]:
                raise virtax.Conflict(None, "point is still being made")
            cpus, memory = point["cpus"], point["memory"]
            src = point_id
        else:
            cpus = kwargs.get("cpus") or 1
            memory = kwargs.get("memory") or virtax.GiB
            src = None
        mid = c.new_id("mch")
        boot_disks = [disk] + [d.disk for d in devices if hasattr(d, "disk")]
        m = {
            "id": mid,
            "name": kwargs.get("name"),
            "phase": "running",
            "cpus": cpus,
            "memory": memory,
            "devices": devices,
            "labels": dict(kwargs.get("labels") or {}),
            "disks": boot_disks,
            "from": src,
        }
        c.machines[mid] = m
        c.calls.append(("machine.create", mid, src))
        return virtax.Arrived(machine=c.machine_view(mid))

    def capture(self, machine: str, *, name: str | None = None, labels: dict | None = None, wait: bool = False):
        c = self.c
        if c.fail_capture_conflicts > 0:
            c.fail_capture_conflicts -= 1
            raise virtax.Conflict(None, "another worker has not let the disk go yet")
        if machine not in c.machines:
            raise virtax.Missing(virtax.NoSuchMachine(machine=machine), "no such machine")
        m = c.machines[machine]
        pid = c.new_id("pnt")
        devices = []
        for d in m["devices"]:
            if hasattr(d, "network"):
                devices.append(virtax.NetDevice(name=d.name, network=d.network, egress=True))
            else:
                devices.append(d)
        c.points[pid] = {
            "id": pid,
            "of": machine,
            "ready": True,
            "disks": [("boot", m["disks"][0])],
            "devices": tuple(devices),
            "cpus": m["cpus"],
            "memory": m["memory"],
            "name": name,
            "labels": dict(labels or {}),
        }
        c.calls.append(("machine.capture", machine, pid))
        return c.point_view(pid)

    def get(self, machine: str):
        if machine not in self.c.machines:
            raise virtax.Missing(virtax.NoSuchMachine(machine=machine), "no such machine")
        return self.c.machine_view(machine)

    def list(self, **_: Any):
        return [self.c.machine_view(mid) for mid in self.c.machines]

    def until(self, machine: str, phase: str):
        return self.get(machine)

    def stop(self, machine: str, *, force: bool | None = None, wait: bool = False, **_: Any):
        if machine in self.c.machines:
            self.c.machines[machine]["phase"] = "stopped"
        return virtax.Wanted(machine=machine, wanted="stopped", gently=None)

    def hibernate(self, machine: str, *, wait: bool = False):
        if machine not in self.c.machines:
            raise virtax.Missing(virtax.NoSuchMachine(machine=machine), "no such machine")
        self.c.machines[machine]["phase"] = "hibernated"
        return virtax.Arrived(machine=self.c.machine_view(machine))

    def wake(self, machine: str, *, wait: bool = False):
        if machine not in self.c.machines:
            raise virtax.Missing(virtax.NoSuchMachine(machine=machine), "no such machine")
        self.c.machines[machine]["phase"] = "running"
        return virtax.Arrived(machine=self.c.machine_view(machine))

    def remove(self, machine: str, *, disks: str | None = None):
        c = self.c
        if machine not in c.machines:
            raise virtax.Missing(virtax.NoSuchMachine(machine=machine), "no such machine")
        m = c.machines.pop(machine)
        if disks == "all":
            for d in m["disks"]:
                c.disks.pop(d, None)
        c.calls.append(("machine.remove", machine, disks))
        return SimpleNamespace(left=[], machine=machine)


class _Inside:
    def __init__(self, c: "FakeCluster"):
        self.c = c

    def exec(self, machine: str, command: list[str], **_: Any):
        c = self.c
        if machine not in c.machines:
            raise virtax.Missing(virtax.NoSuchMachine(machine=machine), "no such machine")
        key = " ".join(command)
        hook = c.exec_hooks.get(key)
        if hook is not None:
            hook(machine, command)
        if key in c.exec_signals:
            code, output = None, ""
            c.exec_log.append((machine, command, 128))
            return FakeCommand(code, output, signal=c.exec_signals[key])
        code, output = c.exec_results.get(key, c.default_exec)
        c.exec_log.append((machine, command, code))
        return FakeCommand(code, output)


class _Cluster:
    def __init__(self, c: "FakeCluster"):
        self.c = c

    def version(self):
        return SimpleNamespace(build="fake-build")


class FakeCluster:
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self.machines: dict[str, dict] = {}
        self.disks: dict[str, dict] = {}
        self.points: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.fail_capture_conflicts = 0
        self.exec_results: dict[str, tuple[int | None, str]] = {}
        self.default_exec: tuple[int | None, str] = (0, "")
        self.exec_hooks: dict[str, Any] = {}
        self.exec_signals: dict[str, str] = {}
        self.exec_log: list[tuple[str, list[str], int]] = []
        self.calls: list[tuple] = []
        self.image = _Image(self)
        self.disk = _Disk(self)
        self.point = _Point(self)
        self.machine = _Machine(self)
        self.network = _Network(self)
        self.inside = _Inside(self)
        self.cluster = _Cluster(self)

    def new_id(self, prefix: str) -> str:
        return f"{prefix}_{next(self._ids):04d}"

    def machine_view(self, mid: str):
        m = self.machines[mid]
        return SimpleNamespace(
            id=mid, name=m["name"], phase=m["phase"], labels=dict(m["labels"]),
            shape=SimpleNamespace(cpus=m["cpus"], memory=m["memory"], kind="oci", devices=tuple(m["devices"])),
        )

    def point_view(self, pid: str):
        p = self.points[pid]
        return SimpleNamespace(
            id=pid,
            ready=p["ready"],
            disks=tuple(SimpleNamespace(name=name, disk=disk) for name, disk in p["disks"]),
            shape=SimpleNamespace(
                cpus=p["cpus"], memory=p["memory"], kind="oci", devices=tuple(p["devices"])
            ),
            labels=dict(p["labels"]),
            name=p["name"],
        )
