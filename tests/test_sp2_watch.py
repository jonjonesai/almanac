"""Regression: a channel unlinked in Metricool must not hide behind "-> 3/4" (2026-12-02)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sp2_watch as w  # noqa: E402

OK = "{'youtube': 'ok', 'threads': 'ok'}"
UN = "{'youtube': 'ok', 'threads': 'queued-UNLINKED (will fail until reconnected)'}"


def _ledger(tmp_path, *entries):
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "daily-ledger.md").write_text(
        "\n".join(f"- {d} 15:00 [TOPIC: x\nmore] {d} -> {r} {legs} url" for d, r, legs in entries) + "\n")
    w.SP2 = tmp_path


def test_streak_reports_first_unlinked_run(tmp_path):
    _ledger(tmp_path, ("2026-11-01", "2/2", OK), ("2026-11-02", "1/2", UN), ("2026-11-03", "1/2", UN))
    assert {k: str(v) for k, v in w.unlinked_legs("b").items()} == {"threads": "2026-11-02"}


def test_reconnect_clears_alarm(tmp_path):
    _ledger(tmp_path, ("2026-11-02", "1/2", UN), ("2026-11-03", "2/2", OK))
    assert w.unlinked_legs("b") == {}


def test_no_ledger(tmp_path):
    w.SP2 = tmp_path
    assert w.unlinked_legs("nope") == {}
