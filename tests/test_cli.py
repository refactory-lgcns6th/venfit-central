import json

import pytest

from common import check, cli


def run(monkeypatch, capsys, env, command):
    monkeypatch.setattr(cli.os, "environ", env)
    code = cli.main([command])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("command", ["daily", "migrate", "glossary", "bundle"])
def test_unimplemented_command_fails(monkeypatch, capsys, env, command):
    code, logs = run(monkeypatch, capsys, env, command)
    assert code == 1
    assert logs[-1]["ok"] is False


def test_missing_settings_fail_before_command(monkeypatch, capsys):
    code, logs = run(monkeypatch, capsys, {}, "check")
    assert code == 1
    assert "RAW_BUCKET" in logs[0]["message"]


def test_check_continues_after_one_failure(monkeypatch, capsys, env):
    def broken(_settings):
        raise ConnectionError("끊김")

    monkeypatch.setattr(check, "_check_db", broken)
    monkeypatch.setattr(check, "_check_neo4j", lambda _: None)
    monkeypatch.setattr(check, "_check_s3", lambda _: None)
    code, logs = run(monkeypatch, capsys, env, "check")
    assert code == 1
    results = {entry["target"]: entry["level"] for entry in logs if "target" in entry}
    assert results == {"db": "ERROR", "neo4j": "INFO", "s3": "INFO"}
