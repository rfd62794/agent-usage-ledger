from datetime import UTC, datetime

import pytest

from agent_usage_ledger.ledger import (
    as_increments,
    dedupe,
    dedupe_moments,
    money,
    normalize_moment,
    normalize_row,
    parse_ts,
    resolve_lineage,
    rollup,
    rollup_table,
)


def row(**kw):
    base = {"row_id": "r1", "ts": "2026-03-02T10:00:00Z", "agent": "alice"}
    return {**base, **kw}


def snap(hour, **kw):
    return row(row_id="series", measure="cumulative", ts=f"2026-03-02T{hour:02d}:00:00Z", **kw)


# ---- normalisation --------------------------------------------------------------------------

def test_row_needs_id_and_readable_time_and_defaults_the_rest():
    assert normalize_row({"ts": "2026-03-02T10:00:00Z"}) is None
    assert normalize_row({"row_id": "x", "ts": "yesterday"}) is None
    assert normalize_row("not a dict") is None
    r = normalize_row({"row_id": "x", "ts": "2026-03-02T10:00:00"})
    assert r["ts"] == "2026-03-02T10:00:00Z"
    assert r["input_tokens"] == 0 and r["cost"] is None and r["cost_basis"] == "unknown"
    assert r["kind"] == "other" and r["measure"] == "delta" and r["minutes"] == 0.0


def test_normalisation_is_idempotent():
    raw = row(cost="0.25", kind="SubAgent", job="sk-" + "Ab1" * 12, session="Ab1" * 12,
              minutes=1.23456, ts="2026-03-02T10:00:00.5+01:00")
    once = normalize_row(raw)
    assert normalize_row(once) == once
    m = normalize_moment({"ts": "2026-03-02T10:00:00Z", "kind": "Merge", "value": "3"})
    assert normalize_moment(m) == m


def test_odd_values_are_tolerated():
    r = normalize_row(row(input_tokens="1,234", output_tokens=-7, cache_read_tokens=True,
                          cache_write_tokens="abc", cost="$0.25", minutes="nan",
                          measure="CUMULATIVE", kind="SubAgent"))
    assert r["input_tokens"] == 1234 and r["output_tokens"] == 0
    assert r["cache_read_tokens"] == 0 and r["cache_write_tokens"] == 0
    assert r["cost"] == 0.25 and r["cost_basis"] == "reported"
    assert r["minutes"] == 0.0 and r["measure"] == "cumulative" and r["kind"] == "subagent"


def test_negative_or_infinite_cost_is_unknown_not_trusted():
    assert normalize_row(row(cost=-1))["cost"] is None
    assert normalize_row(row(cost=float("inf")))["cost"] is None


def test_cost_basis_rules():
    assert normalize_row(row(cost=1, cost_basis="weird"))["cost_basis"] == "unknown"
    assert normalize_row(row(cost=1, cost_basis="subscription"))["cost_basis"] == "subscription"
    assert normalize_row(row(cost_basis="reported"))["cost_basis"] == "unknown"


@pytest.mark.parametrize("value, expected", [
    ("2026-03-02T10:00:00+02:00", datetime(2026, 3, 2, 8, tzinfo=UTC)),
    ("2026-03-02T10:00:00Z", datetime(2026, 3, 2, 10, tzinfo=UTC)),
    (1772445600, datetime(2026, 3, 2, 10, tzinfo=UTC)),
    (1772445600000, datetime(2026, 3, 2, 10, tzinfo=UTC)),
    ("1772445600", datetime(2026, 3, 2, 10, tzinfo=UTC)),
    ("20260302", datetime(2026, 3, 2, tzinfo=UTC)),          # a compact date, not epoch
])
def test_parse_ts_forms(value, expected):
    assert parse_ts(value) == expected


@pytest.mark.parametrize("key", ["api_key", "Authorization", "password", "private_key"])
def test_a_credential_shaped_key_refuses_the_record(key):
    assert normalize_row(row(**{key: "x"})) is None
    assert normalize_moment({"ts": "2026-03-02T10:00:00Z", "kind": "note", key: "x"}) is None


