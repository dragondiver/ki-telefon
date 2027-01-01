"""deploy/push.sh: arguments, and nothing reaches the Pi after a typo.
ssh is a stand-in on the PATH that writes down its arguments."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "push.sh"
# The start line has to be newer than the clock of the Pi, otherwise the script waits 15 s.
STUB = """#!/bin/sh
echo "$*" >> "$LOG"
case "$*" in
  *"date +"*) echo "2026-01-01 10:00:00" ;;
  *"Start "*) echo "2026-01-01 10:00:01" ;;
esac
"""


def run(tmp_path, *args, **env):
    for name, text in (("ssh", STUB), ("sleep", "#!/bin/sh\n")):
        stub = tmp_path / name
        stub.write_text(text)
        stub.chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    clean = {k: v for k, v in os.environ.items() if k not in ("ZIEL", "KLINGELN")}
    result = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=clean | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "LOG": str(log)} | env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, log.read_text()


@pytest.mark.parametrize(
    "args, env, silent",
    [
        (("--ziel", "pi.invalid"), {}, False),
        (("--ziel", "pi.invalid", "--ohne-klingeln"), {}, True),
        (("--ohne-klingeln", "--ziel", "pi.invalid"), {"ZIEL": "wrong.invalid"}, True),
        ((), {"ZIEL": "pi.invalid", "KLINGELN": "0"}, True),
    ],
)
def test_target_and_ringing(tmp_path, args, env, silent):
    result, calls = run(tmp_path, *args, **env)
    assert result.returncode == 0, result.stderr
    assert "systemctl restart kitelefon" in calls
    assert ("KITELEFON_STARTUP_RING=false" in calls) is silent
    assert "pi.invalid" in calls and "wrong.invalid" not in calls


@pytest.mark.parametrize(
    "args", [("--ohneklingeln",), ("--ziel",), ("--ziel", "--ohne-klingeln"), ("x",)]
)
def test_wrong_arguments_stop_before_the_first_ssh(tmp_path, args):
    result, calls = run(tmp_path, *args, ZIEL="pi.invalid")
    assert result.returncode == 2
    assert calls == ""


def test_missing_target_stops_before_the_first_ssh(tmp_path):
    result, calls = run(tmp_path)
    assert result.returncode != 0
    assert "--ziel" in result.stderr
    assert calls == ""
