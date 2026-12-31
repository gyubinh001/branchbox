# Branchbox

[![CI](https://github.com/gyubinh001/branchbox/actions/workflows/ci.yml/badge.svg)](https://github.com/gyubinh001/branchbox/actions/workflows/ci.yml)

**Branchable, transactional sandboxes for AI agents on [Virtax](https://virtax.dev).**

Hackathon entry for the [Virtax Holiday Hackathon](https://virtax.dev/hackathon/) (Dec 21, 2026 – Jan 2, 2027).
Everything in this repository was written during the hackathon (Dec 26–27, 2026).

An AI coding agent runs shell commands in a sandbox. A step fails halfway — a broken
`rm -rf`, a half-finished `npm install`, a test run that times out after leaving
garbage behind — and the sandbox is poisoned: retrying means starting a fresh
machine and rebuilding its state. And trying two fixes in parallel means two
full environments.

**Demo video (2:26, v3): https://youtu.be/te0DXPHoepg — also in the repo: [`docs/demo.mp4`](docs/demo.mp4)** — recorded on the 8 vCPU / 32 GiB cluster: `scripts/live_test.sh` (transactional run, failure → rollback, state after rollback, fork, rewind), `bb bench --rounds 3`, `bb bench --parallel 4` (11.85 ops/s) and `--parallel 8` (10.72 ops/s), 32 unit tests, and the CI runs. The first recording (1:41, 1 vCPU host) is https://youtu.be/8pkXXd5nZAU (unlisted).

![Branchbox dashboard](docs/dashboard.png)


Branchbox makes sandbox state **branchable and transactional** by building every
operation from four Virtax primitives — a point (snapshot with memory), a
copy-on-write disk copy, a machine started from a point, and hibernation:

* **`bb run <box> -- <cmd>` is transactional.** Before the command, Branchbox
  captures a point of the running machine. If the command exits non-zero (or is
  signalled, or times out), Branchbox starts a fresh machine from that point and
  deletes the damaged one — the box is *rewound*, state and all. If it exits 0,
  the point stays on the timeline as a place to rewind to.
* **`bb fork <box>` branches a running box** into a new box from its current
  memory state (capture → disk copy → machine from point), so alternative
  fixes run side by side from the same starting point.
* **`bb snapshot`, `bb rewind`, `bb sleep`, `bb wake`, `bb destroy`** manage the
  timeline: name a point, go back to any point, hibernate an idle box, wake it,
  or remove everything it owns.
* **HTTP API + live dashboard + Prometheus metrics** (`bb serve`).

```
$ bb new alpha
created bx_500cc670 (alpha) from pnt_6e1cf285a16a9eb32f96
machine mch_a5d3e946a2aaa3cf129e  fork took 208.0 ms (point 10.8 + copy 4.7 + start 192.5)

$ bb run bx_500cc670 -- sh -c 'echo hello > /tmp/a; cat /tmp/a'
hello
[exit=0  capture=147.2ms  exec=50.6ms  total=198.8ms]

$ bb run bx_500cc670 -- sh -c 'rm /tmp/a; echo gone; exit 3'
gone
[exit=3  ROLLED BACK  capture=122.8ms  exec=44.2ms  rollback=188.3ms  total=356.4ms]

$ bb run bx_500cc670 -- sh -c 'cat /tmp/a'      # the half-done command was undone
hello
[exit=0  capture=132.8ms  exec=45.4ms  total=179.0ms]
```

(These are real timings from a single-node Virtax 0.1.21 cluster running inside a
1 vCPU / 4 GiB boxd machine, nested KVM. See [Benchmark](#benchmark).)

---

## How it uses Virtax under the hood

Branchbox never touches a hypervisor: everything is the public Virtax control
API through the [Python SDK](https://docs.virtax.dev/reference/python-sdk)
(`virtax` on PyPI, 0.1.21). Each operation maps to one or two API calls:

| Branchbox operation | Virtax calls | Why it is fast / safe |
| --- | --- | --- |
| build the template | `image.oci(image)` → `machine.create(wait=True)` → `machine.capture(wait=True)` → `machine.stop` + `machine.remove` (disk kept) | one prepared `alpine:3.20` machine becomes a **template point** — every box starts from it with its page cache warm |
| `new` / `fork` a box | `point.get` (wait ready) → `disk.copy(boot)` → `image.point(point, disk=copy)` → `machine.create(devices=[NetDevice(…)], labels={"branchbox.box": id}, wait=True)` | a point's memory is copy-on-write: the new machine resumes the template's process instead of booting (no image pull, no boot) |
| transactional `run` | `machine.capture(wait=True)` before, `inside.exec` stream (stdout + `Exited`/`Signalled` codes), and on failure `disk.copy` + `machine.create(from point)` + `machine.stop(force)` / `machine.remove(disks="all")` | a capture copies nothing (COW memory marked at one instant); the rewind is one fork |
| `snapshot` / `rewind` | `machine.capture(wait=True)` → point on the timeline; rewind = fork from that point + remove the old machine | any point on the timeline is a valid rewind target, any number of times |
| `sleep` / `wake` | `machine.hibernate(wait=True)` / `machine.wake(wait=True)` | memory goes to the shared pool; the worker is freed |
| isolation | one `network.create("branchbox")`; every fork gets a `NetDevice(name="eth0", network=…)` with `egress=False` (none) by default | virtual networks are eBPF-enforced per network; `egress` is **not** inherited by a fork, so Branchbox passes it explicitly on every fork |
| cleanup | `machine.remove(disks="all")` + `point.remove` for every point on the box's timeline no other box uses | the template point and a parent box's branch point are never removed while referenced |
| crash recovery | machines are labelled `branchbox.box=<id>`; `bb orphans` lists machines whose box the store forgot, `bb orphans --prune` removes them | state is one JSON file with atomic writes |

Details that the code cares about (all documented Virtax behaviour):

* **A capture can be refused for a moment** (`virtax.Conflict` — a disk has not
  been let go yet, the machine is moving). `Engine._capture` retries with a
  short backoff instead of failing the user's command.
* **A point must be ready before its disks are copied.** `point.ready()` /
  `capture(wait=True)` before `disk.copy`.
* **A fork's devices are matched to the point's by name**: the net device is
  re-declared on Branchbox's network, blocks are copied, and the boot disk is the
  fresh copy handed to `image.point(point, disk=copy)`.
* **A fork keeps the source's memory and its guest services**, so the template
  must not hold anything that has to be unique per machine (see *Limitations*).
* **`egress` is not taken over** by a fork: every fork is created with the
  engine's egress policy again (closed by default).

### What is new during the hackathon

Everything here: `branchbox/` (engine, store, HTTP service, dashboard, CLI,
metrics), `tests/` (32 unit tests against an in-memory fake control plane),
`scripts/`. No earlier code was used; the only dependencies are `virtax` (PyPI)
and the Python standard library.

---

## Quick start

Requirements: a running Virtax cluster (single node is enough — see
[docs.virtax.dev/setup/install/one-server](https://docs.virtax.dev/setup/install/one-server)),
Python 3.10+, and a `vx` API key.

```bash
# on the cluster host (or anywhere the control API is reachable)
git clone https://github.com/gyubinh001/branchbox && cd branchbox
pip install virtax .
export VIRTAX_API=10.0.0.5            # control node IP (:7400) or https://api.example.com
export VIRTAX_API_KEY=$(cat .virtax-state/api-key)   # from virtax-install

bb template                            # prepare the template point once
bb new alpha                           # a box from the template point
bb run alpha -- sh -c 'echo hi > /tmp/a; cat /tmp/a'
bb run alpha -- sh -c 'rm /tmp/a; exit 3'   # fails -> rolled back
bb run alpha -- cat /tmp/a             # still there
bb run alpha --no-txn -- sh -c 'exit 1'  # options go before '--'; nothing after it is touched
bb snapshot alpha --label good
bb fork alpha --name alpha-b           # branch from the current state
bb ls
bb rewind alpha                        # back to the latest point
bb sleep alpha && bb wake alpha
bb destroy alpha-b && bb destroy alpha
bb bench                               # measure this cluster's primitives
bb bench --parallel 4                  # 4 boxes side by side (needs room for 4): wall time + ops/s
bb serve --port 8787                   # HTTP API + dashboard + /metrics
```

Environment: `BRANCHBOX_STATE` (state file, default `~/.branchbox/state.json`),
`BRANCHBOX_IMAGE` (template OCI image, default `docker.io/library/alpine:3.20`),
`BRANCHBOX_EGRESS=1` (let sandboxes reach the internet; default: no egress).

### HTTP API

`bb serve --host 127.0.0.1 --port 8787` — JSON in/out; `GET /` is a live
dashboard of every box and its timeline, `GET /metrics` is Prometheus text.

| Method & path | Body | Result |
| --- | --- | --- |
| `GET /healthz` | | `{"ok": true, "cluster_build": …}` |
| `GET /v1/boxes` | | every box + template |
| `POST /v1/boxes` | `{"name", "from_point", "note"}` | new box from the template point |
| `GET /v1/boxes/{id}` | | one box, refreshed phase, timeline, events |
| `POST /v1/boxes/{id}/run` | `{"cmd": [...], "cwd", "env", "timeout", "txn": true, "label"}` | `{exit_code, output, rolled_back, checkpoint, timings}` |
| `POST /v1/boxes/{id}/snapshot` | `{"label"}` | point record |
| `POST /v1/boxes/{id}/fork` | `{"name", "from_point"}` | child box |
| `POST /v1/boxes/{id}/rewind` | `{"point"}` (default: latest) | box back on an earlier point |
| `POST /v1/boxes/{id}/sleep` / `wake` | | box |
| `DELETE /v1/boxes/{id}` | | removes machine, disks, unreferenced points |
| `GET /metrics` | | `branchbox_runs_total{result="ok|rolled_back|failed"}`, `branchbox_forks_total`, `branchbox_rollbacks_total`, `branchbox_rewinds_total`, `branchbox_fork_seconds` / `branchbox_capture_seconds` histograms, `branchbox_boxes` gauge … |

---

## How it is put together

```
branchbox/
  core.py     Engine — every operation over Virtax (template, fork, run, snapshot, fork_box, rewind, sleep, wake, destroy, orphans, benchmark, benchmark_parallel); one lock per box
  store.py    atomic JSON state (boxes, timelines, template, network), one RLock
  service.py  ThreadingHTTPServer JSON API (routes above), error mapping to 400/404/502
  dashboard.py single-file live dashboard served at /
  metrics.py  dependency-free Prometheus text registry (counters, gauges, histograms)
  cli.py      `bb` command line
tests/
  fake_virtax.py  in-memory stand-in for virtax.Client (machines, points, disks, networks, exec)
  test_core.py    22 tests: template (built once when 4 threads ask), fork, txn commit/rollback, timeout and signal rollback, non-transactional run, rewind and its point-on-timeline check, snapshot, fork lineage, sleep/wake, auto-wake, destroy/shared points, capture-conflict retry, restart, orphans, store refresh from another process, other boxes running at the same time, one box serialised, parallel benchmark
  test_service.py 4 tests: dashboard/health, full lifecycle over HTTP + metrics, two boxes running over HTTP at the same time, error mapping (400/404/405)
  test_cli.py     4 tests: `bb run <box> [options] -- cmd` parsing, exit status, bench summary output
  test_metrics.py 2 tests: Prometheus text (counters, gauges, histogram buckets), p50/p90 summary
scripts/
  live_test.sh    the same lifecycle against a real Virtax cluster
```

A box's state is a JSON record: its machine id, state (`running`/`asleep`),
`base_point`, the `points` timeline (`kind`: `base`, `checkpoint`, `snapshot`,
`branch`; `owned` says whether this box may delete it), and an `events` log with
timings for every operation (`create`, `run`, `snapshot`, `fork`, `rewind`,
`sleep`, `wake`). Every mutation is written atomically (temp file, fsync,
rename), so a crash never leaves half a document; `bb orphans` reconciles
machines labelled `branchbox.box=…` that the store no longer knows.

### Concurrency: one box at a time, many boxes at once

`Engine` keeps a re-entrant lock per box. Operations on the same box (`run`,
`snapshot`, `fork`, `rewind`, `sleep`, `wake`, `destroy`) are serialised, so
two HTTP clients can never drive one box into a mixed state; different boxes
do not wait for each other. The template and the network are created once
under a setup lock even if several `bb new` calls arrive together, and the
store merges with the file before every write so a write to one box never
drops another box that a thread (or another `bb` process) just wrote.

That is what lets an agent fan out: fork N boxes, run N candidate fixes at the
same time, keep the one that passed. `bb bench --parallel N` measures exactly
that — wall time for N boxes running transactional commands and rollbacks side
by side, next to the per-operation time each box saw — and reports ops/s.

---

## Testing

From the repository root (the cloned `branchbox` directory):

```bash
python3 -m pytest -q            # 32 unit tests, no cluster needed (pytest>=8: pip install -e ".[dev]")
scripts/live_test.sh            # end-to-end against VIRTAX_API / VIRTAX_API_KEY (needs jq and bb on PATH)
```

`live_test.sh` runs the whole lifecycle on a real cluster: template, new box,
successful transactional run, failing run + rollback (and checks the rolled-back
file state), snapshot, fork, sleep/wake, rewind, destroy, and asserts nothing is
left behind except the template point and its disk.

---

## Benchmark

`bb bench --rounds 3` on the hackathon host: **a single-node Virtax 0.1.21
cluster inside a boxd machine (1 vCPU / 4 GiB, nested KVM, kernel 6.18.0-boxd6)**.

| Step | Time |
| --- | --- |
| fork a new box from the template point (`new` / `fork`) | 86–208 ms (disk copy 3–5 ms, machine start 86–193 ms) |
| capture a point (`snapshot` / pre-run checkpoint) | 137.8–187 ms |
| transactional run, success (`capture` + `exec`) | 123–209 ms |
| transactional run, failure → rollback (fork from checkpoint + remove damaged machine) | 187–233 ms (total ~356 ms) |
| rewind to a point | 238–278 ms |
| hibernate / wake | 194–277 ms / 89–241 ms |

A second `bb bench --rounds 3` run on the same host landed inside every range
(fork 89.4 ms, snapshot 137.8–149.6 ms, txn 161.4–208.7 ms, rollback 205.6–233.0 ms,
rewind 238.3 ms, sleep 276.5 ms, wake 135.6 ms).

### Many boxes at once (`bb bench --parallel N`)

`bb bench --parallel 2 --rounds 1` on the same host — 2 boxes at the same time,
4 transactional commands (2 committed, 2 rolled back):

| Step | Wall time | Per box |
| --- | --- | --- |
| create 2 boxes in parallel | 162.5 ms | 137–160 ms |
| 4 transactional commands in parallel | 1,199.8 ms → 3.33 ops/s | ok 444–575 ms, rollback 323–342 ms |
| destroy 2 boxes in parallel | 250.7 ms | |

The two boxes share the single vCPU of this host, so each command is slower than
it is alone; what the parallel run shows is that they ran at the same time (one
lock per box) and that a bigger host can fan out with the same command
(`bb bench --parallel N`, reported as wall time and ops/s).

(These numbers are dominated by control-plane round trips on a 1 vCPU nested
host; a faster host and more vCPUs make them smaller. Nothing in Branchbox waits
on boot: every fork resumes the template point's memory.)

### A multi-core host (8 vCPU / 32 GiB)

The same cluster and the same Branchbox on a larger boxd machine — single-node
Virtax 0.1.21 on **8 vCPU / 32 GiB, nested KVM, kernel 6.18.0-boxd6** (template
image `mirror.gcr.io/library/alpine:3.20`; see the note below on docker.io).

| Step | Time (`bb bench --rounds 3`) |
| --- | --- |
| fork a new box from the template point | 125.9 ms (template point prepared in 2.44 s) |
| capture a point | 73.3–103.5 ms (median 92.7) |
| transactional run, success | 97.3–148.1 ms (median 141.1) |
| rollback (fork from checkpoint + remove damaged machine) | 257.4–301.6 ms (median 267.4) |
| rewind to a point | 245.6 ms |
| hibernate / wake | 252.3 ms / 130.8 ms |

`bb bench --parallel 4 --rounds 2` — 4 boxes at once, 12 transactional commands
(8 committed, 4 rolled back):

| Step | Wall time | Per box |
| --- | --- | --- |
| create 4 boxes in parallel | 302.6 ms | 169.5–300.0 ms |
| 12 transactional commands in parallel | 1,012.7 ms → 11.85 ops/s | ok 124.6–221.9 ms (median 172.1), rollback 303.9–461.2 ms |
| destroy 4 boxes in parallel | 377.5 ms | |

`bb bench --parallel 8 --rounds 1` — 8 boxes at once, 16 transactional commands:

| Step | Wall time | Per box |
| --- | --- | --- |
| create 8 boxes in parallel | 377.2 ms | 158.1–365.1 ms |
| 16 transactional commands in parallel | 1,492.5 ms → 10.72 ops/s | ok 251.1–401.3 ms, rollback 562.8–775.0 ms |
| destroy 8 boxes in parallel | 557.1 ms | |

On a host with spare vCPUs the boxes really do run side by side: 4 boxes keep
11.85 ops/s and 8 boxes 10.72 ops/s, where the single vCPU host managed 3.33
ops/s with 2. (Every timing in this section is from `bb bench` on that host,
2026-12-26.)

Note on registries: the worker pulls the template image when the first box is
made. If docker.io answers `TOOMANYREQUESTS` (anonymous pull limit), the worker
retries with back-off and the first `bb new` waits; pointing `BRANCHBOX_IMAGE`
at a mirror such as `mirror.gcr.io/library/alpine:3.20` pulls the same image
at once.

---

## Limitations and next steps

* The HTTP service has no authentication (bind it to localhost or a private
  network). One engine process owns the state file; other `bb` processes see
  its writes (the store refreshes by mtime, and a write merges with the file
  first, so boxes do not clobber each other).
* A fork keeps the source's memory, so the template image should not carry
  per-machine identity (`/etc/machine-id` is shared by forks — a guest service
  with the `after-start-from-point` hook is the Virtax-native place to renew it).
* Egress is closed by default: with `egress=False` a box cannot reach the
  internet. Set `BRANCHBOX_EGRESS=1` (or `Engine(..., egress=True)`) for boxes
  that need it.
* Every transactional command captures a point (~150 ms here). For long
  pipelines, mark risky steps transactional and use `--no-txn` for the rest.
* Points stay until the box is destroyed (or another box still references them);
  there is no retention policy yet. `bb orphans --prune` cleans machines, not points.
* Template size is fixed at 1 vCPU / 1 GiB (the point's shape). A per-box size
  would mean capturing templates of different shapes.

## License

MIT — see [LICENSE](LICENSE).
