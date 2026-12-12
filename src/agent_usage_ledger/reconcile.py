"""Line up balance readings with the ledger.

A prepaid balance or credit pool is often only visible as a number on a screen: "remaining
$X at time T". Given a series of those readings, each pair of consecutive readings is a
window. For each window this reports how much the balance dropped, how much the ledger
says was spent in the same window, the gap between the two, and the burn rate per hour.
A large gap means usage is missing from the ledger (or the ledger counts something the
balance does not pay for).
"""

from __future__ import annotations

import csv
import io

from .ledger import (
    apply_prices,
    as_increments,
    dedupe_moments,
    in_window,
    money,
    normalize_moment,
    parse_ts,
    render_table,
)

_TS_COLUMNS = ("ts", "timestamp", "time", "date")
_VALUE_COLUMNS = ("remaining", "balance", "left", "value", "credit")


def readings_from_csv(text: str, kind: str = "balance_reading") -> list[dict]:
    """Balance readings from CSV text with a time column (ts, timestamp, time or date) and
    an amount column (remaining, balance, left, value or credit). Times without a zone are
    UTC. Unreadable lines are skipped."""
    out = []
    reader = csv.DictReader(io.StringIO(text or ""))
    for rec in reader:
        low = {str(k).strip().lower(): v for k, v in rec.items() if k is not None}
        ts = next((low[c] for c in _TS_COLUMNS if low.get(c)), None)
        value = next((low[c] for c in _VALUE_COLUMNS if low.get(c) not in (None, "")), None)
        m = normalize_moment({"ts": ts, "kind": kind, "value": value,
                              "note": low.get("note", "")})
        if m is not None and m["value"] is not None:
            out.append(m)
    return out


def reconcile(readings, rows=None, moments=None, prices=None, provider: str | None = None,
              cost_basis: str | None = None) -> list[dict]:
    """One window per pair of consecutive readings.

    ``rows`` may be filtered to the account the balance pays for with ``provider`` and/or
    ``cost_basis``. Cumulative series count by their growth; the first point of a series
    has no earlier point to compare with, so it adds nothing here and is counted in
    ``unbaselined`` instead of guessing. A reading higher than the one before it is a
    top-up or reset: that window is reported but not compared.
    """
    reads = [m for m in dedupe_moments(readings or []) if m["value"] is not None]
    work = [m for m in dedupe_moments(moments or []) if m["kind"] != "balance_reading"]
    incs = [r for r in as_increments(rows or [])
            if (provider is None or r["provider"] == provider)
            and (cost_basis is None or r["cost_basis"] == cost_basis)]
    incs = apply_prices(incs, prices)
    windows = []
    for a, b in zip(reads, reads[1:], strict=False):
        t0, t1 = parse_ts(a["ts"]), parse_ts(b["ts"])
        hours = (t1 - t0).total_seconds() / 3600
        drop = round(a["value"] - b["value"], 6)
        w = {"from": a["ts"], "to": b["ts"], "hours": round(hours, 4),
             "balance_from": a["value"], "balance_to": b["value"]}
        inside = [r for r in incs if in_window(parse_ts(r["ts"]), t0, t1)]
        w["moments"] = [{k: m[k] for k in ("ts", "kind", "actor", "job", "ref")}
                        for m in work if in_window(parse_ts(m["ts"]), t0, t1)]
        if drop < 0:
            w.update({"drop": None, "ledger_spend": None, "gap": None, "burn_per_hour": None,
                      "ledger_per_hour": None, "note": "top-up or reset"})
            windows.append(w)
            continue
        counted = [r for r in inside if not r["baseline"] and r["cost"] is not None]
        spend = round(sum(r["cost"] for r in counted), 6)
        w.update({
            "drop": drop,
            "ledger_spend": spend,
            "gap": round(drop - spend, 6),
            "burn_per_hour": round(drop / hours, 4) if hours > 0 else None,
            "ledger_per_hour": round(spend / hours, 4) if hours > 0 else None,
            "unpriced": sum(1 for r in inside if r["cost"] is None),
            "unbaselined": sum(1 for r in inside if r["baseline"] and r["measure"] == "cumulative"),
            "note": "",
        })
        windows.append(w)
    return windows


def reconcile_table(windows: list[dict]) -> str:
    if not windows:
        return "fewer than two balance readings"
    body = []
    for w in windows:
        kinds: dict[str, int] = {}
        for m in w["moments"]:
            kinds[m["kind"]] = kinds.get(m["kind"], 0) + 1
        work = ", ".join(f"{k} {n}" for k, n in sorted(kinds.items())) or "-"
        if w["drop"] is None:
            body.append([w["from"], w["to"], f"{w['hours']:.2f}", "-", "-", "-", "-",
                         w["note"]])
            continue
        flags = []
        if w["unpriced"]:
            flags.append(f"{w['unpriced']} unpriced")
        if w["unbaselined"]:
            flags.append(f"{w['unbaselined']} unbaselined")
        burn = "-" if w["burn_per_hour"] is None else money(w["burn_per_hour"]) + "/h"
        body.append([w["from"], w["to"], f"{w['hours']:.2f}", money(w["drop"]),
                     money(w["ledger_spend"]), money(w["gap"]), burn,
                     "; ".join([work, *flags])])
    return render_table(["from", "to", "hours", "drop", "ledger", "gap", "burn", "work / notes"],
                        body, align="llrrrrrl")
