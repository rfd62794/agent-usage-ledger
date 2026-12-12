"""Pure adapters from common usage sources to ledger rows.

Each adapter takes already-read content (lines, dicts, CSV text) and returns normalised
rows. None of them touch files or the network, so they are easy to test and reuse.

- :func:`claude_code_rows`: Claude Code transcript JSONL (assistant messages with a
  ``usage`` block; subagent transcripts become ``subagent`` rows under their session).
- :func:`openai_rows`: OpenAI / OpenRouter style response objects with a ``usage`` object,
  including a reported ``usage.cost`` when the provider gives one.
- :func:`csv_rows`: a generic CSV with ledger column names (and a few common aliases).

Token meaning is the same everywhere: ``input_tokens`` are *uncached* input tokens, and
cache reads and writes are counted separately. OpenAI-style ``prompt_tokens`` include
cached tokens, so the adapter subtracts them.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Iterable

from .ledger import as_count, as_money, normalize_row

ADAPTERS = ("claude-code", "openai", "csv")


def read_records(lines) -> Iterable[dict]:
    """Dicts from an iterable of dicts or JSON lines; also accepts one JSON text holding a
    list or a single object. Unreadable lines are skipped."""
    if isinstance(lines, str):
        text = lines.strip()
        if text.startswith("["):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, list):
                yield from (d for d in data if isinstance(d, dict))
                return
        lines = text.splitlines()
        if len(lines) > 1 and lines[0].strip() == "{":     # one pretty-printed object
            lines = [text]
    for item in lines or []:
        if isinstance(item, dict):
            yield item
            continue
        try:
            obj = json.loads(item)
        except (TypeError, ValueError):
            continue
        if isinstance(obj, dict):
            yield obj


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:20]


def _with_defaults(row: dict, defaults: dict) -> dict:
    for k, v in defaults.items():
        if v and not row.get(k):
            row[k] = v
    return row


# ---- Claude Code transcripts ----------------------------------------------------------------

def claude_code_rows(lines, install: str = "", agent: str = "claude-code", job: str = "",
                     cost_basis: str = "") -> list[dict]:
    """Rows from Claude Code transcript lines.

    Claude Code writes one line per content block, so the same message can appear several
    times, and a resumed session copies earlier messages into its new file. The row_id is
    built from ``message.id`` alone (one id per API response, with or without a
    ``requestId`` on that copy), so the ledger's dedupe counts each message once and keeps
    its newest copy, which has the final usage. A line
    with ``isSidechain`` or an ``agentId`` is a subagent: its session is
    ``<session>:agent-<id>`` and its parent is the main session. ``costUSD``, when a
    transcript carries it, is kept as a reported cost; otherwise cost is left unknown
    (``cost_basis`` lets you mark it, for example ``subscription``).
    """
    out = []
    for e in read_records(lines):
        msg = e.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            continue
        model = str(msg.get("model") or "")
        if model.startswith("<"):                 # "<synthetic>" placeholder messages
            continue
        usage = msg["usage"]
        session = str(e.get("sessionId") or "")
        agent_id = str(e.get("agentId") or "")
        sub = bool(e.get("isSidechain")) or bool(agent_id)
        own = f"{session}:agent-{agent_id or 'sidechain'}" if sub and session else session
        msg_id = str(msg.get("id") or "")
        row_id = f"cc:{msg_id}" if msg_id else f"cc:{e.get('uuid') or _digest(e)}"
        cost = as_money(e.get("costUSD"))
        row = normalize_row(_with_defaults({
            "row_id": row_id, "ts": e.get("timestamp"), "source": "claude-code",
            "kind": "subagent" if sub else "session", "session": own,
            "parent": session if sub else "", "provider": "anthropic", "model": model,
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_input_tokens"),
            "cache_write_tokens": usage.get("cache_creation_input_tokens"),
            "calls": 1, "cost": cost,
            "cost_basis": "reported" if cost is not None else (cost_basis or "unknown"),
        }, {"install": install, "agent": agent, "job": job}))
        if row is not None:
            out.append(row)
    return out


# ---- OpenAI / OpenRouter style responses ----------------------------------------------------

def openai_rows(objects, install: str = "", agent: str = "", job: str = "",
                provider: str = "") -> list[dict]:
    """Rows from response objects that carry a ``usage`` object.

    Handles Chat Completions (``prompt_tokens``, ``completion_tokens``,
    ``prompt_tokens_details.cached_tokens``) and Responses (``input_tokens``,
    ``output_tokens``, ``input_tokens_details.cached_tokens``) shapes, including a
    streamed ``response.completed`` event that wraps the response. In both, the prompt
    count *includes* cached tokens (and any reported cache writes), so they are taken
    off to get uncached ``input_tokens``. A usage block in the Anthropic Messages shape
    (``cache_read_input_tokens`` / ``cache_creation_input_tokens``) already excludes them,
    so nothing is taken off there. ``usage.cost`` (as OpenRouter reports it) is kept as a
    reported cost. The time comes from ``created`` or ``created_at`` (epoch seconds or
    ISO) or a ``ts`` / ``timestamp`` field; an object with none is skipped. ``provider``
    names who you pay (for example ``openrouter``) and wins over the object's own upstream
    ``provider`` field.
    """
    out = []
    for obj in read_records(objects):
        if not isinstance(obj.get("usage"), dict) and isinstance(obj.get("response"), dict):
            obj = obj["response"]                 # {"type": "response.completed", ...}
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            continue
        if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage:
            cached = as_count(usage.get("cache_read_input_tokens"))
            written = as_count(usage.get("cache_creation_input_tokens"))
            uncached = as_count(usage.get("input_tokens"))
        else:
            details = (usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
                       or {})
            details = details if isinstance(details, dict) else {}
            cached = as_count(details.get("cached_tokens"))
            written = as_count(details.get("cache_write_tokens")
                               or details.get("cache_creation_tokens"))
            prompt = as_count(usage.get("prompt_tokens", usage.get("input_tokens")))
            uncached = max(0, prompt - cached - written)
        completion = as_count(usage.get("completion_tokens", usage.get("output_tokens")))
        cost = as_money(usage.get("cost"))
        upstream = obj.get("provider")
        rid = str(obj.get("id") or "") or _digest(obj)
        row = normalize_row(_with_defaults({
            "row_id": f"oa:{rid}", "ts": obj.get("created") or obj.get("created_at")
            or obj.get("ts") or obj.get("timestamp"), "source": "openai-usage",
            "kind": "api_call",
            "provider": provider or (upstream if isinstance(upstream, str) else ""),
            "model": obj.get("model"),
            "input_tokens": uncached, "output_tokens": completion,
            "cache_read_tokens": cached, "cache_write_tokens": written, "calls": 1,
            "cost": cost, "cost_basis": "reported" if cost is not None else "unknown",
        }, {"install": install, "agent": agent, "job": job}))
        if row is not None:
            out.append(row)
    return out


# ---- generic CSV ----------------------------------------------------------------------------

_ALIASES = {
    "timestamp": "ts", "time": "ts", "date": "ts", "id": "row_id",
    "tokens_in": "input_tokens", "prompt_tokens": "input_tokens", "input": "input_tokens",
    "tokens_out": "output_tokens", "completion_tokens": "output_tokens",
    "output": "output_tokens", "cache_read": "cache_read_tokens",
    "cache_write": "cache_write_tokens", "cache_creation": "cache_write_tokens",
    "cost_usd": "cost", "usd": "cost", "machine": "install", "host": "install",
}


def csv_rows(text: str, install: str = "", agent: str = "", job: str = "",
             provider: str = "") -> list[dict]:
    """Rows from CSV text whose header uses ledger field names (or the aliases above).
    A line with no ``row_id`` gets one from a hash of its content, so importing the same
    file twice does not double count; a second identical line in the same file gets the
    hash plus ``#2`` (and so on), so two genuinely identical slices are not merged into
    one. Lines with no readable time are skipped."""
    out = []
    seen: dict[str, int] = {}
    for rec in csv.DictReader(io.StringIO(text or "")):
        raw = {}
        for k, v in rec.items():
            if k is None:
                continue
            key = str(k).strip().lower()
            raw[_ALIASES.get(key, key)] = v.strip() if isinstance(v, str) else v
        if not raw.get("row_id"):
            digest = _digest({k: raw[k] for k in sorted(raw)})
            seen[digest] = seen.get(digest, 0) + 1
            raw["row_id"] = f"csv:{digest}" + (f"#{seen[digest]}" if seen[digest] > 1 else "")
        raw.setdefault("source", "csv")
        row = normalize_row(_with_defaults(raw, {"install": install, "agent": agent,
                                                 "job": job, "provider": provider}))
        if row is not None:
            out.append(row)
    return out
