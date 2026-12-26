"""``bb`` — the Branchbox command line.

Environment

    VIRTAX_API        the cluster's control API, e.g. 10.47.0.5:7400 or https://api.example.com
    VIRTAX_API_KEY    a key from `vx key create`
    BRANCHBOX_STATE   path of the state file (default ~/.branchbox/state.json)
    BRANCHBOX_IMAGE   template OCI image (default docker.io/library/alpine:3.20)
    BRANCHBOX_EGRESS  "1" to let sandboxes reach the internet (default: no egress)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from .core import BranchboxError, Engine
from .store import Store


def _state_path() -> str:
    return os.environ.get("BRANCHBOX_STATE") or str(Path.home() / ".branchbox" / "state.json")


def _engine() -> Engine:
    import virtax

    client = virtax.Client()
    store = Store(_state_path())
    egress = os.environ.get("BRANCHBOX_EGRESS", "0") in ("1", "true", "yes")
    engine = Engine(
        client,
        store,
        template_image=os.environ.get("BRANCHBOX_IMAGE", "docker.io/library/alpine:3.20"),
        egress=egress,
    )
    return engine


def _print(value: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, default=str))
    else:
        print(value)


def _table(rows: list[list[str]], header: list[str]) -> str:
    widths = [len(h) for h in header]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(header))]
    for row in rows:
        lines.append("  ".join(str(c).ljust(widths[i]) for i, c in enumerate(row)))
    return "\n".join(lines)


def _box_line(box: dict[str, Any]) -> list[str]:
    return [
        box["id"],
        box.get("name", ""),
        box.get("state", ""),
        box.get("machine") or "-",
        str(len(box.get("points", []))),
        str(len(box.get("events", []))),
    ]


def cmd_template(engine: Engine, args: argparse.Namespace) -> int:
    tpl = engine.ensure_template(rebuild=args.rebuild)
    if args.json:
        _print(tpl, True)
    else:
        print(f"template point : {tpl['point']}")
        print(f"image          : {tpl['image']}")
        print(f"boot disk      : {tpl['boot_disk']}")
        print(f"shape          : {tpl['cpus']} cpu / {tpl['memory'] // (1024**3)} GiB")
        print(f"prepared in    : {tpl.get('prepare_ms', 0)} ms")
    return 0


def cmd_new(engine: Engine, args: argparse.Namespace) -> int:
    box = engine.create_box(name=args.name, from_point=args.from_point, note="cli")
    if args.json:
        _print(box, True)
    else:
        ev = box["events"][0]
        print(f"created {box['id']} ({box['name']}) from {ev['from_point']}")
        print(f"machine {box['machine']}  fork took {ev['timings']['total_ms']} ms "
              f"(point {ev['timings']['point_ready_ms']} + copy {ev['timings']['disk_copy_ms']} "
              f"+ start {ev['timings']['start_ms']})")
    return 0


def cmd_ls(engine: Engine, args: argparse.Namespace) -> int:
    boxes = [engine.get_box(b["id"]) for b in engine.list_boxes()]
    if args.json:
        _print(boxes, True)
        return 0
    if not boxes:
        print("no boxes")
        return 0
    print(_table([_box_line(b) for b in boxes], ["ID", "NAME", "STATE", "MACHINE", "POINTS", "EVENTS"]))
    return 0


def cmd_show(engine: Engine, args: argparse.Namespace) -> int:
    box = engine.get_box(args.box)
    if args.json:
        _print(box, True)
        return 0
    print(f"{box['id']}  {box.get('name', '')}  [{box.get('state', '')}]  machine {box.get('machine')}")
    print("points:")
    for p in box.get("points", []):
        print(f"  {p['kind']:<11} {p['id']}  {p.get('label', '')}")
    print("events:")
    for ev in box.get("events", [])[-10:]:
        summary = {k: v for k, v in ev.items() if k not in ("at",)}
        print(f"  {time.strftime('%H:%M:%S', time.localtime(ev.get('at', 0)))}  {ev.get('op')}  {json.dumps(summary, default=str)[:200]}")
    return 0


def cmd_run(engine: Engine, args: argparse.Namespace) -> int:
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("usage: bb run <box> -- <command...>", file=sys.stderr)
        return 2
    env = {}
    for item in args.env or []:
        k, _, v = item.partition("=")
        env[k] = v
    res = engine.run(args.box, cmd, cwd=args.cwd, env=env or None, timeout=args.timeout,
                     txn=not args.no_txn, label=args.label)
    if args.json:
        _print(res, True)
    else:
        sys.stdout.write(res.get("output") or "")
        t = res["timings"]
        parts = [f"exit={res['exit_code']}"]
        if res["rolled_back"]:
            parts.append("ROLLED BACK")
        if "capture_ms" in t:
            parts.append(f"capture={t['capture_ms']}ms")
        parts.append(f"exec={t['exec_ms']}ms")
        if "rollback_ms" in t:
            parts.append(f"rollback={t['rollback_ms']}ms")
        parts.append(f"total={t['total_ms']}ms")
        print("\n[" + "  ".join(parts) + "]")
    return 0 if res["exit_code"] == 0 else 1


def cmd_snapshot(engine: Engine, args: argparse.Namespace) -> int:
    res = engine.snapshot(args.box, label=args.label)
    if args.json:
        _print(res, True)
    else:
        print(f"snapshot point {res['point']['id']} took {res['point'].get('ms', 0)} ms")
    return 0


def cmd_fork(engine: Engine, args: argparse.Namespace) -> int:
    child = engine.fork_box(args.box, name=args.name, from_point=args.point, note="fork")
    if args.json:
        _print(child, True)
    else:
        ev = [e for e in child["events"] if e["op"] == "create"][0]
        print(f"forked {args.box} -> {child['id']} ({child['name']}) machine {child['machine']} in "
              f"{ev['timings']['total_ms']} ms")
    return 0


def cmd_rewind(engine: Engine, args: argparse.Namespace) -> int:
    box = engine.rewind(args.box, point_id=args.point)
    if args.json:
        _print(box, True)
    else:
        ev = [e for e in box["events"] if e["op"] == "rewind"][-1]
        print(f"rewound {box['id']} to {ev['point']} -> machine {box['machine']} in {ev['ms']} ms")
    return 0


def cmd_sleep(engine: Engine, args: argparse.Namespace) -> int:
    res = engine.sleep(args.box)
    if args.json:
        _print(res, True)
    else:
        print(f"slept {res['box']} in {res['ms']} ms")
    return 0


def cmd_wake(engine: Engine, args: argparse.Namespace) -> int:
    res = engine.wake(args.box)
    if args.json:
        _print(res, True)
    else:
        print(f"woke {res['box']} in {res['ms']} ms")
    return 0


def cmd_destroy(engine: Engine, args: argparse.Namespace) -> int:
    res = engine.destroy(args.box, purge_points=not args.keep_points)
    if args.json:
        _print(res, True)
    else:
        print(f"destroyed {res['box']} (removed {len(res['removed_points'])} points)")
    return 0


def cmd_orphans(engine: Engine, args: argparse.Namespace) -> int:
    orphans = engine.orphans()
    if args.prune:
        removed = engine.prune_orphans()
        print(f"removed {len(removed)} orphan machine(s)")
        return 0
    if args.json:
        _print(orphans, True)
    else:
        print("no orphans" if not orphans else
              "\n".join(f"{o['machine']}  box={o['box']}  {o['name']}" for o in orphans))
    return 0


def _stats_text(values: list[float]) -> str:
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return f"n={len(ordered)}  min {ordered[0]:.1f}  median {median:.1f}  max {ordered[-1]:.1f} ms"


def cmd_bench(engine: Engine, args: argparse.Namespace) -> int:
    if args.parallel and args.parallel > 1:
        res = engine.benchmark_parallel(boxes=args.parallel, rounds=args.rounds)
        if args.json:
            _print(res, True)
            return 0
        print(f"Branchbox parallel benchmark: {res['boxes']} boxes at the same time, {res['rounds']} round(s) each")
        print(f"  create   {res['boxes']} boxes in parallel   wall {res['create_wall_ms']:8.1f} ms   per box: {_stats_text(res['create_ms'])}")
        print(f"  run      {res['operations']} transactional commands in parallel   wall {res['run_wall_ms']:8.1f} ms   -> {res['ops_per_second']:.2f} ops/s")
        print(f"           successful: {_stats_text(res['txn_ok_ms'])}")
        print(f"           rolled back: {_stats_text(res['rollback_ms'])}")
        print(f"  destroy  {res['boxes']} boxes in parallel   wall {res['destroy_wall_ms']:8.1f} ms")
        return 0
    res = engine.benchmark(rounds=args.rounds)
    if args.json:
        _print(res, True)
        return 0
    print("Branchbox benchmark on this cluster")
    for key, values in res.items():
        if not values:
            continue
        print(f"  {key:<18} " + "  ".join(f"{v:8.1f} ms" for v in values))
        print(f"  {'':<18} " + _stats_text(values))
    return 0


def cmd_serve(engine: Engine, args: argparse.Namespace) -> int:
    from .service import serve

    serve(engine, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bb", description="Branchbox: branchable, transactional sandboxes on Virtax")
    p.add_argument("--json", action="store_true", help="print JSON")
    sub = p.add_subparsers(dest="command", required=True)

    t = sub.add_parser("template", help="build (or show) the template point boxes start from")
    t.add_argument("--rebuild", action="store_true")
    t.set_defaults(func=cmd_template)

    n = sub.add_parser("new", help="create a box from the template (or a point)")
    n.add_argument("name", nargs="?")
    n.add_argument("--from-point")
    n.set_defaults(func=cmd_new)

    ls = sub.add_parser("ls", help="list boxes")
    ls.set_defaults(func=cmd_ls)

    sh = sub.add_parser("show", help="show one box and its timeline")
    sh.add_argument("box")
    sh.set_defaults(func=cmd_show)

    r = sub.add_parser("run", help="run a command in a box (transactional by default)")
    r.add_argument("box")
    r.add_argument("--no-txn", action="store_true", help="do not roll back when the command fails")
    r.add_argument("--cwd")
    r.add_argument("--timeout", type=float)
    r.add_argument("--env", action="append", metavar="K=V")
    r.add_argument("--label", default="")
    r.add_argument("cmd", nargs="*", help="the command; anything after '--' is passed through "
                   "verbatim (so options like 'bb run bx --no-txn -- sh -c ...' work)")
    r.set_defaults(func=cmd_run)

    sn = sub.add_parser("snapshot", help="capture a named point of a box")
    sn.add_argument("box")
    sn.add_argument("--label", default="")
    sn.set_defaults(func=cmd_snapshot)

    f = sub.add_parser("fork", help="branch a box into a new one")
    f.add_argument("box")
    f.add_argument("--name")
    f.add_argument("--point")
    f.set_defaults(func=cmd_fork)

    rw = sub.add_parser("rewind", help="put a box back to a point (default: the latest)")
    rw.add_argument("box")
    rw.add_argument("--point")
    rw.set_defaults(func=cmd_rewind)

    sl = sub.add_parser("sleep", help="hibernate a box")
    sl.add_argument("box")
    sl.set_defaults(func=cmd_sleep)

    wk = sub.add_parser("wake", help="wake a hibernated box")
    wk.add_argument("box")
    wk.set_defaults(func=cmd_wake)

    ds = sub.add_parser("destroy", help="remove a box, its machine and its points")
    ds.add_argument("box")
    ds.add_argument("--keep-points", action="store_true")
    ds.set_defaults(func=cmd_destroy)

    o = sub.add_parser("orphans", help="machines labelled for boxes the store no longer has")
    o.add_argument("--prune", action="store_true")
    o.set_defaults(func=cmd_orphans)

    b = sub.add_parser("bench", help="measure the primitives on this cluster")
    b.add_argument("--rounds", type=int, default=3)
    b.add_argument("--parallel", type=int, default=0, metavar="N",
                   help="run N boxes at the same time and report wall-clock throughput")
    b.set_defaults(func=cmd_bench)

    sv = sub.add_parser("serve", help="run the HTTP service and dashboard")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8787)
    sv.set_defaults(func=cmd_serve)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # Everything after the first '--' is the command for `bb run`, passed
    # through verbatim; the part before it is parsed as normal options, so
    # `bb run <box> --no-txn -- sh -c ...` no longer swallows --no-txn into
    # the command.
    head, tail = raw, None
    if "--" in raw:
        cut = raw.index("--")
        head, tail = raw[:cut], raw[cut + 1:]
    parser = build_parser()
    args = parser.parse_args(head)
    if tail is not None:
        if getattr(args, "command", None) != "run":
            parser.error("'--' is only used with 'bb run <box> -- <command...>'")
        args.cmd = tail
    try:
        engine = _engine()
    except Exception as error:  # noqa: BLE001
        print(f"branchbox: cannot start: {error}", file=sys.stderr)
        return 2
    try:
        return int(args.func(engine, args) or 0)
    except BranchboxError as error:
        print(f"branchbox: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
