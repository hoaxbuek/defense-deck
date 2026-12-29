import json
import sys

from evals import load_test


def test_load_test_completes_every_project(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["load_test", "--projects", "2", "--workers", "1"])
    monkeypatch.delenv("PAPERSTAGE_AUTH", raising=False)

    assert load_test.main() == 0

    report = json.loads(capsys.readouterr().out)
    assert report["projects"] == 2
    assert report["successes"] == 2
    assert report["failures"] == []
    assert report["p50_execution_ms"] > 0
