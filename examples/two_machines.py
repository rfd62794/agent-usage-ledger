"""Two machines record usage, publish to a shared git repo, and a third reads it all.

Run with:  uv run python examples/two_machines.py
Everything happens in a temporary directory; nothing outside it is touched.
"""

import subprocess
import tempfile
from pathlib import Path

from agent_usage_ledger import gitsync, reconcile, reconcile_table, rollup, rollup_table, store


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        shared = tmp / "shared.git"
        subprocess.run(["git", "init", "-q", "--bare", str(shared)], check=True)

        # machine-a: a builder session that spawns a subagent.
        a = store.open_state(tmp / "machine-a")
        store.record_rows(a, [
            {"row_id": "a-1", "ts": "2026-03-02T10:05:00Z", "agent": "builder-1",
             "kind": "session", "session": "s-main", "job": "parser",
             "provider": "vendor", "model": "example-large", "input_tokens": 12000,
             "output_tokens": 3000, "cost": 0.21},
            {"row_id": "a-2", "ts": "2026-03-02T10:20:00Z", "agent": "builder-1",
             "kind": "subagent", "session": "s-sub", "parent": "s-main",
             "provider": "vendor", "model": "example-small", "input_tokens": 40000,
             "output_tokens": 2000, "cost": 0.05},
        ], install="machine-a")
        store.record_moments(a, [
            {"ts": "2026-03-02T10:00:00Z", "kind": "job_start", "job": "parser"},
            {"ts": "2026-03-02T10:50:00Z", "kind": "pr_open", "job": "parser", "ref": "pr-1"},
        ], install="machine-a")

        # machine-b: a reviewer whose tool only reports a running total.
        b = store.open_state(tmp / "machine-b")
        snapshot = {"row_id": "b-review", "agent": "verifier-a", "kind": "session",
                    "job": "parser", "provider": "vendor", "model": "example-large",
                    "measure": "cumulative"}
        store.record_rows(b, [
            {**snapshot, "ts": "2026-03-02T09:50:00Z", "cost": 0.02},
            {**snapshot, "ts": "2026-03-02T10:40:00Z", "cost": 0.16},
            {**snapshot, "ts": "2026-03-02T11:10:00Z", "cost": 0.34},
        ], install="machine-b")

        print(gitsync.publish(a, "machine-a", str(shared)))
        print(gitsync.publish(b, "machine-b", str(shared)))

        # Any machine can now read everyone's ledger.
        reader = store.open_state(tmp / "reader")
        gitsync.pull(reader, str(shared))
        rows, moments = gitsync.load(reader)

        print("\nSpend by job (the subagent counts under its parent's job):")
        print(rollup_table(rollup(rows, by=("job",)), ("job",)))
        print("\nSpend by install and agent:")
        print(rollup_table(rollup(rows, by=("install", "agent")), ("install", "agent")))

        readings = [{"ts": "2026-03-02T10:00:00Z", "kind": "balance_reading", "value": 25.00},
                    {"ts": "2026-03-02T11:00:00Z", "kind": "balance_reading", "value": 24.55}]
        print("\nBalance readings against the ledger:")
        print(reconcile_table(reconcile(readings, rows, moments)))


if __name__ == "__main__":
    main()
