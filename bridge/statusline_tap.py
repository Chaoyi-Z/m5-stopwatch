"""
Claude Code statusLine wrapper.

Claude Code hands its status-line command a JSON payload on stdin that includes
rate_limits.five_hour / seven_day {used_percentage, resets_at (epoch s)}, taken from
its normal API responses. This tap saves those numbers into usage_state.json for the
bridge (no call to the rate-limited /api/oauth/usage endpoint), logs that it fired,
then runs the previously configured status-line command (Orca's) with the identical
stdin and passes its output through unchanged.

The original command is kept in statusline_tap.json {"delegate": "..."} so this can
be reverted by putting that command back into ~/.claude/settings.json statusLine.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "usage_state.json"
LOG = HERE / "statusline_tap.log"
CONF = HERE / "statusline_tap.json"


def merge_state(**fields):
    try:
        try:
            cur = json.loads(STATE.read_text())
        except Exception:
            cur = {}
        cur.update(fields)
        tmp = STATE.with_name("usage_state.sl.tmp")
        tmp.write_text(json.dumps(cur))
        os.replace(tmp, STATE)
    except Exception:
        pass


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        if LOG.stat().st_size > 200_000:
            lines = LOG.read_text(encoding="utf-8").splitlines()[-500:]
            LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def main():
    raw = sys.stdin.buffer.read()
    found = "no"
    try:
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        rl = payload.get("rate_limits") or {}
        windows = {k: rl[k] for k in ("five_hour", "seven_day") if isinstance(rl.get(k), dict)}
        if windows:
            found = "yes"
            merge_state(sl_usage=windows, sl_ts=time.time())
    except Exception:
        found = "unparsed"
    log(f"fired rate_limits={found}")

    out = b""
    try:
        cmd = json.loads(CONF.read_text()).get("delegate")
        if cmd:
            out = subprocess.run(cmd, input=raw, capture_output=True, shell=True, timeout=5,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        pass
    sys.stdout.buffer.write(out or b"")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
