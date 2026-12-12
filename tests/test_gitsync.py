import subprocess

import pytest

from agent_usage_ledger import gitsync, store
from agent_usage_ledger.ledger import dedupe, rollup


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    path = tmp_path / "shared.git"
    git("init", "-q", "--bare", str(path))
    return str(path)


def machine(tmp_path, name):
    return store.open_state(tmp_path / name)


def row(row_id, **kw):
    return {"row_id": row_id, "ts": "2026-03-02T10:00:00Z", "agent": "alice", **kw}


def test_two_machines_publish_own_branches_and_load_merges_by_row_id(tmp_path, remote):
    a, b = machine(tmp_path, "a"), machine(tmp_path, "b")
    store.record_rows(a, [row("a1", cost=1.0), row("shared", cost=2.0)], install="machine-a")
    store.record_moments(a, [{"ts": "2026-03-02T10:00:00Z", "kind": "merge"}])
    store.record_rows(b, [row("b1", cost=4.0),
                          row("shared", cost=3.0, ts="2026-03-02T11:00:00Z")],
                      install="machine-b")
    ra = gitsync.publish(a, "machine-a", remote)
    rb = gitsync.publish(b, "machine-b", remote)
    assert ra["changed"] and rb["changed"]
    branches = git("--git-dir", remote, "for-each-ref", "--format=%(refname)")
    assert branches.split() == ["refs/heads/usage/machine-a", "refs/heads/usage/machine-b"]
    files = git("--git-dir", remote, "ls-tree", "--name-only", "usage/machine-a")
    assert files.split() == ["moments.jsonl", "rows.jsonl"]

    reader = machine(tmp_path, "reader")
    assert gitsync.pull(reader, remote) == ["machine-a", "machine-b"]
    rows, moments = gitsync.load(reader)
    assert {r["row_id"] for r in dedupe(rows)} == {"a1", "b1", "shared"}
    (total,) = rollup(rows, by=("agent",))
    assert total["cost"] == 8.0                        # newest copy of "shared" wins
    assert len(moments) == 1


def test_publish_is_a_no_op_when_nothing_changed_and_chains_otherwise(tmp_path, remote):
    a = machine(tmp_path, "a")
    store.record_rows(a, [row("a1")])
    first = gitsync.publish(a, "machine-a", remote)
    again = gitsync.publish(a, "machine-a", remote)
    assert again["changed"] is False and again["commit"] == first["commit"]
    store.record_rows(a, [row("a2")])
    third = gitsync.publish(a, "machine-a", remote)
    assert third["changed"]
    parent = git("--git-dir", remote, "rev-parse", "usage/machine-a^")
    assert parent == first["commit"]


def test_a_fresh_state_dir_chains_on_the_published_tip(tmp_path, remote):
    a = machine(tmp_path, "a")
    store.record_rows(a, [row("a1")])
    first = gitsync.publish(a, "machine-a", remote)
    rebuilt = machine(tmp_path, "a-rebuilt")
    store.record_rows(rebuilt, [row("a1"), row("a2")])
    second = gitsync.publish(rebuilt, "machine-a", remote)
    assert git("--git-dir", remote, "rev-parse", f"{second['commit']}^") == first["commit"]


def test_commits_use_a_neutral_identity_by_default(tmp_path, remote, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    a = machine(tmp_path, "a")
    store.record_rows(a, [row("a1")])
    gitsync.publish(a, "machine-a", remote)
    who = git("--git-dir", remote, "log", "-1", "--format=%an <%ae>", "usage/machine-a")
    assert who == "usage-ledger machine-a <usage-ledger@invalid>"


def test_a_second_machine_using_the_same_install_name_is_caught(tmp_path, remote):
    a = machine(tmp_path, "a")
    store.record_rows(a, [row("a1")])
    gitsync.publish(a, "machine-a", remote)
    clash = machine(tmp_path, "clash")
    store.record_rows(clash, [row("x1")])
    gitsync.publish(clash, "machine-a", remote)   # a fresh state dir chains on the tip
    store.record_rows(a, [row("a2")])
    with pytest.raises(gitsync.SyncError, match="install name"):
        gitsync.publish(a, "machine-a", remote)
    assert gitsync.publish(a, "machine-a", remote, force=True)["changed"]


def test_pulling_does_not_hide_a_name_clash(tmp_path, remote):
    a = machine(tmp_path, "a")
    store.record_rows(a, [row("a1")])
    gitsync.publish(a, "machine-a", remote)
    clash = machine(tmp_path, "clash")
    store.record_rows(clash, [row("x1")])
    gitsync.publish(clash, "machine-a", remote)
    gitsync.pull(a, remote)
    store.record_rows(a, [row("a2")])
    with pytest.raises(gitsync.SyncError):
        gitsync.publish(a, "machine-a", remote)


@pytest.mark.parametrize("name", ["", "../x", "a b", "-flag", "x.lock", "usage/x"])
def test_bad_install_names_are_refused(tmp_path, remote, name):
    with pytest.raises(gitsync.SyncError):
        gitsync.publish(machine(tmp_path, "a"), name, remote)


def test_missing_or_unreachable_remote_is_a_clear_error(tmp_path):
    a = machine(tmp_path, "a")
    with pytest.raises(gitsync.SyncError):
        gitsync.publish(a, "machine-a", "")
    with pytest.raises(gitsync.SyncError):
        gitsync.pull(a, str(tmp_path / "does-not-exist.git"))


def test_load_without_any_pull_is_just_the_local_ledger(tmp_path):
    a = machine(tmp_path, "a")
    store.record_rows(a, [row("a1")])
    rows, moments = gitsync.load(a)
    assert [r["row_id"] for r in rows] == ["a1"] and moments == []
