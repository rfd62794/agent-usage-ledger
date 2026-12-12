import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from agent_usage_ledger import store
from agent_usage_ledger.cli import main, parse_when

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.delenv("USAGE_LEDGER_INSTALL", raising=False)
    monkeypatch.delenv("USAGE_LEDGER_REMOTE", raising=False)
    path = tmp_path / "state"
    monkeypatch.setenv("USAGE_LEDGER_HOME", str(path))
    return path


def run(capsys, *argv):
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_record_skips_identical_copies_and_keeps_files_private(tmp_path):
    s = store.open_state(tmp_path / "s")
    r = {"row_id": "a", "ts": "2026-03-02T10:00:00Z", "input_tokens": 5}
    assert store.record_rows(s, [r, r, {"ts": "x"}]) == {"appended": 1, "unchanged": 1,
                                                         "refused": 1}
    assert store.record_rows(s, [{**r, "input_tokens": 6}])["appended"] == 1
    if os.name == "posix":
        assert stat.S_IMODE((s / "rows.jsonl").stat().st_mode) == 0o600
        assert stat.S_IMODE(s.stat().st_mode) == 0o700


def test_a_torn_last_line_costs_only_itself(tmp_path):
    s = store.open_state(tmp_path / "s")
    store.record_rows(s, [{"row_id": "a", "ts": "2026-03-02T10:00:00Z"}])
    with open(s / "rows.jsonl", "a", encoding="utf-8") as handle:
        handle.write('{"row_id": "torn", "ts": "2026-03')      # a crash mid-write
    store.record_rows(s, [{"row_id": "b", "ts": "2026-03-02T10:00:00Z"}])
    assert [r["row_id"] for r in store.read_rows(s)] == ["a", "b"]


def test_state_dir_inside_a_git_checkout_is_refused(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)
    with pytest.raises(store.StateDirError):
        store.open_state(tmp_path / "repo" / "ledger")


def test_parse_when():
    assert parse_when(None) is None
    assert parse_when("2026-03-02T10:00:00Z").hour == 10
    assert parse_when("24h") is not None and parse_when("1.5d") is not None


def test_cli_end_to_end(state, tmp_path, capsys):
    assert run(capsys, "init", "--install", "machine-a")[0] == 0
    code, out, _ = run(capsys, "import", "claude-code", str(FIX / "claude_code_session.jsonl"),
                       "--job", "parser", "--cost-basis", "subscription")
    assert code == 0 and "parsed 5" in out
    code, out, _ = run(capsys, "import", "openai", str(FIX / "openrouter_responses.jsonl"),
                       "--provider", "openrouter", "--agent", "builder-1")
    assert code == 0
    code, out, _ = run(capsys, "record", "--agent", "verifier-a", "--model", "example-small-1",
                       "--input-tokens", "1000", "--cost", "0.01", "--ts",
                       "2026-03-02T12:00:00Z")
    assert code == 0 and "appended 1" in out
    code, out, _ = run(capsys, "moment", "--kind", "merge", "--ref", "pr-1", "--ts",
                       "2026-03-02T11:00:00Z")
    assert code == 0

    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"models": [
        {"model": "example-*", "input_mtok": 1.0, "output_mtok": 2.0}]}))
    code, out, _ = run(capsys, "rollup", "--by", "agent,model", "--local", "--prices",
                       str(prices))
    assert code == 0 and "claude-code" in out and "builder-1" in out and "TOTAL" in out
    code, out, _ = run(capsys, "rollup", "--by", "agent", "--json", "--since",
                       "2026-03-02T11:59:00Z", "--until", "2026-03-02T12:01:00Z")
    groups = json.loads(out)
    assert [g["agent"] for g in groups] == ["verifier-a"] and groups[0]["cost"] == 0.01
    rows = [json.loads(line) for line in (state / "rows.jsonl").read_text().splitlines()]
    assert {r["install"] for r in rows} == {"machine-a"}

    readings = tmp_path / "readings.csv"
    readings.write_text("ts,remaining\n2026-03-02T09:00:00Z,10.00\n"
                        "2026-03-02T11:00:00Z,9.99\n")
    code, out, _ = run(capsys, "reconcile", str(readings), "--provider", "openrouter")
    assert code == 0 and "$0.01" in out


def test_cli_publish_and_pull_through_a_shared_repo(state, tmp_path, capsys, monkeypatch):
    remote = tmp_path / "shared.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    run(capsys, "init", "--install", "machine-a", "--remote", str(remote))
    run(capsys, "record", "--row-id", "x1", "--cost", "1", "--agent", "alice")
    code, out, _ = run(capsys, "publish")
    assert code == 0 and "published" in out
    assert "unchanged" in run(capsys, "publish")[1]

    other = tmp_path / "other"
    code, out, _ = run(capsys, "pull", "--state-dir", str(other), "--remote", str(remote))
    assert code == 0 and "machine-a" in out
    code, out, _ = run(capsys, "rollup", "--state-dir", str(other), "--json")
    assert json.loads(out)[0]["cost"] == 1.0


def test_cli_errors_are_clear_and_nonzero(state, capsys):
    code, _, err = run(capsys, "rollup", "--by", "colour")
    assert code == 2 and "unknown rollup field" in err
    code, _, err = run(capsys, "rollup", "--since", "last tuesday")
    assert code == 2 and "cannot read time" in err
    code, _, err = run(capsys, "publish")
    assert code == 2 and "no install name" in err
    code, _, err = run(capsys, "import", "csv", "/does/not/exist.csv")
    assert code == 2 and "cannot read" in err
    code, _, err = run(capsys, "init", "--install", "bad name")
    assert code == 2


def test_cli_record_refuses_a_row_with_no_usable_time(state, capsys):
    code, out, _ = run(capsys, "record", "--ts", "not a time")
    assert code == 1 and "refused 1" in out


def test_record_from_a_jsonl_file(state, tmp_path, capsys):
    f = tmp_path / "rows.jsonl"
    f.write_text('{"row_id": "c1", "ts": "2026-03-02T10:00:00Z", "measure": "cumulative", '
                 '"cost": 1}\n{"row_id": "c1", "ts": "2026-03-02T11:00:00Z", '
                 '"measure": "cumulative", "cost": 3}\nnot json\n')
    code, out, _ = run(capsys, "record", "--file", str(f))
    assert code == 0 and "appended 2" in out
    code, out, _ = run(capsys, "rollup", "--json")
    assert json.loads(out)[0]["cost"] == 3.0
