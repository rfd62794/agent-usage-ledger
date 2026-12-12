"""The pure core: row and moment schema, normalisation, dedupe, cumulative snapshots,
lineage and rollup. No files, no git, no network.

A *row* is one slice of AI usage: who (install, agent, kind, session, parent), what for
(job), with what (provider, model), how much (tokens, minutes, cost) and how sure we are
about the money (cost_basis). A *moment* is something that happened in the work (a job
started, tests ran, a PR merged, a balance was read) so spend can be lined up with it.

Rows are plain dicts. Every function here takes untrusted input and normalises it first.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import UTC, datetime

from .redact import redact_text, safe_id

SCHEMA = 1

#: Common row kinds. Other values are kept as given.
KINDS = ("session", "subagent", "api_call", "job", "other")

#: How a row's cost relates to money.
#: reported: the provider said so. computed: we priced tokens from a price table.
#: subscription: an API-equivalent estimate of flat-plan use. unknown: no figure.
COST_BASES = ("reported", "computed", "subscription", "unknown")

#: Common moment kinds. Other values are kept as given.
MOMENT_KINDS = ("job_start", "job_end", "test_run", "review", "merge", "pr_open",
                "balance_reading", "deploy", "note")

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
TEXT_FIELDS = ("install", "agent", "kind", "job", "provider", "model", "source", "note")
#: Names, not prose: only the explicit secret shapes are redacted here, not the "long
#: mixed-case run" heuristic, which would eat real model ids such as "Org/Model-8x22B-...".
NAME_FIELDS = ("provider", "model")
MOMENT_TEXT_FIELDS = ("install", "actor", "job", "ref", "note")

#: Fields a rollup can group by: every text and id field, plus derived ones.
GROUP_KEYS = (*TEXT_FIELDS, "session", "parent", "cost_basis", "measure", "root", "day")

#: A record with one of these keys is refused outright: it means a caller is about to put
#: a credential in the ledger, and refusing is louder than silently dropping it.
FORBIDDEN_KEYS = frozenset({"api_key", "apikey", "secret", "password", "authorization",
                            "bearer", "access_token", "refresh_token", "private_key"})


# ---- tolerant value parsing -----------------------------------------------------------------

def _number(value) -> float | None:
    """A finite float from ints, floats or strings like "1,234" or " 5 ", else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", "").replace("_", "").lstrip("$")
        if not value:
            return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def as_count(value) -> int:
    """A non-negative int. Missing, negative or unreadable values become 0."""
    n = _number(value)
    return max(0, int(n)) if n is not None else 0


def as_money(value) -> float | None:
    """A cost in dollars, or None when unknown. Negative costs are not trusted: None."""
    n = _number(value)
    return round(n, 8) if n is not None and n >= 0 else None


