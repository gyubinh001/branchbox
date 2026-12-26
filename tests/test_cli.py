"""CLI tests: option parsing around `bb run ... -- cmd`, exit codes and bench output."""

from __future__ import annotations

from branchbox import cli


class _FakeEngine:
    def __init__(self):
        self.calls = []

    def run(self, box, cmd, **kwargs):
        self.calls.append((box, list(cmd), kwargs))
        return {"exit_code": 0, "output": "hi\n", "rolled_back": False,
                "timings": {"capture_ms": 1.5, "exec_ms": 2.5, "total_ms": 4.0}}

    def benchmark(self, rounds=3):
        return {"create_fork_ms": [100.0, 120.0], "txn_exec_ms": [10.0, 30.0, 20.0], "rollback_ms": []}

    def benchmark_parallel(self, boxes=4, rounds=1):
        return {"boxes": boxes, "rounds": rounds, "create_wall_ms": 400.0,
                "create_ms": [100.0, 110.0], "run_wall_ms": 50.0,
                "txn_ok_ms": [20.0, 22.0], "rollback_ms": [30.0, 33.0],
                "destroy_wall_ms": 60.0, "operations": 2 * (rounds + 1),
                "ops_per_second": 80.0}


def test_options_after_the_box_are_parsed_and_the_rest_is_the_command(monkeypatch, capsys):
    fake = _FakeEngine()
    monkeypatch.setattr(cli, "_engine", lambda: fake)
    rc = cli.main(["run", "bx_1", "--no-txn", "--", "sh", "-c", "echo hi"])
    assert rc == 0
    box, cmd, kwargs = fake.calls[0]
    assert box == "bx_1"
    assert cmd == ["sh", "-c", "echo hi"]
    assert kwargs["txn"] is False
    out = capsys.readouterr().out
    assert "hi" in out and "exit=0" in out and "ROLLED BACK" not in out


def test_run_without_a_separator_passes_words_after_the_box(monkeypatch):
    fake = _FakeEngine()
    monkeypatch.setattr(cli, "_engine", lambda: fake)
    assert cli.main(["run", "bx_1", "echo", "hi"]) == 0
    box, cmd, kwargs = fake.calls[0]
    assert box == "bx_1" and cmd == ["echo", "hi"] and kwargs["txn"] is True


def test_failing_command_returns_exit_status_1_and_prints_rollback(monkeypatch, capsys):
    class Failing(_FakeEngine):
        def run(self, box, cmd, **kwargs):
            return {"exit_code": 3, "output": "boom\n", "rolled_back": True,
                    "timings": {"capture_ms": 1.0, "exec_ms": 2.0, "rollback_ms": 5.0, "total_ms": 8.0}}

    monkeypatch.setattr(cli, "_engine", lambda: Failing())
    assert cli.main(["run", "bx_1", "--", "false"]) == 1
    assert "ROLLED BACK" in capsys.readouterr().out


def test_bench_prints_median_summary_and_parallel_wall_time(monkeypatch, capsys):
    fake = _FakeEngine()
    monkeypatch.setattr(cli, "_engine", lambda: fake)
    assert cli.main(["bench", "--rounds", "3"]) == 0
    out = capsys.readouterr().out
    assert "median" in out and "txn_exec_ms" in out
    assert "rollback_ms" not in out  # an empty list prints nothing

    assert cli.main(["bench", "--parallel", "2", "--rounds", "1"]) == 0
    out = capsys.readouterr().out
    assert "2 boxes at the same time" in out
    assert "ops/s" in out
    assert "median" in out
