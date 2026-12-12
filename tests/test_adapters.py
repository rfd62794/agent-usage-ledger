from pathlib import Path

from agent_usage_ledger.adapters import claude_code_rows, csv_rows, openai_rows
from agent_usage_ledger.ledger import dedupe, rollup

FIX = Path(__file__).parent / "fixtures"


def test_claude_code_transcript_rows_dedupe_and_subagents():
    text = (FIX / "claude_code_session.jsonl").read_text()
    rows = claude_code_rows(text, install="machine-a", job="parser", cost_basis="subscription")
    assert len(rows) == 6                     # duplicate lines kept, synthetic and junk not
    unique = dedupe(rows)
    assert len(unique) == 4                   # msg_1 per block and msg_2 resumed: once each
    by_id = {r["row_id"]: r for r in unique}
    first = by_id["cc:msg_1"]
    assert first["input_tokens"] == 120 and first["cache_write_tokens"] == 2000
    assert first["kind"] == "session" and first["session"] == "sess-main-1"
    assert first["cost"] is None and first["cost_basis"] == "subscription"
    sub = by_id["cc:msg_3"]
    assert sub["kind"] == "subagent" and sub["parent"] == "sess-main-1"
    assert sub["session"] == "sess-main-1:agent-7f3a" and sub["model"] == "example-small-1"
    reported = by_id["cc:msg_4"]
    assert reported["cost"] == 0.0125 and reported["cost_basis"] == "reported"
    assert all(r["install"] == "machine-a" and r["provider"] == "anthropic" for r in unique)


def test_claude_code_subagent_rolls_up_under_the_parent_job_and_root():
    rows = claude_code_rows((FIX / "claude_code_session.jsonl").read_text(), job="parser")
    groups = rollup(rows, by=("root", "kind"))
    assert {g["root"] for g in groups} == {"sess-main-1"}
    (sub,) = [g for g in groups if g["kind"] == "subagent"]
    assert sub["input_tokens"] == 500


def test_claude_code_accepts_dicts_and_skips_lines_without_usage():
    rows = claude_code_rows([{"type": "user", "message": {"content": "hi"}},
                             {"timestamp": "2026-03-02T10:00:00Z", "sessionId": "s",
                              "message": {"model": "m", "usage": {"output_tokens": 3}}}])
    assert len(rows) == 1 and rows[0]["output_tokens"] == 3
    assert rows[0]["row_id"].startswith("cc:")


def test_openai_style_usage_with_reported_cost_and_cache():
    rows = openai_rows((FIX / "openrouter_responses.jsonl").read_text(), provider="openrouter",
                       agent="builder-1")
    by_id = {r["row_id"]: r for r in rows}
    assert set(by_id) == {"oa:gen-0001", "oa:gen-0002", "oa:resp_0003", "oa:resp_0006"}
    a = by_id["oa:gen-0001"]
    assert a["input_tokens"] == 400 and a["cache_read_tokens"] == 600
    assert a["output_tokens"] == 200 and a["cost"] == 0.0042 and a["cost_basis"] == "reported"
    assert a["provider"] == "openrouter" and a["ts"] == "2026-03-02T10:00:00Z"
    assert by_id["oa:gen-0002"]["cost"] == 0.0001
    resp = by_id["oa:resp_0003"]                  # Responses API: time from created_at
    assert resp["ts"] == "2026-03-02T12:30:00Z"
    assert resp["input_tokens"] == 300 and resp["cache_read_tokens"] == 100
    assert resp["cost"] is None and resp["cost_basis"] == "unknown"
    event = by_id["oa:resp_0006"]                 # a streamed response.completed event
    assert event["input_tokens"] == 500 and event["cache_read_tokens"] == 1500
    assert event["output_tokens"] == 50 and event["ts"] == "2026-03-02T13:00:00Z"


def test_token_arithmetic_never_counts_cached_input_twice():
    chat = {"id": "c", "created": 1772445600, "usage": {
        "prompt_tokens": 1000, "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 700, "cache_write_tokens": 200}}}
    anthropic_shape = {"id": "m", "ts": "2026-03-02T10:00:00Z", "usage": {
        "input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 700,
        "cache_creation_input_tokens": 200}}
    for obj in (chat, anthropic_shape):
        (r,) = openai_rows([obj])
        assert (r["input_tokens"], r["cache_read_tokens"], r["cache_write_tokens"]) == (
            100, 700, 200), obj["id"]
    odd = {"id": "o", "created": 1772445600,
           "usage": {"prompt_tokens": 5, "prompt_tokens_details": {"cached_tokens": 9}}}
    assert openai_rows([odd])[0]["input_tokens"] == 0          # bad data clamps, never < 0


def test_openai_upstream_provider_is_used_when_none_is_given():
    rows = openai_rows((FIX / "openrouter_responses.jsonl").read_text())
    assert {r["provider"] for r in rows} == {"UpstreamCo", ""}


def test_openai_accepts_a_json_array_and_a_single_pretty_object():
    arr = '[{"id": "x", "created": 1772445600, "usage": {"prompt_tokens": 1}}]'
    assert len(openai_rows(arr)) == 1
    pretty = '{\n  "id": "y",\n  "created": 1772445600,\n  "usage": {"prompt_tokens": 2}\n}'
    assert openai_rows(pretty)[0]["input_tokens"] == 2


def test_generic_csv_with_aliases_defaults_and_stable_ids():
    text = (FIX / "generic.csv").read_text()
    rows = csv_rows(text, install="machine-b")
    assert len(rows) == 2
    a, b = rows
    assert a["input_tokens"] == 1000 and a["cache_read_tokens"] == 50
    assert a["cost"] == 0.5 and a["minutes"] == 12.5 and a["install"] == "machine-b"
    assert b["output_tokens"] == 0 and b["cost"] is None
    again = csv_rows(text, install="machine-b")
    assert [r["row_id"] for r in again] == [r["row_id"] for r in rows]
    assert len(dedupe(rows + again)) == 2


def test_identical_csv_lines_are_two_slices_but_a_reimport_is_not():
    text = ("ts,model,input_tokens,cost\n"
            "2026-03-02T10:00:00Z,m,100,0.10\n"
            "2026-03-02T10:00:00Z,m,100,0.10\n")
    rows = csv_rows(text)
    assert len(dedupe(rows)) == 2
    assert len(dedupe(rows + csv_rows(text))) == 2


def test_csv_with_a_credential_column_is_refused():
    text = "ts,row_id,api_key\n2026-03-02T10:00:00Z,a,whatever\n"
    assert csv_rows(text) == []