def parse_ts(value) -> datetime | None:
    """An aware UTC datetime from ISO text (``Z`` or offset; naive means UTC), a
    datetime, or epoch seconds / milliseconds. None when unreadable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, int | float) or (isinstance(value, str)
                                            and value.strip().replace(".", "", 1).isdigit()
                                            and len(value.strip()) != 8):  # 8: YYYYMMDD
        n = float(value)
        if not math.isfinite(n):
            return None
        if n > 1e11:                      # milliseconds
            n /= 1000.0
        try:
            dt = datetime.fromtimestamp(n, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _text(value) -> str:
    return "" if value is None else str(value).strip()


# ---- normalisation --------------------------------------------------------------------------

def normalize_row(raw) -> dict | None:
    """A clean row, or None when it has no row_id, no readable ts, or a credential-shaped
    key. Every other field defaults. Text is redacted and secret-looking ids are hashed."""
    if not isinstance(raw, dict) or FORBIDDEN_KEYS & {str(k).lower() for k in raw}:
        return None
    row_id = _text(raw.get("row_id"))
    ts = parse_ts(raw.get("ts"))
    if not row_id or ts is None:
        return None
    row: dict = {"v": SCHEMA, "row_id": safe_id(row_id), "ts": format_ts(ts)}
    for f in ("session", "parent"):
        row[f] = safe_id(_text(raw.get(f)))
    for f in TEXT_FIELDS:
        row[f] = redact_text(_text(raw.get(f)), opaque=f not in NAME_FIELDS)
    row["kind"] = row["kind"].lower() or "other"
    for f in TOKEN_FIELDS:
        row[f] = as_count(raw.get(f))
    row["calls"] = as_count(raw.get("calls"))
    minutes = _number(raw.get("minutes"))
    row["minutes"] = round(minutes, 4) if minutes is not None and minutes > 0 else 0.0
    row["cost"] = as_money(raw.get("cost"))
    basis = _text(raw.get("cost_basis")).lower()
    if basis not in COST_BASES:
        basis = "reported" if row["cost"] is not None and not basis else "unknown"
    if row["cost"] is None and basis in ("reported", "computed"):
        basis = "unknown"
    row["cost_basis"] = basis
    measure = _text(raw.get("measure")).lower()
    row["measure"] = measure if measure in ("delta", "cumulative") else "delta"
    return row


def normalize_moment(raw) -> dict | None:
    """A clean moment, or None when it has no kind or no readable ts. ``moment_id``
    defaults to one built from its fields, so recording the same moment twice is a no-op."""
    if not isinstance(raw, dict) or FORBIDDEN_KEYS & {str(k).lower() for k in raw}:
        return None
    ts = parse_ts(raw.get("ts"))
    kind = _text(raw.get("kind")).lower()
    if ts is None or not kind:
        return None
    m: dict = {"v": SCHEMA, "ts": format_ts(ts), "kind": redact_text(kind)}
    for f in MOMENT_TEXT_FIELDS:
        m[f] = redact_text(_text(raw.get(f)))
    value = _number(raw.get("value"))
    m["value"] = value
    moment_id = _text(raw.get("moment_id")) or ":".join(
        [m["kind"], m["ts"], m["install"], m["actor"], m["job"], m["ref"]])
    m["moment_id"] = safe_id(moment_id)
    return m


def _key_ts(row: dict) -> datetime:
    return parse_ts(row["ts"])  # type: ignore[return-value]  # normalised rows always parse


# ---- dedupe and cumulative snapshots --------------------------------------------------------

def dedupe(rows) -> list[dict]:
    """Normalised rows with duplicates removed, sorted by time.

    A ``delta`` row (its own use) keeps only its newest copy per row_id, so a source that
    rewrites a bucket with bigger totals, or a file imported twice, counts once. A
    ``cumulative`` row (a running total) keeps one copy per (row_id, ts): those points are
    the series that :func:`as_increments` turns into spend. Ties go to the later input.
    """
    deltas: dict[str, tuple[datetime, int, dict]] = {}
    points: dict[tuple[str, str], dict] = {}
    for i, raw in enumerate(rows or []):
        r = normalize_row(raw)
        if r is None:
            continue
        if r["measure"] == "cumulative":
            points[(r["row_id"], r["ts"])] = r
            continue
        key = (_key_ts(r), i)
        prev = deltas.get(r["row_id"])
        if prev is None or key >= prev[:2]:
            deltas[r["row_id"]] = (key[0], key[1], r)
    out = [entry[2] for entry in deltas.values()] + list(points.values())
    return sorted(out, key=_key_ts)


def _reset(prev: dict, cur: dict, last_cost: float | None) -> bool:
    """Did the running total go down? Then ``cur`` starts a new series (a counter reset or
    a new session reusing the id). Cost decides when both sides carry one; otherwise any
    token count going down does."""
    if last_cost is not None and cur["cost"] is not None:
        return cur["cost"] < last_cost
    return any(cur[f] < prev[f] for f in TOKEN_FIELDS) or cur["calls"] < prev["calls"]


def as_increments(rows) -> list[dict]:
    """Rows that can simply be added up.

    Delta rows pass through (deduped). Each point of a cumulative series becomes its
    growth over the point before. The first point of a series keeps its whole value and is
    marked ``baseline: True``; a point after a reset also keeps its whole value (the counter
    restarted from zero). Tokens are differenced on their own, and cost is differenced
    against the last point that carried a cost, so a point with a missing cost does not
    break the series.
    """
    out: list[dict] = []
    series: dict[str, list[dict]] = defaultdict(list)
    for r in dedupe(rows):
        if r["measure"] == "cumulative":
            series[r["row_id"]].append(r)
        else:
            out.append({**r, "baseline": False})
    for points in series.values():
        points.sort(key=_key_ts)
        prev: dict | None = None
        last_cost: float | None = None
        for p in points:
            inc = {**p, "baseline": prev is None}
            if prev is not None and _reset(prev, p, last_cost):
                last_cost = None
            elif prev is not None:
                for f in (*TOKEN_FIELDS, "calls"):
                    inc[f] = max(0, p[f] - prev[f])
                inc["minutes"] = round(max(0.0, p["minutes"] - prev["minutes"]), 4)
                if p["cost"] is not None and last_cost is not None:
                    inc["cost"] = round(p["cost"] - last_cost, 8)
            out.append(inc)
            prev = p
            if p["cost"] is not None:
                last_cost = p["cost"]
    return sorted(out, key=_key_ts)


def dedupe_moments(moments) -> list[dict]:
    """Normalised moments, one per moment_id (the later input wins), sorted by time."""
    seen: dict[str, dict] = {}
    for raw in moments or []:
        m = normalize_moment(raw)
        if m is not None:
            seen[m["moment_id"]] = m
    return sorted(seen.values(), key=_key_ts)


# ---- lineage --------------------------------------------------------------------------------

def resolve_lineage(rows: list[dict]) -> list[dict]:
    """Copies of the rows where a subagent with no ``job`` takes it from the nearest
    ancestor session that has one, and ``root`` names the top session of its tree.
    Cycles and missing parents end the walk instead of looping."""
    nodes: dict[str, dict] = {}
    for r in rows:
        s = r.get("session") or ""
        if s:
            node = nodes.setdefault(s, {"parent": "", "job": ""})
            for f in ("parent", "job"):
                if not node[f] and r.get(f):
                    node[f] = r[f]

    def ancestors(start: str):
        seen = set()
        cur = start
        while cur and cur not in seen:
            seen.add(cur)
            yield cur
            cur = nodes.get(cur, {}).get("parent", "")

    out = []
    for r in rows:
        c = dict(r)
        chain = list(ancestors(c.get("parent") or ""))
        if not c.get("job"):
            c["job"] = next((nodes[s]["job"] for s in chain if s in nodes and nodes[s]["job"]),
                            "")
        c["root"] = chain[-1] if chain else (c.get("session") or "")
        out.append(c)
    return out


# ---- prices ---------------------------------------------------------------------------------

def apply_prices(rows: list[dict], table) -> list[dict]:
    """Rows where a missing cost is computed from ``table`` (see prices.PriceTable).
    A reported cost is never replaced. A priced row with no basis becomes ``computed``;
    a ``subscription`` row keeps its basis (the figure is an API-equivalent estimate)."""
    if table is None:
        return rows
    out = []
    for r in rows:
        if r.get("cost") is None:
            cost = table.cost(r)
            if cost is not None:
                r = {**r, "cost": cost,
                     "cost_basis": "subscription" if r["cost_basis"] == "subscription"
                     else "computed"}
        out.append(r)
    return out


# ---- rollup ---------------------------------------------------------------------------------

def in_window(dt: datetime, since: datetime | None, until: datetime | None) -> bool:
    return (since is None or dt >= since) and (until is None or dt < until)


def rollup(rows, by=("agent",), since: datetime | None = None,
           until: datetime | None = None, prices=None) -> list[dict]:
    """Totals per group of ``by`` fields over ``[since, until)``, biggest cost first.

    Rows are deduped, cumulative series turned into increments, lineage resolved and
    (optionally) priced before grouping. Each group carries rows, calls, the four token
    counts, minutes, cost, ``unpriced`` (rows with no cost, which add nothing to it) and
    a ``by_basis`` split, because a billed dollar and a subscription estimate are not the
    same money. ``cost`` is None, not 0, when no row in the group has a cost.
    """
    by = tuple(by)
    for key in by:
        if key not in GROUP_KEYS:
            raise ValueError(f"unknown rollup field {key!r}; use one of {', '.join(GROUP_KEYS)}")
    rows = apply_prices(resolve_lineage(as_increments(rows)), prices)
    groups: dict[tuple, dict] = {}
    for r in rows:
        dt = _key_ts(r)
        if not in_window(dt, since, until):
            continue
        r = {**r, "day": dt.date().isoformat()}
        key = tuple(r.get(k) or "" for k in by)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {**dict(zip(by, key, strict=True)), "rows": 0, "calls": 0,
                               **dict.fromkeys(TOKEN_FIELDS, 0), "minutes": 0.0,
                               "cost": 0.0, "priced": 0, "unpriced": 0,
                               "by_basis": defaultdict(float)}
        g["rows"] += 1
        g["calls"] += r["calls"]
        for f in TOKEN_FIELDS:
            g[f] += r[f]
        g["minutes"] += r["minutes"]
        if r["cost"] is None:
            g["unpriced"] += 1
        else:
            g["priced"] += 1
            g["cost"] += r["cost"]
            g["by_basis"][r["cost_basis"]] += r["cost"]
    out = []
    for g in groups.values():
        g["cost"] = round(g["cost"], 6) if g.pop("priced") else None
        g["minutes"] = round(g["minutes"], 2)
        g["by_basis"] = {k: round(v, 6) for k, v in sorted(g["by_basis"].items())}
        out.append(g)
    out.sort(key=lambda g: (-(g["cost"] or 0.0), -sum(g[f] for f in TOKEN_FIELDS)))
    return out


# ---- plain-text tables ----------------------------------------------------------------------

def human(n: float) -> str:
    """1234 -> 1.2K, 3400000 -> 3.4M."""
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.1f}K"
    return str(int(n))


def money(x: float | None) -> str:
    """Dollars, or ``-`` when unknown. Amounts under $1 that cents would round get four
    decimals, so small costs do not read as zero."""
    if x is None:
        return "-"
    if x < 0:
        return "-" + money(-x)
    return f"${x:.2f}" if abs(x) >= 1 or round(x, 2) == round(x, 6) else f"${x:.4f}"


def render_table(headers: list[str], rows: list[list[str]], align: str = "") -> str:
    """A fixed-width table. ``align`` has one letter per column, ``l`` or ``r``;
    missing letters mean right-aligned, except the first column, which is left."""
    align = (align or "l").ljust(len(headers), "r")
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(c)) for w, c in zip(widths, row, strict=True)]

    def line(cells):
        parts = [c.ljust(w) if a == "l" else c.rjust(w)
                 for c, w, a in zip(cells, widths, align, strict=True)]
        return "  ".join(parts).rstrip()

    rule = "  ".join("-" * w for w in widths)
    return "\n".join([line(headers), rule, *(line(r) for r in rows)])


def rollup_table(groups: list[dict], by) -> str:
    if not groups:
        return "no usage rows in range"
    headers = [*by, "rows", "input", "output", "cache r", "cache w", "min", "cost", "unpriced",
               "basis"]
    body = []
    for g in groups:
        basis = ", ".join(f"{k} {money(v)}" for k, v in g["by_basis"].items()) or "-"
        body.append([*(str(g.get(k) or "-") for k in by), str(g["rows"]),
                     human(g["input_tokens"]), human(g["output_tokens"]),
                     human(g["cache_read_tokens"]), human(g["cache_write_tokens"]),
                     f"{g['minutes']:.0f}", money(g["cost"]), str(g["unpriced"]), basis])
    costs = [g["cost"] for g in groups if g["cost"] is not None]
    body.append(["TOTAL", *([""] * (len(by) - 1)), str(sum(g["rows"] for g in groups)),
                 *(human(sum(g[f] for g in groups)) for f in TOKEN_FIELDS),
                 f"{sum(g['minutes'] for g in groups):.0f}",
                 money(sum(costs)) if costs else "-",
                 str(sum(g["unpriced"] for g in groups)), ""])
    return render_table(headers, body, align="l" * len(by) + "r" * 8 + "l")
