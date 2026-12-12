# agent-usage-ledger

A small, serverless ledger of AI usage. It records tokens, cache tokens, minutes and cost
for every agent, subagent, model, provider, job and machine you run, and it records *work
moments* (a job started, tests ran, a PR was opened or merged, a balance was read) so you
can line spend up with the work it paid for. Machines share their ledgers through a plain
git repository instead of a database: each machine pushes its own branch, and any machine
can pull them all and roll them up.

## The problem

If you run more than one coding agent, on more than one machine, against more than one
provider, the usage ends up scattered: a transcript folder here, a provider dashboard
there, a prepaid balance you only see as a number on a web page. Questions like "what did
the parser job cost across all agents this week?" or "my balance dropped $12 overnight,
but my logs only explain $7, what's missing?" are hard to answer.

Hosted observability tools answer them well, but they need a server stack. This tool
needs a git repo you already have, and keeps working offline.

## Install

From git for now (Python 3.11 or newer, no runtime dependencies):

```sh
uv tool install git+https://github.com/rfd62794/agent-usage-ledger
# or: pipx install git+https://github.com/rfd62794/agent-usage-ledger
```

This installs the `usage-ledger` command and the `agent_usage_ledger` Python package.

## 60-second quickstart

This runs entirely in a fresh temporary directory, using a local bare repo as the
"shared" remote. In real use the remote is any git URL every machine can push to.

```sh
demo=$(mktemp -d)
git init -q --bare "$demo/shared.git"

# Machine A
export USAGE_LEDGER_HOME="$demo/machine-a"
usage-ledger init --install machine-a --remote "$demo/shared.git"
usage-ledger record --ts 2026-03-02T10:05:00Z --agent builder-1 --kind session --session s1 \
    --job parser --provider vendor --model example-large \
    --input-tokens 12000 --output-tokens 3000 --cost 0.21
usage-ledger record --ts 2026-03-02T10:20:00Z --agent builder-1 --kind subagent --session s2 \
    --parent s1 --provider vendor --model example-small \
    --input-tokens 40000 --output-tokens 2000 --cost 0.05
usage-ledger moment --ts 2026-03-02T10:50:00Z --kind pr_open --job parser --ref pr-1
usage-ledger publish

# Machine B
export USAGE_LEDGER_HOME="$demo/machine-b"
usage-ledger init --install machine-b --remote "$demo/shared.git"
usage-ledger record --ts 2026-03-02T11:30:00Z --agent verifier-a --job parser \
    --provider vendor --model example-large --input-tokens 9000 --output-tokens 800 --cost 0.09
usage-ledger publish

# Anywhere: pull every machine's branch and roll up
usage-ledger pull
usage-ledger rollup --by job                # the subagent counts under its parent's job
usage-ledger rollup --by install,agent,model --since 2026-03-02 --until 2026-03-03

# Check a prepaid balance against the ledger
printf 'ts,remaining\n2026-03-02T09:00:00Z,25.00\n2026-03-02T13:00:00Z,24.55\n' \
    > "$demo/readings.csv"
usage-ledger reconcile "$demo/readings.csv" --provider vendor
```

The balance dropped $0.45 in that window while the ledger explains $0.35, so $0.10 of
usage was not recorded. Each `record` without `--row-id` gets a fresh random id, so
running the same `record` line twice records it twice; pass `--row-id` when a script
may repeat itself. In normal use `--since 24h`, `7d` or `30m` work too, and readings
can also be recorded as moments: `usage-ledger moment --kind balance_reading --value 24.55`.

Importing from real sources:

```sh
usage-ledger import claude-code ~/.claude/projects/<project>/<session>.jsonl --cost-basis subscription
usage-ledger import openai responses.jsonl --provider openrouter --agent builder-1
usage-ledger import csv usage-export.csv
```

There is also a runnable library example: `uv run python examples/two_machines.py`.

## How it works

### Data format

Two kinds of record, both one JSON object per line.

A **row** is a slice of usage:

