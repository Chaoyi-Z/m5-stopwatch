"""
Keep the Claude Code OAuth access token fresh for the bridge/widget.

The `claude` CLI refreshes the short-lived access token (in ~/.claude/.credentials.json)
from the stored refresh token, but only when it's actually expired. So this checker
runs frequently (every ~15 min via the ClaudeTokenRefresh task) and invokes a tiny
`claude -p` call ONLY when the token is expired or within a minute of it.

Safeguards (after it once failed every 15 min for a day and buzzed the phone each time):
  * `claude` runs from its own folder (%LOCALAPPDATA%/claude-token-refresh), which the
    bridge ignores, so these calls never show a spinner or send a "Job done" push.
  * If the call doesn't renew the token (e.g. the login itself expired -> 401), it
    backs off for 6 h and records `claude_auth_expired` in usage_state.json so the
    widget can say "run claude /login". A successful renewal clears it.

This uses the official CLI's own refresh; it does not read the refresh token or call
OAuth endpoints directly (it only reads the token's expiry time).
"""
import json
import os
import subprocess
import time
from pathlib import Path

CLAUDE_CMD = r"C:\Users\Owner\AppData\Roaming\npm\claude.cmd"
CREDS = Path.home() / ".claude" / ".credentials.json"
WORKDIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "claude-token-refresh"
STATE = WORKDIR / "state.json"
SHARED = Path(__file__).resolve().parent / "usage_state.json"
FAIL_BACKOFF_S = 6 * 3600


def _expiry() -> float:
    try:
        return json.load(open(CREDS))["claudeAiOauth"]["expiresAt"] / 1000.0
    except Exception:
        return 0.0


def _load(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def _save(p: Path, d: dict) -> None:
    try:
        tmp = p.with_name(p.name + ".rt.tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, p)
    except Exception:
        pass


def _mark_shared(expired_since):
    d = _load(SHARED)
    if expired_since:
        d["claude_auth_expired"] = expired_since
    else:
        d.pop("claude_auth_expired", None)
    _save(SHARED, d)


def main():
    WORKDIR.mkdir(parents=True, exist_ok=True)
    exp, now = _expiry(), time.time()
    st = _load(STATE)
    if exp - now >= 60:                       # token fine
        if st.get("failed_at"):
            _save(STATE, {})
        if _load(SHARED).get("claude_auth_expired"):
            _mark_shared(None)                # clear the widget's warning after a re-login
        return
    if now - float(st.get("failed_at") or 0) < FAIL_BACKOFF_S:
        return                                # failed recently; don't hammer
    try:
        subprocess.run([CLAUDE_CMD, "-p", "ok"], cwd=str(WORKDIR),
                       capture_output=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    if _expiry() - time.time() >= 60:         # renewed
        _save(STATE, {})
        _mark_shared(None)
    else:                                     # login itself expired -> needs /login
        _save(STATE, {"failed_at": time.time()})
        _mark_shared(st.get("failed_at") or time.time())


if __name__ == "__main__":
    main()
