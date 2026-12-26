# Branchbox architecture

Branchbox is three small layers over one Virtax cluster:

```
   bb (CLI)          HTTP API + dashboard (ThreadingHTTPServer)
       \                    /
        \                  /
         v                v
        Engine  (branchbox/core.py)   <- the whole orchestration
         |  state (branchbox/store.py: atomic JSON)
         v
   virtax.Client  (gRPC to the control plane: machines, disks, points, networks, exec)
         |
   Virtax cluster: control node — worker (KVM) — ingress — shared storage pool
```

## A box is a machine plus a timeline

```
box bx_500cc670 "alpha"
  machine: mch_a5d3e946a2aaa3cf129e      state: running
  base_point: pnt_6e1cf285a16a9eb32f96   (the template point, owned: false)

  points:
    base        pnt_6e1cf...   (the template's point: every box starts from it)
    checkpoint  pnt_a78ec...   (captured before run 1; run 1 succeeded)
    checkpoint  pnt_ba2b4...   (captured before run 2; run 2 failed -> rolled back to it)
    checkpoint  pnt_350ca...   (captured before run 3; run 3 succeeded)
    snapshot    pnt_d4478...   ("v1")
    branch      pnt_7268b...   (captured when alpha-branch forked from this box)

  events: create, run, run(rolled_back), run, snapshot, fork, ...
```

`owned` says whether the box may delete a point when it is destroyed. A point
that another box still references (a parent's branch point used as a child's
base, or the template point) is kept.

## Transactional run

```
bb run <box> -- cmd
  |
  | 1. point P = capture(box.machine)        machine.capture(wait=True)   ~150 ms
  | 2. exit, out = inside.exec(cmd)          stream stdout, Exited/Signalled
  |
  +-- exit == 0 ----------------------------> 3a. P stays on the timeline (a rewind target)
  |
  +-- exit != 0 / signalled / timeout ------> 3b. rewind to P:
                                                   disk.copy(P.boot)          ~4 ms
                                                   image.point(P, disk=copy)
                                                   machine.create(wait=True)  ~190 ms
                                                   machine.stop(force, wait=True)
                                                   machine.remove(old, disks="all")
                                               P stays on the timeline
```

The damaged machine is **removed with its disks**; the point P (captured before
the command) is the only thing kept. The caller gets
`{exit_code, output, rolled_back: true, checkpoint: P, timings}`.

## Fork a box

```
bb fork <box> [--point P] [--name child]
  if no --point:  P = capture(box.machine)            (recorded on the parent as kind "branch")
  child = create_box(from_point=P)
    disk.copy(P.boot) -> image.point(P, disk=copy) -> machine.create(devices=[NetDevice(eth0, our network, egress)],
                                                                     labels={"branchbox.box": child_id})
```

The child's box record has `parent = <box id>`; its `base` point is P (owned by
the parent, kept while the child exists).

## Rewind

```
bb rewind <box> [--point P]     (default: last point on the timeline)
  new_machine = fork from P  (disk copy + machine from point)
  machine.stop(force) + machine.remove(old, disks="all")
  box.machine = new_machine
```

A rewind never deletes points — you can rewind to the same point any number of
times — and does not add a new point to the timeline.

## Sleep / wake

`machine.hibernate(wait=True)` puts the box's memory in the pool; state becomes
`asleep`. `bb wake` (or any `run`/`snapshot`/`fork` on an asleep box) wakes it.
On a single-node cluster there is only one worker, so hibernation frees memory
rather than moving the machine; on a multi-worker cluster the wake lands on any
worker with room.

## Failure handling

* `machine.capture` can be refused with `virtax.Conflict` while a disk has not
  been let go or the machine is moving: `_capture` retries up to 6 times with a
  0.25 s × attempt backoff.
* `machine.create(..., wait=True)` returns an `Arrival`: `Arrived(machine)` is
  success, `CalledOff(why)` is raised as `ClusterError`, `Overtaken` waits for
  the machine to reach `running`.
* Every machine Branchbox creates carries `branchbox.box=<box id>`. If the
  process dies between creating a machine and writing the state, `bb orphans`
  lists it (by label) and `bb orphans --prune` removes it.
* State writes are atomic: JSON → temp file in the same directory → fsync → rename.

## HTTP service

`service.py` is a `ThreadingHTTPServer` whose only job is to call the Engine
and map errors: `BranchboxError` → 400, `BoxNotFound` → 404, `virtax.VirtaxError`
→ 502 with its class. A single lock serialises mutating requests. `GET /` is a
single-file dashboard that polls `GET /v1/boxes` every 3 s and posts to the
`/run`, `/snapshot`, `/fork`, `/rewind`, `/sleep`, `/wake`, `/destroy` routes.
`GET /metrics` renders counters and histograms in Prometheus text format.