def test_moment_id_defaults_so_the_same_moment_dedupes():
    m = {"ts": "2026-03-02T10:00:00Z", "kind": "merge", "actor": "bob", "ref": "pr-7"}
    assert len(dedupe_moments([m, dict(m), {**m, "ref": "pr-8"}])) == 2
    assert normalize_moment({"kind": "merge"}) is None


# ---- dedupe and cumulative series -----------------------------------------------------------

def test_dedupe_keeps_the_newest_copy_of_a_delta_row():
    rows = [row(input_tokens=10, ts="2026-03-02T10:00:00Z"),
            row(input_tokens=30, ts="2026-03-02T11:00:00Z"),
            row(input_tokens=20, ts="2026-03-02T10:30:00Z")]
    (only,) = dedupe(rows)
    assert only["input_tokens"] == 30


def test_dedupe_tie_goes_to_the_later_input():
    (only,) = dedupe([row(input_tokens=1), row(input_tokens=2)])
    assert only["input_tokens"] == 2


def test_cumulative_snapshots_become_increments():
    incs = as_increments([snap(10, input_tokens=100, cost=1.0),
                          snap(11, input_tokens=150, cost=1.5),
                          snap(12, input_tokens=400, cost=4.0)])
    assert [r["input_tokens"] for r in incs] == [100, 50, 250]
    assert [r["cost"] for r in incs] == [1.0, 0.5, 2.5]
    assert [r["baseline"] for r in incs] == [True, False, False]


def test_a_repeated_snapshot_counts_once():
    incs = as_increments([snap(10, input_tokens=100), snap(10, input_tokens=100),
                          snap(11, input_tokens=100)])
    assert sum(r["input_tokens"] for r in incs) == 100


def test_a_counter_reset_starts_a_new_series():
    incs = as_increments([snap(10, input_tokens=100), snap(11, input_tokens=150),
                          snap(12, input_tokens=40), snap(13, input_tokens=90)])
    assert [r["input_tokens"] for r in incs] == [100, 50, 40, 50]
    assert [r["baseline"] for r in incs] == [True, False, False, False]


def test_a_cost_drop_is_a_reset_even_if_tokens_grew():
    incs = as_increments([snap(10, input_tokens=100, cost=5.0),
                          snap(11, input_tokens=200, cost=1.0)])
    assert [r["cost"] for r in incs] == [5.0, 1.0]
    assert [r["input_tokens"] for r in incs] == [100, 200]


def test_a_missing_cost_in_a_series_is_bridged():
    incs = as_increments([snap(10, input_tokens=1, cost=None), snap(11, input_tokens=2, cost=5.0),
                          snap(12, input_tokens=3, cost=None), snap(13, input_tokens=4, cost=7.0)])
    assert sum(r["cost"] or 0 for r in incs) == 7.0


def test_out_of_order_snapshots_are_sorted_first():
    incs = as_increments([snap(12, input_tokens=300), snap(10, input_tokens=100),
                          snap(11, input_tokens=200)])
    assert [r["input_tokens"] for r in incs] == [100, 100, 100]


# ---- lineage --------------------------------------------------------------------------------

def test_subagents_inherit_job_and_roll_up_to_the_root():
    rows = [row(row_id="a", session="s1", job="parser"),
            row(row_id="b", session="s2", parent="s1", kind="subagent"),
            row(row_id="c", session="s3", parent="s2", kind="subagent"),
            row(row_id="d", session="s4", parent="s2", job="own-job")]
    out = {r["row_id"]: r for r in resolve_lineage(dedupe(rows))}
    assert out["b"]["job"] == "parser" and out["c"]["job"] == "parser"
    assert out["d"]["job"] == "own-job"
    assert {r["root"] for r in out.values()} == {"s1"}


def test_lineage_survives_cycles_and_missing_parents():
    rows = [row(row_id="a", session="s1", parent="s2"),
            row(row_id="b", session="s2", parent="s1"),
            row(row_id="c", session="s9", parent="ghost")]
    out = {r["row_id"]: r for r in resolve_lineage(dedupe(rows))}
    assert out["a"]["job"] == "" and out["c"]["root"] == "ghost"


