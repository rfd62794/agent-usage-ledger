from agent_usage_ledger.reconcile import readings_from_csv, reconcile, reconcile_table


def read(hour, value):
    return {"ts": f"2026-03-02T{hour:02d}:00:00Z", "kind": "balance_reading", "value": value}


def r(row_id, hour, minute=0, **kw):
    return {"row_id": row_id, "ts": f"2026-03-02T{hour:02d}:{minute:02d}:00Z", **kw}


def test_windows_report_drop_ledger_spend_gap_and_burn():
    readings = [read(10, 100.0), read(12, 80.0), read(13, 75.0)]
    rows = [r("a", 10, 30, cost=6.0, provider="vendor"),
            r("b", 11, 0, cost=4.0, provider="vendor"),
            r("c", 11, 0, cost=50.0, provider="other"),
            r("d", 12, 30, provider="vendor")]
    moments = [{"ts": "2026-03-02T10:15:00Z", "kind": "job_start", "job": "parser"},
               {"ts": "2026-03-02T12:45:00Z", "kind": "merge", "ref": "pr-1"}]
    w1, w2 = reconcile(readings, rows, moments, provider="vendor")
    assert w1["drop"] == 20.0 and w1["ledger_spend"] == 10.0 and w1["gap"] == 10.0
    assert w1["burn_per_hour"] == 10.0 and w1["ledger_per_hour"] == 5.0
    assert [m["kind"] for m in w1["moments"]] == ["job_start"]
    assert w2["drop"] == 5.0 and w2["ledger_spend"] == 0.0 and w2["unpriced"] == 1


def test_a_top_up_window_is_reported_but_not_compared():
    (w,) = reconcile([read(10, 10.0), read(11, 50.0)], [r("a", 10, 30, cost=1.0)])
    assert w["drop"] is None and w["note"] == "top-up or reset"
    assert "top-up" in reconcile_table([w])


def test_cumulative_series_count_by_growth_and_skip_unbaselined_points():
    rows = [r("sess", 9, 50, measure="cumulative", cost=10.0),
            r("sess", 10, 55, measure="cumulative", cost=35.0),
            r("late", 10, 40, measure="cumulative", cost=99.0)]
    (w,) = reconcile([read(10, 300.0), read(11, 270.0)], rows)
    assert w["ledger_spend"] == 25.0 and w["gap"] == 5.0 and w["unbaselined"] == 1


def test_prices_fill_missing_costs_before_comparing():
    from agent_usage_ledger.prices import PriceTable

    table = PriceTable.from_dict({"models": [{"model": "m", "input_mtok": 2.0,
                                              "output_mtok": 2.0}]})
    rows = [r("a", 10, 10, model="m", input_tokens=1_000_000)]
    (w,) = reconcile([read(10, 10.0), read(11, 8.0)], rows, prices=table)
    assert w["ledger_spend"] == 2.0 and w["gap"] == 0.0


def test_readings_csv_accepts_column_aliases_and_skips_junk():
    text = ("Timestamp,Balance,note\n"
            "2026-03-02T10:00:00Z,100,first\n"
            "garbage,50,\n"
            "2026-03-02T11:00:00+01:00,$90.50,\n"
            "2026-03-02T12:00:00Z,,\n")
    reads = readings_from_csv(text)
    assert [m["value"] for m in reads] == [100.0, 90.5]
    assert reads[1]["ts"] == "2026-03-02T10:00:00Z"


def test_fewer_than_two_readings():
    assert reconcile([read(10, 1.0)], []) == []
    assert reconcile_table([]) == "fewer than two balance readings"


def test_table_shows_flags_and_work():
    readings = [read(10, 100.0), read(11, 90.0)]
    rows = [r("a", 10, 5, cost=9.0), r("b", 10, 6)]
    moments = [{"ts": "2026-03-02T10:15:00Z", "kind": "test_run"}]
    text = reconcile_table(reconcile(readings, rows, moments))
    assert "$10.00" in text and "$9.00" in text and "$1.00" in text
    assert "test_run 1" in text and "1 unpriced" in text
