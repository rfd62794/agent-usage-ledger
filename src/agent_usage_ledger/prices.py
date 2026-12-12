"""An optional, user-supplied price table, used to compute a cost where a provider
reported none. Nothing is bundled and nothing is fetched: you bring the prices.

Format (JSON), prices in dollars per million tokens::

    {
      "models": [
        {"provider": "anthropic", "model": "example-large-*",
         "input_mtok": 3.0, "output_mtok": 15.0,
         "cache_read_mtok": 0.3, "cache_write_mtok": 3.75},
        {"model": "example-small", "input_mtok": 0.25, "output_mtok": 1.25}
      ]
    }

``provider`` is optional. ``model`` is an exact name or a glob (``*`` and ``?``). An exact
match wins over a glob, and a longer glob wins over a shorter one. A missing cache price
falls back to the input price, which overestimates rather than hides cost.
"""

from __future__ import annotations

import fnmatch
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

PRICE_FIELDS = {"input_tokens": "input_mtok", "output_tokens": "output_mtok",
                "cache_read_tokens": "cache_read_mtok", "cache_write_tokens": "cache_write_mtok"}


def _price(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out >= 0 else None


@dataclass
class PriceTable:
    entries: list[dict] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data) -> PriceTable:
        models = data.get("models") if isinstance(data, dict) else None
        if isinstance(models, dict):          # {"model-name": {...}} is accepted too
            models = [{"model": k, **v} for k, v in models.items() if isinstance(v, dict)]
        entries = []
        for e in models or []:
            if not isinstance(e, dict) or not str(e.get("model") or "").strip():
                continue
            prices = {f: _price(e.get(f)) for f in PRICE_FIELDS.values()}
            if prices["input_mtok"] is None and prices["output_mtok"] is None:
                continue
            entries.append({"model": str(e["model"]).strip(),
                            "provider": str(e.get("provider") or "").strip(), **prices})
        return cls(entries)

    @classmethod
    def load(cls, path) -> PriceTable:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def match(self, provider: str, model: str) -> dict | None:
        if not model:
            return None
        best, best_rank = None, None
        for e in self.entries:
            if e["provider"] and e["provider"] != provider:
                continue
            pattern = e["model"]
            if pattern == model:
                rank = (2, len(pattern), bool(e["provider"]))
            elif any(c in pattern for c in "*?[") and fnmatch.fnmatchcase(model, pattern):
                rank = (1, len(pattern), bool(e["provider"]))
            else:
                continue
            if best_rank is None or rank > best_rank:
                best, best_rank = e, rank
        return best

    def cost(self, row: dict) -> float | None:
        """Dollars for ``row``'s tokens, or None when no entry matches its model or the
        row records use with no tokens (calls or minutes only), which a token price
        cannot measure: unknown, not $0."""
        e = self.match(str(row.get("provider") or ""), str(row.get("model") or ""))
        if e is None:
            return None
        if not any(row.get(f) for f in PRICE_FIELDS) and (row.get("calls")
                                                            or row.get("minutes")):
            return None
        total = 0.0
        for count_field, price_field in PRICE_FIELDS.items():
            n = row.get(count_field) or 0
            if not n:
                continue
            price = e[price_field]
            if price is None:
                price = e["input_mtok"] if price_field != "output_mtok" else None
            if price is None:
                return None              # tokens we cannot price: say unknown, not zero
            total += n * price / 1_000_000
        return round(total, 8)
