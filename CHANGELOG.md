# Changelog

## 0.1.0 (unreleased)

First version.

- Row and moment schema with forgiving normalisation.
- Dedupe by `row_id`, cumulative snapshots turned into increments (with counter resets),
  subagent lineage that rolls up to the parent session and job.
- Rollup by any tuple of fields over a time window, with a plain-text table.
- Reconcile balance readings against ledger spend: drop, ledger spend, gap and burn rate
  per window.
- Optional user-supplied price table for rows with no reported cost.
- Adapters for Claude Code transcripts, OpenAI / OpenRouter style `usage` objects and CSV.
- Built-in redactor for free-text fields; secret-looking ids are hashed.
- Git sync: one `usage/<install>` branch per machine, merged by `row_id` on read, with a
  publish check that refuses to replace another machine's rows under a reused name.
- `usage-ledger` CLI: `init`, `record`, `moment`, `import`, `publish`, `pull`, `rollup`,
  `reconcile`.