| Field | Meaning |
|---|---|
| `row_id` | Stable id. Writing the same id again replaces the row (the newest `ts` wins). |
| `ts` | ISO time. No zone means UTC. Epoch seconds and milliseconds are accepted. |
| `install` | The machine that recorded it. |
| `agent`, `kind` | Who, and what kind of use: `session`, `subagent`, `api_call`, or anything else. |
| `session`, `parent` | The agent's session, and the session that spawned it (for subagents). |
| `job` | What the use was for. Subagents with no job inherit their parent's. |
| `provider`, `model` | Who was paid, and which model. |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens` | Counts. `input_tokens` means *uncached* input. |
| `calls`, `minutes` | Optional counts. |
| `cost` | Dollars, or empty when unknown. |
| `cost_basis` | `reported` (the provider said so), `computed` (priced from your table), `subscription` (an API-equivalent estimate of flat-plan use), `unknown`. |
| `measure` | `delta` (this slice's own use, the default) or `cumulative` (a running total). |
| `source`, `note` | Free text. |

A **moment** has `ts`, `kind` (`job_start`, `job_end`, `test_run`, `review`, `merge`,
`pr_open`, `balance_reading`, `deploy`, `note`, or your own), `actor`, `job`, `ref`,
`note` and an optional numeric `value`. Recording the same moment twice is a no-op.

Normalisation is forgiving: `"1,234"` becomes 1234, negative counts become 0, a negative or
non-finite cost becomes unknown, unknown `cost_basis` values become `unknown`. A row with no
id or no readable time is refused, and so is any record carrying a credential-shaped key
such as `api_key` or `authorization`.

### The math

- **Dedupe.** Delta rows keep their newest copy per `row_id`, so re-importing a file or
  rewriting a growing bucket never double counts.
- **Cumulative snapshots.** Some tools only report a running total. Record each reading as
  a `cumulative` row with the same `row_id`; each point counts as its growth since the one
  before, so `--since` counts only recent growth. A total that goes down is a counter
  reset and starts a new series. A point with a missing cost does not break the series.
- **Lineage.** A subagent row with no `job` takes it from the nearest ancestor session
  that has one, and every row gets a `root`: the top session of its tree. Cycles and
  missing parents end the walk safely.
- **Rollup** groups by any tuple of fields (plus `day` and `root`) within `[since, until)`,
  and keeps a split by `cost_basis`, because a billed dollar and a subscription estimate
  are not the same money. Rows with no cost are counted as `unpriced`, never as zero, and
  a group where no row has a cost shows its cost as unknown (`-` in the table, `null` in
  `--json`). The first point of a cumulative series counts with its whole value, so
  totals over all time match the last reading; start recording early if `--since`
  windows matter to you.
- **Reconcile** takes balance readings over time. For each pair of consecutive readings it
  reports the drop, what the ledger says was spent in the same window, the gap, and the
  burn rate per hour, plus the work moments inside the window. A rising balance is
  reported as a top-up and not compared. The first point of a cumulative series has no
  baseline inside a window, so it is counted as `unbaselined` rather than guessed.

### Prices

Pass `--prices prices.json` to `rollup` or `reconcile` to compute a cost for rows that have
none. Nothing is bundled and nothing is fetched. Prices are dollars per million tokens:

```json
{"models": [
  {"provider": "vendor", "model": "example-large-*",
   "input_mtok": 3.0, "output_mtok": 15.0, "cache_read_mtok": 0.3, "cache_write_mtok": 3.75},
  {"model": "example-small", "input_mtok": 0.25, "output_mtok": 1.25}
]}
```

Exact model names beat globs, and longer globs beat shorter ones. A missing cache price
falls back to the input price, which overestimates rather than hides cost. A reported cost
is never replaced. Prices are applied when you read, not stored, so fixing the table
re-prices history.

The field names follow the per-million-token fields used by
[pydantic/genai-prices](https://github.com/pydantic/genai-prices), so its data can be
converted into this format with a short script: take each model's id and its flat
`input_mtok`, `output_mtok`, `cache_read_mtok` and `cache_write_mtok`. Tiered or
conditional prices need a choice on your side (for example, the base tier).

### Adapters

All adapters are pure functions over text you have already read, tested with synthetic
fixtures:

- `claude-code`: Claude Code transcript JSONL. Each assistant message's `usage` block
  becomes a row keyed by its `message.id`, so the same message written several times
  (once per content block, or copied into a resumed session's file) counts once.
  Sidechain or `agentId` lines become `subagent` rows under the main session. `costUSD`
  is kept as a reported cost when a transcript carries it.
- `openai`: response objects with a `usage` object, in Chat Completions or Responses shape
  (including a streamed `response.completed` event), with the `usage.cost` that
  OpenRouter reports and cached-token details. The prompt count includes cached tokens
  there, so they are subtracted to get uncached `input_tokens`. A usage block in the
  Anthropic Messages shape (`cache_read_input_tokens`) is read as is. The time comes from
  `created`, `created_at`, `ts` or `timestamp`.
- `csv`: a header with ledger field names, plus common aliases (`timestamp`, `tokens_in`,
  `cost_usd`, ...). Lines without a `row_id` get a stable hash of their content (with
  `#2`, `#3` for identical lines in the same file), so re-importing a file adds nothing.
  A line whose content changed is a new row, so give exports that get corrected later an
  `id` column.

