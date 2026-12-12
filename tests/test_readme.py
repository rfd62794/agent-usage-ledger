"""The README's quickstart is run as written, so it cannot drift from the code."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

README = Path(__file__).resolve().parent.parent / "README.md"
BIN = Path(sys.executable).parent


def quickstart() -> str:
    text = README.read_text(encoding="utf-8")
    section = text.split("## 60-second quickstart", 1)[1]
    return re.search(r"```sh\n(.*?)```", section, re.DOTALL).group(1)


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("usage-ledger", path=str(BIN))
                    is None, reason="needs bash and the installed usage-ledger script")
def test_the_quickstart_runs_verbatim_and_shows_the_gap(tmp_path):
    env = {**os.environ, "PATH": f"{BIN}{os.pathsep}{os.environ.get('PATH', '')}",
           "TMPDIR": str(tmp_path)}
    env.pop("USAGE_LEDGER_INSTALL", None)
    env.pop("USAGE_LEDGER_REMOTE", None)
    proc = subprocess.run(["bash", "-e", "-c", quickstart()], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "pulled 2 installs: machine-a, machine-b" in out
    parser = next(line for line in out.splitlines() if line.startswith("parser"))
    assert "$0.35" in parser                      # the subagent counts under its parent's job
    window = out.strip().splitlines()[-1]
    assert "$0.45" in window and "$0.35" in window and "$0.10" in window
