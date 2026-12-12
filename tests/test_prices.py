import json

import pytest

from agent_usage_ledger.ledger import rollup
from agent_usage_ledger.prices import PriceTable

TABLE = {"models": [
    {"model": "example-large-*", "input_mtok": 3.0, "output_mtok": 15.0,
     "cache_read_mtok": 0.3, "cache_write_mtok": 3.75},
    {"model": "example-large-2", "input_mtok": 5.0, "output_mtok": 25.0},
    {"provider": "vendor-b", "model": "example-large-*", "input_mtok": 1.0, "output_mtok": 1.0},
    {"model": "example-out-only", "output_mtok": 2.0},
    {"model": "broken"},
    "not an entry",
]}


def test_matching_prefers_exact_then_provider_then_longer_globs():
    t = PriceTable.from_dict(TABLE)
    assert t.match("", "example-large-2")["input_mtok"] == 5.0
    assert t.match("", "example-large-1")["input_mtok"] == 3.0
    assert t.match("vendor-b", "example-large-1")["input_mtok"] == 1.0
    assert t.match("", "unknown-model") is None
    assert len(t.entries) == 4


def test_cost_uses_every_token_kind_and_falls_back_for_cache():
    t = PriceTable.from_dict(TABLE)
    r = {"model": "example-large-1", "input_tokens": 1_000_000, "output_tokens": 100_000,
         "cache_read_tokens": 1_000_000, "cache_write_tokens": 0}
    assert t.cost(r) == pytest.approx(3.0 + 1.5 + 0.3)
    r2 = {"model": "example-large-2", "cache_read_tokens": 1_000_000}
    assert t.cost(r2) == pytest.approx(5.0)          # no cache price: input price


def test_tokens_with_no_price_give_unknown_not_zero():
    t = PriceTable.from_dict(TABLE)
    assert t.cost({"model": "example-out-only", "input_tokens": 10}) is None
    assert t.cost({"model": "example-out-only", "output_tokens": 10}) == pytest.approx(2e-5)


def test_use_without_tokens_is_unknown_and_bad_prices_are_ignored():
    t = PriceTable.from_dict(TABLE)
    assert t.cost({"model": "example-large-1", "calls": 1}) is None
    assert t.cost({"model": "example-large-1", "minutes": 12.0}) is None
    assert t.cost({"model": "example-large-1"}) == 0.0          # nothing used, nothing owed
    inf = PriceTable.from_dict({"models": [{"model": "m", "input_mtok": "inf",
                                            "output_mtok": 1.0}]})
    assert inf.cost({"model": "m", "input_tokens": 5}) is None


def test_dict_form_and_loading_from_a_file(tmp_path):
    p = tmp_path / "prices.json"
    p.write_text(json.dumps({"models": {"m": {"input_mtok": 1, "output_mtok": 2}}}))
    assert PriceTable.load(p).match("", "m")["output_mtok"] == 2.0


def test_rollup_prices_only_rows_without_a_reported_cost():
    t = PriceTable.from_dict(TABLE)
    rows = [{"row_id": "a", "ts": "2026-03-02T10:00:00Z", "model": "example-large-1",
             "input_tokens": 1_000_000},
            {"row_id": "b", "ts": "2026-03-02T10:00:00Z", "model": "example-large-1",
             "input_tokens": 1_000_000, "cost": 0.5},
            {"row_id": "c", "ts": "2026-03-02T10:00:00Z", "model": "example-large-1",
             "input_tokens": 1_000_000, "cost_basis": "subscription"},
            {"row_id": "d", "ts": "2026-03-02T10:00:00Z", "model": "nobody-prices-this",
             "input_tokens": 5}]
    (g,) = rollup(rows, by=("agent",), prices=t)
    assert g["cost"] == pytest.approx(6.5)
    assert g["by_basis"] == {"computed": 3.0, "reported": 0.5, "subscription": 3.0}
    assert g["unpriced"] == 1
