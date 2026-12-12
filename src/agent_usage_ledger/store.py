"""The local ledger: two append-only JSONL files and a small config in a state directory
you choose. Nothing is ever written inside a git working tree.

Layout::

    <state>/rows.jsonl       usage rows, appended
    <state>/moments.jsonl    work moments, appended
    <state>/config.json      {"install": ..., "remote": ...}
    <state>/sync.git/        a private bare git cache used by publish and pull
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

from .ledger import normalize_moment, normalize_row

ENV_HOME = "USAGE_LEDGER_HOME"


class StateDirError(ValueError):
    pass


def default_state_dir() -> Path:
    env = os.environ.get(ENV_HOME)
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "usage-ledger"


def _inside_work_tree(path: Path) -> Path | None:
    for parent in [path, *path.parents]:
        if (parent / ".git").exists():
            return parent
    return None


def open_state(path=None) -> Path:
    """The state directory, created owner-only if missing. Refuses a directory inside a
    git working tree, so usage data can never be committed by accident."""
    state = Path(path).expanduser() if path else default_state_dir()
    state = state.resolve()
    tree = _inside_work_tree(state)
    if tree is not None:
        raise StateDirError(f"state directory {state} is inside the git working tree {tree}; "
                            "choose a directory outside any checkout")
    state.mkdir(parents=True, exist_ok=True)
    _private(state, 0o700)
    return state


def _private(path: Path, mode: int = 0o600) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def read_jsonl(path: Path) -> list[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _append(path: Path, records: list[dict]) -> None:
    """Append records as JSON lines with one ``write`` on an O_APPEND descriptor, so two
    processes recording at once (say, hooks from two agents) do not interleave halves of
    their lines. If the file ends in a torn line (a crash mid-write), a newline is written
    first so the torn line costs only itself, not the next record too."""
    if not records:
        return
    payload = "".join(json.dumps(r, sort_keys=True) + "\n" for r in records).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size:
            with open(path, "rb") as handle:
                handle.seek(size - 1)
                if handle.read(1) != b"\n":
                    payload = b"\n" + payload
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
    _private(path)


def _sig(record: dict) -> str:
    return json.dumps(record, sort_keys=True)


def read_rows(state: Path) -> list[dict]:
    return read_jsonl(state / "rows.jsonl")


def read_moments(state: Path) -> list[dict]:
    return read_jsonl(state / "moments.jsonl")


def record_rows(state: Path, rows, install: str = "") -> dict:
    """Append rows that are new or changed. ``install`` fills rows that name none.
    Returns counts: appended, unchanged (an identical copy is already stored) and
    refused (no row_id, no readable time, or a credential-shaped key)."""
    stored = {_sig(r) for r in (normalize_row(x) for x in read_rows(state)) if r}
    fresh, refused, unchanged = [], 0, 0
    for raw in rows or []:
        if isinstance(raw, dict) and install and not raw.get("install"):
            raw = {**raw, "install": install}
        row = normalize_row(raw)
        if row is None:
            refused += 1
            continue
        sig = _sig(row)
        if sig in stored:
            unchanged += 1
            continue
        stored.add(sig)
        fresh.append(row)
    _append(state / "rows.jsonl", fresh)
    return {"appended": len(fresh), "unchanged": unchanged, "refused": refused}


def record_moments(state: Path, moments, install: str = "") -> dict:
    """Append moments whose moment_id is not stored yet."""
    seen = {m["moment_id"] for m in (normalize_moment(x) for x in read_moments(state)) if m}
    fresh, refused, unchanged = [], 0, 0
    for raw in moments or []:
        if isinstance(raw, dict) and install and not raw.get("install"):
            raw = {**raw, "install": install}
        m = normalize_moment(raw)
        if m is None:
            refused += 1
            continue
        if m["moment_id"] in seen:
            unchanged += 1
            continue
        seen.add(m["moment_id"])
        fresh.append(m)
    _append(state / "moments.jsonl", fresh)
    return {"appended": len(fresh), "unchanged": unchanged, "refused": refused}


def load_config(state: Path) -> dict:
    try:
        data = json.loads((state / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(state: Path, **values) -> dict:
    cfg = load_config(state)
    cfg.update({k: v for k, v in values.items() if v})
    path = state / "config.json"
    path.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _private(path)
    return cfg
