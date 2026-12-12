"""The ``usage-ledger`` command line. A thin layer over the pure core."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import __version__, adapters, gitsync, store
from .ledger import GROUP_KEYS, format_ts, parse_ts, rollup, rollup_table
from .prices import PriceTable
from .reconcile import readings_from_csv, reconcile, reconcile_table

ENV_INSTALL = "USAGE_LEDGER_INSTALL"
ENV_REMOTE = "USAGE_LEDGER_REMOTE"
_SPAN = re.compile(r"^(\d+(?:\.\d+)?)\s*([mhdw])$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


class UsageError(Exception):
    pass


def parse_when(text: str | None, now: datetime | None = None) -> datetime | None:
    """``24h``, ``7d``, ``30m``, ``2w`` (that long ago) or an ISO time."""
    if not text:
        return None
    m = _SPAN.match(text.strip().lower())
    if m:
        now = now or datetime.now(UTC)
        return now - timedelta(**{_UNITS[m.group(2)]: float(m.group(1))})
    dt = parse_ts(text)
    if dt is None:
        raise UsageError(f"cannot read time {text!r}: use 30m, 24h, 7d, 2w or an ISO time")
    return dt


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc}") from exc


def _out(obj, args, text: str) -> None:
    print(json.dumps(obj, indent=2, default=str) if getattr(args, "json", False) else text)


def _counts(label: str, c: dict) -> str:
    return (f"{label}: appended {c['appended']}, already stored {c['unchanged']}, "
            f"refused {c['refused']}")


# ---- commands -------------------------------------------------------------------------------

def cmd_init(args, state: Path, cfg: dict) -> int:
    if not gitsync.valid_install(args.install):
        raise UsageError(f"bad install name {args.install!r}")
    saved = store.save_config(state, install=args.install, remote=args.remote)
    print(f"state directory {state}: install {saved.get('install')}"
          + (f", remote {saved['remote']}" if saved.get("remote") else ""))
    return 0


def cmd_record(args, state: Path, cfg: dict) -> int:
    if args.file:
        rows = list(adapters.read_records(_read(args.file)))
    else:
        rows = [{
            "row_id": args.row_id or f"rec:{uuid.uuid4().hex}",
            "ts": args.ts or format_ts(datetime.now(UTC)), "agent": args.agent,
            "kind": args.kind, "session": args.session, "parent": args.parent,
            "job": args.job, "provider": args.provider, "model": args.model,
            "input_tokens": args.input_tokens, "output_tokens": args.output_tokens,
            "cache_read_tokens": args.cache_read_tokens,
            "cache_write_tokens": args.cache_write_tokens, "calls": args.calls,
            "minutes": args.minutes, "cost": args.cost, "cost_basis": args.cost_basis,
            "measure": "cumulative" if args.cumulative else "delta", "note": args.note,
            "source": "cli"}]
    c = store.record_rows(state, rows, install=cfg.get("install", ""))
    _out(c, args, _counts("rows", c))
    return 1 if c["refused"] and not (c["appended"] or c["unchanged"]) else 0


def cmd_moment(args, state: Path, cfg: dict) -> int:
    c = store.record_moments(state, [{
        "ts": args.ts or format_ts(datetime.now(UTC)), "kind": args.kind,
        "actor": args.actor, "job": args.job, "ref": args.ref, "note": args.note,
        "value": args.value}], install=cfg.get("install", ""))
    _out(c, args, _counts("moments", c))
    return 0 if c["appended"] or c["unchanged"] else 1


def cmd_import(args, state: Path, cfg: dict) -> int:
    text = _read(args.file)
    common = {"install": cfg.get("install", ""), "job": args.job}
    if args.adapter == "claude-code":
        rows = adapters.claude_code_rows(text, agent=args.agent or "claude-code",
                                         cost_basis=args.cost_basis, **common)
    elif args.adapter == "openai":
        rows = adapters.openai_rows(text, agent=args.agent, provider=args.provider, **common)
    else:
        rows = adapters.csv_rows(text, agent=args.agent, provider=args.provider, **common)
    c = store.record_rows(state, rows, install=cfg.get("install", ""))
    _out({"parsed": len(rows), **c}, args,
         f"parsed {len(rows)} usage rows from {args.file}; " + _counts("rows", c))
    return 0 if rows else 1


def _remote(args, cfg: dict) -> str:
    return args.remote or os.environ.get(ENV_REMOTE) or cfg.get("remote", "")


def cmd_publish(args, state: Path, cfg: dict) -> int:
    install = args.install or cfg.get("install", "")
    if not install:
        raise UsageError("no install name: pass --install or run `usage-ledger init`")
    res = gitsync.publish(state, install, _remote(args, cfg), force=args.force)
    _out(res, args, f"{res['branch']}: {res['rows']} rows, {res['moments']} moments, "
         + ("published" if res["changed"] else "unchanged"))
    return 0


def cmd_pull(args, state: Path, cfg: dict) -> int:
    names = gitsync.pull(state, _remote(args, cfg))
    _out(names, args, f"pulled {len(names)} installs: {', '.join(names) or '-'}")
    return 0


def _load(args, state: Path) -> tuple[list[dict], list[dict]]:
    if args.local:
        return store.read_rows(state), store.read_moments(state)
    return gitsync.load(state)


def _prices(args) -> PriceTable | None:
    if not args.prices:
        return None
    try:
        return PriceTable.load(args.prices)
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read price table {args.prices}: {exc}") from exc


def cmd_rollup(args, state: Path, cfg: dict) -> int:
    by = tuple(k.strip() for k in args.by.split(",") if k.strip())
    rows, _ = _load(args, state)
    try:
        groups = rollup(rows, by=by, since=parse_when(args.since), until=parse_when(args.until),
                        prices=_prices(args))
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    _out(groups, args, rollup_table(groups, by))
    return 0


def cmd_reconcile(args, state: Path, cfg: dict) -> int:
    rows, moments = _load(args, state)
    if args.readings:
        readings = readings_from_csv(_read(args.readings))
    else:
        readings = [m for m in moments if str(m.get("kind", "")).lower() == "balance_reading"]
    windows = reconcile(readings, rows, moments, prices=_prices(args), provider=args.provider,
                        cost_basis=args.cost_basis)
    _out(windows, args, reconcile_table(windows))
    return 0


# ---- parser ---------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-dir", default=argparse.SUPPRESS,
                        help=f"ledger state directory (default ${store.ENV_HOME} or "
                             "~/.local/state/usage-ledger)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="print JSON instead of text")

    p = argparse.ArgumentParser(prog="usage-ledger", parents=[common],
                                description="A serverless ledger of AI usage, synced "
                                            "through git.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", parents=[common], help="name this machine and its remote")
    s.add_argument("--install", required=True, help="this machine's name, e.g. machine-a")
    s.add_argument("--remote", default="", help="shared git repo URL or path")

    s = sub.add_parser("record", parents=[common], help="record one usage row (or a JSONL file)")
    s.add_argument("--file", help="JSONL of rows to record ('-' for stdin)")
    s.add_argument("--row-id")
    s.add_argument("--ts", help="ISO time (default now)")
    for name in ("agent", "session", "parent", "job", "provider", "model", "note"):
        s.add_argument(f"--{name}", default="")
    s.add_argument("--kind", default="session", help="session, subagent, api_call, ...")
    for name in ("input-tokens", "output-tokens", "cache-read-tokens", "cache-write-tokens",
                 "calls"):
        s.add_argument(f"--{name}", default=None)
    s.add_argument("--minutes", default=None)
    s.add_argument("--cost", default=None, help="dollars")
    s.add_argument("--cost-basis", default="",
                   help="reported, computed, subscription or unknown")
    s.add_argument("--cumulative", action="store_true",
                   help="the figures are a running total, not this slice's own use")

    s = sub.add_parser("moment", parents=[common], help="record a work moment")
    s.add_argument("--kind", required=True,
                   help="job_start, job_end, test_run, review, merge, pr_open, "
                        "balance_reading, deploy, note, ...")
    s.add_argument("--ts", help="ISO time (default now)")
    for name in ("actor", "job", "ref", "note"):
        s.add_argument(f"--{name}", default="")
    s.add_argument("--value", default=None, help="a number, e.g. a balance reading")

    s = sub.add_parser("import", parents=[common], help="import usage from a source file")
    s.add_argument("adapter", choices=adapters.ADAPTERS)
    s.add_argument("file", help="input file ('-' for stdin)")
    s.add_argument("--agent", default="")
    s.add_argument("--job", default="")
    s.add_argument("--provider", default="", help="who you pay (openai and csv adapters)")
    s.add_argument("--cost-basis", default="",
                   help="claude-code: basis for rows with no reported cost")

    s = sub.add_parser("publish", parents=[common], help="push this machine's ledger branch")
    s.add_argument("--remote", default="")
    s.add_argument("--install", default="")
    s.add_argument("--force", action="store_true",
                   help="publish even if another machine may be using this install "
                        "name; replaces the branch's rows")

    s = sub.add_parser("pull", parents=[common], help="fetch every machine's ledger branch")
    s.add_argument("--remote", default="")

    for name, helptext in (("rollup", "totals grouped by fields"),
                           ("reconcile", "compare balance readings with ledger spend")):
        s = sub.add_parser(name, parents=[common], help=helptext)
        s.add_argument("--prices", help="JSON price table for rows with no cost")
        s.add_argument("--local", action="store_true",
                       help="only this machine's rows, not pulled ones")
        if name == "rollup":
            s.add_argument("--by", default="agent",
                           help=f"comma list of: {', '.join(GROUP_KEYS)}")
            s.add_argument("--since", help="30m, 24h, 7d, 2w or an ISO time")
            s.add_argument("--until", help="same forms as --since")
        else:
            s.add_argument("readings", nargs="?",
                           help="CSV with ts,remaining columns (default: balance_reading "
                                "moments in the ledger)")
            s.add_argument("--provider", default=None)
            s.add_argument("--cost-basis", default=None)
    return p


COMMANDS = {"init": cmd_init, "record": cmd_record, "moment": cmd_moment,
            "import": cmd_import, "publish": cmd_publish, "pull": cmd_pull,
            "rollup": cmd_rollup, "reconcile": cmd_reconcile}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        state = store.open_state(getattr(args, "state_dir", None))
        cfg = store.load_config(state)
        if os.environ.get(ENV_INSTALL):
            cfg["install"] = os.environ[ENV_INSTALL]
        return COMMANDS[args.command](args, state, cfg)
    except (UsageError, store.StateDirError, gitsync.SyncError) as exc:
        print(f"usage-ledger: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
