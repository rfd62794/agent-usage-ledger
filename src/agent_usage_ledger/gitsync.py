"""Sync ledgers between machines through a shared git repository.

Each machine (an *install*) owns exactly one branch, ``usage/<install>``, holding two
files: ``rows.jsonl`` and ``moments.jsonl``. Only that machine ever writes its branch, so
there are no merge conflicts by design. Reading fetches every ``usage/*`` branch and
merges the rows by row_id (see ledger.dedupe).

All git work happens in a private bare cache inside the state directory, with plumbing
commands (hash-object, mktree, commit-tree). Your own checkouts are never touched, and
nothing needs a working tree. Commits are authored as ``usage-ledger <install>`` with a
placeholder address unless GIT_AUTHOR_* is set, so no personal identity reaches the
shared repo by default.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from .ledger import dedupe, dedupe_moments
from .store import read_moments, read_rows

BRANCH_PREFIX = "usage/"
TRACKING = "refs/remotes/ledger/"
PUBLISHED = "refs/ledger-published/"     # what this cache last pushed, per install
_INSTALL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


#: Variables that would point git at another repository, object store or ref namespace,
#: for example when this runs inside a git hook. The private cache must not inherit them.
_REPO_ENV = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                       "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
                       "GIT_QUARANTINE_PATH"})


class SyncError(RuntimeError):
    pass


def _check_remote(remote: str) -> None:
    if not remote:
        raise SyncError("no remote: pass --remote or save one with `usage-ledger init`")
    if remote.startswith("-"):
        raise SyncError(f"bad remote {remote!r}: a remote cannot start with '-'")


def valid_install(name: str) -> bool:
    return bool(_INSTALL_RE.match(name or "")) and not name.endswith((".lock", "."))


def _git(repo: Path, *args: str, stdin: str | None = None, env: dict | None = None,
         check: bool = True) -> str:
    full_env = {k: v for k, v in os.environ.items() if k not in _REPO_ENV}
    full_env.update({"GIT_TERMINAL_PROMPT": "0", **(env or {})})
    try:
        proc = subprocess.run(["git", "--git-dir", str(repo), *args], capture_output=True,
                              input=(stdin or "").encode("utf-8"), env=full_env, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError(f"git {args[0]} could not run: {exc}") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise SyncError(f"git {args[0]} failed: {err[-400:]}")
    return proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else ""


def cache_repo(state: Path) -> Path:
    """The bare git cache inside the state directory, created on first use."""
    repo = Path(state) / "sync.git"
    if not (repo / "HEAD").exists():
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init", "-q", "--bare")
    return repo


def _jsonl(items: list[dict]) -> str:
    return "".join(json.dumps(i, sort_keys=True) + "\n" for i in items)


def publish(state: Path, install: str, remote: str, force: bool = False) -> dict:
    """Commit this machine's ledger to ``usage/<install>`` on ``remote`` and push it.
    A commit is made only when the content changed. Returns a small status dict.

    Publishing replaces the branch's content, so it refuses (SyncError) unless ``force``
    is set when another machine may be using the same install name: the branch moved on
    the remote since this state directory last published it, or this state directory has
    never published it and the remote holds rows or moments it does not have."""
    if not valid_install(install):
        raise SyncError(f"bad install name {install!r}: use letters, digits, '.', '_', '-'")
    _check_remote(remote)
    repo = cache_repo(state)
    branch = BRANCH_PREFIX + install
    tracking = TRACKING + branch
    # Chain on whatever this install last published. A missing branch is fine.
    _git(repo, "fetch", "-q", "--", remote, f"+refs/heads/{branch}:{tracking}",
         check=False)
    parent = _git(repo, "rev-parse", "--verify", "-q", tracking, check=False)
    mine = _git(repo, "rev-parse", "--verify", "-q", PUBLISHED + install, check=False)
    rows, moments = dedupe(read_rows(state)), dedupe_moments(read_moments(state))
    if parent and parent != mine and not force:
        if mine:
            raise SyncError(f"{branch} changed on the remote since this machine last "
                            "published it; another machine may be using the install name "
                            f"{install!r}. Pick a unique name, or publish with --force to "
                            "replace it")
        if not _covers(repo, tracking, rows, moments):
            raise SyncError(f"{branch} already exists on the remote and this state directory "
                            "has never published it, and the remote holds rows this machine "
                            f"does not have. Another machine may be using the install name "
                            f"{install!r}. Pick a unique name, or, if this really is that "
                            "machine with a rebuilt state directory, publish with --force "
                            "to replace the remote rows")

    blobs = {}
    for name, items in (("moments.jsonl", moments), ("rows.jsonl", rows)):
        sha = _git(repo, "hash-object", "-w", "--stdin", stdin=_jsonl(items))
        if not _SHA_RE.match(sha):
            raise SyncError(f"could not store {name}")
        blobs[name] = sha
    tree = _git(repo, "mktree",
                stdin="".join(f"100644 blob {sha}\t{name}\n" for name, sha in blobs.items()))
    status = {"branch": branch, "rows": len(rows), "moments": len(moments)}
    if parent and _git(repo, "rev-parse", f"{parent}^{{tree}}") == tree:
        _git(repo, "update-ref", PUBLISHED + install, parent)
        return {**status, "commit": parent, "changed": False}

    env = {"GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", f"usage-ledger {install}"),
           "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "usage-ledger@invalid")}
    env["GIT_COMMITTER_NAME"] = os.environ.get("GIT_COMMITTER_NAME", env["GIT_AUTHOR_NAME"])
    env["GIT_COMMITTER_EMAIL"] = os.environ.get("GIT_COMMITTER_EMAIL", env["GIT_AUTHOR_EMAIL"])
    args = ["commit-tree", tree, "-m", f"usage {install}: {len(rows)} rows, "
                                       f"{len(moments)} moments"]
    if parent:
        args += ["-p", parent]
    commit = _git(repo, *args, env=env)
    try:
        _git(repo, "push", "-q", "--", remote, f"{commit}:refs/heads/{branch}")
    except SyncError as exc:
        if "rejected" in str(exc) or "fetch first" in str(exc):
            raise SyncError(f"{exc} (is another machine publishing as {install!r}?)") from exc
        raise
    _git(repo, "update-ref", tracking, commit)
    _git(repo, "update-ref", PUBLISHED + install, commit)
    return {**status, "commit": commit, "changed": True}


def _covers(repo: Path, ref: str, rows: list[dict], moments: list[dict]) -> bool:
    """Does the local ledger already hold every row and moment id on ``ref``? Then
    publishing over it loses nothing (for example, a state directory restored from a
    backup or rebuilt by re-importing the same sources)."""
    have_rows = {r["row_id"] for r in rows}
    have_moments = {m["moment_id"] for m in moments}
    return ({r["row_id"] for r in dedupe(_show(repo, ref, "rows.jsonl"))} <= have_rows
            and {m["moment_id"] for m in dedupe_moments(_show(repo, ref, "moments.jsonl"))}
            <= have_moments)


def pull(state: Path, remote: str) -> list[str]:
    """Fetch every ``usage/*`` branch from ``remote`` into the cache. Returns the
    install names now available."""
    _check_remote(remote)
    repo = cache_repo(state)
    _git(repo, "fetch", "-q", "--prune", "--", remote,
         f"+refs/heads/{BRANCH_PREFIX}*:{TRACKING}{BRANCH_PREFIX}*")
    return installs(state)


def installs(state: Path) -> list[str]:
    repo = Path(state) / "sync.git"
    if not (repo / "HEAD").exists():
        return []
    out = _git(repo, "for-each-ref", "--format=%(refname)", TRACKING + BRANCH_PREFIX,
               check=False)
    prefix = TRACKING + BRANCH_PREFIX
    return sorted(line[len(prefix):] for line in out.splitlines() if line.startswith(prefix))


def _show(repo: Path, ref: str, name: str) -> list[dict]:
    out = []
    for line in _git(repo, "show", f"{ref}:{name}", check=False).splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def load(state: Path, include_local: bool = True) -> tuple[list[dict], list[dict]]:
    """(rows, moments) from every pulled install plus, by default, the local files.
    Duplicates are left in; every reader dedupes by row_id / moment_id."""
    rows: list[dict] = []
    moments: list[dict] = []
    repo = Path(state) / "sync.git"
    for name in installs(state):
        ref = TRACKING + BRANCH_PREFIX + name
        rows.extend(_show(repo, ref, "rows.jsonl"))
        moments.extend(_show(repo, ref, "moments.jsonl"))
    if include_local:
        rows.extend(read_rows(state))
        moments.extend(read_moments(state))
    return rows, moments
