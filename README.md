# agent-usage-ledger

A small, serverless ledger of AI usage: tokens, cache tokens, minutes and cost for every
agent, subagent, model, provider, job and machine, plus the work moments that spending
paid for. This first piece is the pure core: normalisation, dedupe, cumulative
snapshots, subagent lineage, rollup, prices and reconciliation of balance readings.

## Development

```sh
uv sync
uv run pytest -q
uv run ruff check .
```

## License

MIT. Copyright (c) 2026 Robert Floyd Dugger (RFD IT Services). See [LICENSE](LICENSE).