def test_rollup_by_job_counts_subagent_spend_under_the_parent_job():
    rows = [row(row_id="a", session="s1", job="parser", cost=1.0),
            row(row_id="b", session="s2", parent="s1", cost=2.0)]
    (g,) = rollup(rows, by=("job",))
    assert g["job"] == "parser" and g["cost"] == 3.0


# ---- rollup ---------------------------------------------------------------------------------

def test_rollup_groups_windows_and_splits_by_basis():
    rows = [row(row_id="1", model="m1", cost=1.0, input_tokens=10),
            row(row_id="2", model="m1", cost=2.0, cost_basis="subscription"),
            row(row_id="3", model="m2", input_tokens=5),
            row(row_id="4", model="m1", cost=9.0, ts="2026-03-03T10:00:00Z")]
    until = datetime(2026, 3, 3, tzinfo=UTC)
    groups = rollup(rows, by=("model",), until=until)
    assert [g["model"] for g in groups] == ["m1", "m2"]
    m1, m2 = groups
    assert m1["cost"] == 3.0 and m1["by_basis"] == {"reported": 1.0, "subscription": 2.0}
    assert m2["unpriced"] == 1 and m2["cost"] is None        # unknown, never $0
    since = datetime(2026, 3, 3, tzinfo=UTC)
    assert rollup(rows, by=("model",), since=since)[0]["cost"] == 9.0


def test_rollup_counts_a_running_total_by_its_growth_inside_the_window():
    snaps = [snap(10, cost=50.0), snap(14, cost=52.0)]
    since = datetime(2026, 3, 2, 12, tzinfo=UTC)
    assert rollup(snaps, since=since)[0]["cost"] == 2.0
    assert rollup(snaps)[0]["cost"] == 52.0


def test_rollup_by_several_fields_and_by_day():
    rows = [row(row_id="1", model="m1", cost=1.0),
            row(row_id="2", agent="bob", model="m1", cost=1.0, ts="2026-03-03T23:59:00-05:00")]
    days = {g["day"] for g in rollup(rows, by=("day",))}
    assert days == {"2026-03-02", "2026-03-04"}
    assert len(rollup(rows, by=("agent", "model"))) == 2


def test_rollup_rejects_an_unknown_field():
    with pytest.raises(ValueError):
        rollup([row()], by=("colour",))


def test_rollup_table_renders_totals_and_empty_state():
    rows = [row(row_id="1", cost=1.25, input_tokens=1500),
            row(row_id="2", agent="bob", input_tokens=2_500_000)]
    text = rollup_table(rollup(rows), ("agent",))
    assert "alice" in text and "bob" in text and "TOTAL" in text
    assert "2.5M" in text and "$1.25" in text
    assert rollup_table([], ("agent",)) == "no usage rows in range"


def test_a_group_with_no_cost_reads_as_unknown_not_zero():
    groups = rollup([row(row_id="1", agent="bob", input_tokens=5),
                     row(row_id="2", agent="alice", cost=0.0)])
    by_agent = {g["agent"]: g for g in groups}
    assert by_agent["bob"]["cost"] is None and by_agent["alice"]["cost"] == 0.0
    lines = rollup_table(groups, ("agent",)).splitlines()
    bob = next(line for line in lines if line.startswith("bob"))
    assert "$" not in bob and " - " in bob
    only_unknown = rollup_table(rollup([row(input_tokens=5)]), ("agent",)).splitlines()
    assert only_unknown[-1].split()[-2:] == ["-", "1"]          # TOTAL cost, unpriced


def test_money_formats_small_negative_and_unknown_amounts():
    assert money(0.0042) == "$0.0042" and money(12.5) == "$12.50"
    assert money(-0.25) == "-$0.25" and money(None) == "-"


def test_model_ids_are_not_mangled_by_the_redactor_but_keys_still_are():
    model = "someorg/Mixtral-8x22B-Instruct-v0.1"
    r = normalize_row(row(model=model, provider="Vendor-Cloud", job=model))
    assert r["model"] == model and r["provider"] == "Vendor-Cloud"
    assert r["job"] != model                         # free text keeps the heuristic
    assert normalize_row(row(model="sk-" + "Ab1" * 8))["model"] == "[redacted]"