### Sync

Each machine publishes its ledger to its own branch, `usage/<install>`, in a shared repo.
The branch holds just `rows.jsonl` and `moments.jsonl`. Each machine writes only its own
branch, so there are no merge conflicts. `pull` fetches every `usage/*` branch, and every
reader merges rows by `row_id`.

Publishing replaces the branch's content with this machine's ledger, so `publish` refuses
when another machine may be using the same install name: when the branch moved on the
remote since this state directory last published it, or when this state directory has
never published it and the branch holds rows or moments this machine does not have. A
state directory restored from a backup, or rebuilt by re-importing the same sources,
holds everything and simply carries on. `--force` overrides both checks.

Git work happens in a private bare cache inside the state directory, using plumbing
commands, so your own checkouts are never touched. A commit is made only when the
content changed.

### State and trust model

- State lives in a directory you choose (`--state-dir`, or `USAGE_LEDGER_HOME`, default
  `~/.local/state/usage-ledger`). The tool refuses a state directory inside a git working
  tree, so usage data is never committed by accident. Files are created owner-only.
- A built-in redactor runs on every record before it is stored. Free-text fields (job
  names, notes, refs) get API-key-like strings, bearer tokens, JWTs and private key blocks
  replaced with `[redacted]`, plus any run of 32 or more characters that mixes upper
  case, lower case and digits. Ids that would be redacted (`row_id`, `session`, `parent`)
  are replaced by a stable hash instead, so different sessions stay distinct and parent
  links still match. It is a safety net, not a guarantee, and it has a deliberate blind
  spot: a bare hex or lower-case-only string (a 40-character hex token, an unprefixed
  hex API key) passes, because it looks exactly like the git shas, UUIDs and session ids
  that fill usage data. The other way round, a long mixed-case job name can be redacted
  even though it is harmless. `provider` and `model` only get the explicit shapes, so
  real model ids survive. Keep secrets out of the fields rather than relying on this.
- Commits are authored as `usage-ledger <install>` with a placeholder address unless you
  set `GIT_AUTHOR_*`, so no personal identity reaches the shared repo by default.
- Everyone who can read the shared repo can read every machine's usage. Rows carry counts,
  names and ids, never prompts or responses.
- Nothing is signed or authenticated. The `install` on a row and the branch it sits on
  are whatever the publisher said, and anyone who can push to the shared repo can write
  any branch. Because readers merge by `row_id` across branches (the newest copy wins),
  a pusher can also replace another machine's row by reusing its id. The publish checks
  above catch honest name clashes, not a hostile writer. Use a repo that only machines
  you trust can push to; git history still holds every earlier version.
- There is no network access apart from the git remote you configure.

## Compared with other tools

- **[Langfuse](https://langfuse.com)** and **[Helicone](https://www.helicone.ai)** are full
  LLM observability platforms with tracing, prompt management, evaluations and dashboards.
  Self-hosting them means running several services (for example Postgres and ClickHouse,
  and for Langfuse also Redis and object storage). If you want those features, use them.
  This tool only does usage and cost, and needs nothing but git.
- **[ccusage](https://github.com/ryoppippi/ccusage)** is an excellent reader of Claude
  Code's local transcripts on one machine, with good reports. It could be an input source
  here: its JSON reports can be turned into CSV rows for `usage-ledger import csv`. This
  tool adds the multi-machine, multi-provider and work-moment side.
- **Claude Code's OpenTelemetry export** is a cleaner source than transcripts for headless
  or managed runs, because it emits token and cost metrics directly. A small OTel collector
  step that writes rows in this format would be a good fit.

## Limits and non-goals

- Not a tracing tool: no prompts, responses, spans or latency.
- Not real time: you record, publish and pull when you choose (a cron job works well).
- Costs are only as good as their source. `subscription` figures are estimates.
- Reconcile assumes the balance and the filtered rows describe the same account; choose
  `--provider` or `--cost-basis` to make that true.
- The redactor catches common secret shapes only, and lets bare hex and lower-case
  tokens through (see the trust model).
- Install names must be unique per machine. `publish` catches a clash in the cases
  described under Sync, but two machines that each hold the same rows (say, both imported
  one shared export) cannot be told apart, so pick names with care.
- Published branches grow by one small commit per change. Prune or squash history if that
  ever matters to you.

## Development

```sh
uv sync
uv run pytest -q
uv run ruff check .
```

## License

MIT. Copyright (c) 2026 Robert Floyd Dugger (RFD IT Services). See [LICENSE](LICENSE).
