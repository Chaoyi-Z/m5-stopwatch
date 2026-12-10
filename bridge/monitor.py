"""
Monitors Claude Code processes and reads real token data from JSONL session files.

Token data is read from:
  C:\\Users\\<you>\\.claude\\projects\\<project-slug>\\<sessionId>.jsonl

Each assistant message contains:
  {"type":"assistant","message":{"usage":{
      "input_tokens": N,
      "cache_creation_input_tokens": N,
      "cache_read_input_tokens": N,
      "output_tokens": N
  }}}
"""
import datetime
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import psutil
from pathlib import Path


CLAUDE_NAMES = {"claude", "claude.exe"}
# Folder refresh_token.py runs `claude -p` from; its project slug contains this name.
REFRESH_SLUG = "claude-token-refresh"
# VS Code is intentionally excluded: its background CPU (IntelliSense, extensions,
# language servers) constantly exceeds the 15% threshold and causes false "thinking"
# triggers. Only the Claude Code CLI process itself is a reliable signal.

# Claude Sonnet 4 pricing (per token)
_COST_IN       = 3.00  / 1_000_000
_COST_OUT      = 15.00 / 1_000_000
_COST_CACHE_W  =  3.75 / 1_000_000   # cache write (creation)
_COST_CACHE_R  =  0.30 / 1_000_000   # cache read

_DAILY_TTL = 60.0   # re-scan all today's files every 60 seconds


class ClaudeMonitor:
    def __init__(self):
        self._session_start = time.time()
        # Current-session incremental reader
        self._jsonl_path: Path | None = None
        self._jsonl_pos: int = 0
        self._tok_in    = 0
        self._tok_out   = 0
        self._tok_cw    = 0
        self._tok_cr    = 0
        # Daily totals cache
        self._daily: dict = {"din": 0, "dout": 0, "dcost": 0.0}
        self._daily_ts: float = 0.0
        # Usage limits cache (from claude.ai OAuth)
        self._usage: dict = {}
        self._usage_ts: float = 0.0
        self._usage_retry_at: float = 0.0     # wall-clock: no Claude usage call before this
        self._usage_429_streak: int = 0       # consecutive 429s (drives exponential backoff)
        self._sl_applied_ts: float = 0.0      # last status-line snapshot merged in
        self._sl_checked: float = 0.0
        self._load_shared_usage()             # survive restarts (last values + backoff)
        # Permission/attention notifications (written by notify_hook.py).
        # Start at 0 and rely on the freshness window in pop_notification: a prompt
        # that fired during a restart/reboot still buzzes on reconnect, while stale
        # notifications from a past session don't replay.
        self._notify_file = Path(__file__).resolve().parent / "notify.json"
        self._last_notify_ts: float = 0.0
        # ChatGPT / Codex rate-limit cache
        self._codex_usage: dict = {}
        self._codex_usage_ts: float = 0.0
        # Live ChatGPT limits (read via the app's codex.exe app-server, off-thread)
        self._codex_live: dict = {}
        self._codex_live_next: float = 0.0     # monotonic time of the next live read
        self._codex_live_busy: bool = False

    # ── Status ────────────────────────────────────────────────────────────────

    def get_status(self) -> str:
        """Return 'thinking' | 'waiting' | 'idle'.

        Uses JSONL file content rather than CPU% — Claude's API calls are
        I/O-bound so CPU is near 0 even during active generation.

        Logic:
          Last entry type == 'user'              → Claude hasn't replied yet    → thinking
          Last entry type == 'tool'              → tool result pending response  → thinking
          Last entry == 'assistant' + tool_use   → mid-agent loop               → thinking
          Last entry == 'assistant' + text       → final response written       → waiting
        """
        if not self._find_claude_procs():
            return "idle"

        latest = self._find_latest_jsonl()
        if latest is None:
            return "waiting"

        try:
            mtime_age = time.time() - latest.stat().st_mtime
        except OSError:
            return "waiting"

        if mtime_age > 600:          # 10 min untouched = stale session
            return "idle"

        # Cowork (desktop local-agent-mode): its audit log only ends on a "result"
        # entry when the WHOLE task finishes; between steps the last entry varies, so
        # plain last-entry parsing flaps thinking↔done and spams "Job done". Treat
        # Cowork as still working until a terminal "result" entry appears.
        if "local-agent-mode-sessions" in str(latest):
            return "waiting" if self._cowork_finished(latest) else "thinking"

        state = self._last_entry_state(latest)
        if state == "thinking":
            return "thinking"
        elif state == "done":
            return "waiting"
        else:
            # Tail unparseable — fall back to recency
            return "thinking" if mtime_age < 30 else "waiting"

    def _last_entry_state(self, path: Path) -> str:
        """Read the last substantive JSONL entry; return 'thinking' | 'done' | 'unknown'."""
        try:
            size = path.stat().st_size
            # Read a generous tail: the final assistant message can be tens of KB.
            # Too small a window lands mid-line, fails to parse, and forces the
            # recency fallback — which keeps reporting "thinking" for ~30s after
            # Claude is actually done, delaying the done-chime.
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(max(0, size - 65536))
                tail = f.read()

            for line in reversed(tail.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                t = obj.get("type", "")
                if t == "assistant":
                    msg = obj.get("message", {})
                    content = msg.get("content", [])
                    if isinstance(content, list) and any(
                        c.get("type") == "tool_use" for c in content
                    ):
                        return "thinking"   # tool call in flight, more steps pending
                    return "done"           # text end_turn — all work complete
                if t in ("user", "tool"):
                    return "thinking"       # user query or tool result awaiting response
                # skip: summary, system, thinking-block, etc.

        except OSError:
            pass
        return "unknown"

    def _cowork_finished(self, path: Path) -> bool:
        """True only if the Cowork audit log's last substantive entry is a terminal
        'result' — i.e. the whole task finished. Any assistant/user/tool/system entry
        means it's still mid-task (so we report 'thinking' and don't fire a done push)."""
        try:
            size = path.stat().st_size
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(max(0, size - 65536))
                tail = f.read()
            for line in reversed(tail.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    t = json.loads(line).get("type", "")
                except json.JSONDecodeError:
                    continue
                if t == "result":
                    return True
                if t in ("assistant", "user", "tool", "system"):
                    return False
        except OSError:
            pass
        return False

    # ── Permission / attention notifications ─────────────────────────────────────

    def pop_notification(self):
        """Return a freshly-arrived notification dict {"msg","kind"} once, else None.

        notify.json is written by notify_hook.py (the Claude Code Notification /
        PermissionRequest hooks) whenever Claude needs the user. Each timestamp
        fires at most once. We also require it to be recent (<30s) so a prompt that
        fired during a bridge restart / device reboot still buzzes on reconnect,
        but a leftover from a past session doesn't replay on startup.
        kind is "permission" (awaiting approval → watch Blue = Allow) or "notification".
        """
        try:
            data = json.loads(self._notify_file.read_text(encoding="utf-8"))
            ts = float(data.get("ts", 0.0))
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        if ts <= self._last_notify_ts:
            return None
        self._last_notify_ts = ts                # advance so we don't re-check it
        if time.time() - ts < 30.0:
            return {"msg": str(data.get("msg", "")).strip(),
                    "kind": data.get("kind", "notification")}
        return None

    # ── Current model ───────────────────────────────────────────────────────────

    def get_model(self) -> str:
        """Friendly name of the model used by the most recent assistant message.

        Reads the tail of the latest session JSONL and returns e.g. "Opus 4.8".
        Returns "" if no model can be determined.
        """
        latest = self._find_latest_jsonl()
        if latest is None:
            return ""
        try:
            size = latest.stat().st_size
            with open(latest, "r", encoding="utf-8", errors="replace") as f:
                f.seek(max(0, size - 8192))
                tail = f.read()
            for line in reversed(tail.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "assistant":
                    mid = obj.get("message", {}).get("model", "")
                    if mid:
                        return self._pretty_model(mid)
        except OSError:
            pass
        return ""

    @staticmethod
    def _pretty_model(model_id: str) -> str:
        """'claude-sonnet-4-6-20250929' → 'Sonnet 4.6'. Falls back to the raw id."""
        mid = model_id.lower()
        family = ""
        for fam in ("opus", "sonnet", "haiku", "fable"):
            if fam in mid:
                family = fam.capitalize()
                break
        if not family:
            return model_id
        # First two numeric groups after the family form major.minor.
        nums = re.findall(r"\d+", mid.split(family.lower(), 1)[1])
        if len(nums) >= 2:
            return f"{family} {nums[0]}.{nums[1]}"
        if len(nums) == 1:
            return f"{family} {nums[0]}"
        return family

    # ── Source label ─────────────────────────────────────────────────────────────

    def get_source_label(self) -> str:
        """Human label for whichever session is currently latest — so pushes can say
        which environment finished. e.g. 'Local: Stopwatch' or 'Cowork (desktop)'."""
        latest = self._find_latest_jsonl()
        if latest is None:
            return "Claude Code"
        if "local-agent-mode-sessions" in str(latest):
            return "Cowork (desktop)"
        proj = self._session_project(latest)
        return f"Local: {proj}" if proj else "Local (Claude Code)"

    def _session_project(self, path: Path) -> str:
        """Basename of the session's cwd (its project folder), best-effort."""
        try:
            size = path.stat().st_size
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(max(0, size - 65536))
                tail = f.read()
            m = re.findall(r'"cwd"\s*:\s*"([^"]+)"', tail)
            if m:
                parts = [p for p in re.split(r'[\\/]+', m[-1]) if p]
                if parts:
                    return parts[-1]
        except OSError:
            pass
        slug = path.parent.name           # fallback: last token of the project slug
        return slug.split("-")[-1] if slug else ""

    # ── ChatGPT / Codex status ────────────────────────────────────────────────────

    # WAL mtime is only a cheap "is the app completely quiet" pre-gate (viewing the
    # window rewrites the WALs, so mtime alone is NOT a working signal). The real
    # decision comes from turn CONTENT (thread_items) below.
    _CODEX_WAL_QUIET_S  = 60   # WALs untouched this long => app idle, skip the DB
    _CODEX_ITEM_FRESH_S = 45   # newest turn-content write newer than this => live turn

    def get_codex_status(self) -> str:
        """thinking/idle for ChatGPT's Codex agent.

        The ChatGPT desktop app streams each turn into ~/.codex SQLite DBs. WAL
        *mtime* alone is NOT reliable: merely viewing/clicking the app window
        rewrites state_5 (UI state) and touches the history WAL, which fired false
        "thinking" + notifications with no task running. Instead we use real turn
        CONTENT: a turn is in progress only when the newest thread_items write is
        both fresh AND newer than the last COMPLETED turn (idle viewing never
        inserts thread_items). Falls back to the Codex CLI's rollout task markers.
        (Plain tool-less ChatGPT chats aren't captured anywhere.)"""
        codex = Path.home() / ".codex"
        # 1) ChatGPT desktop app — cheap WAL-quiet pre-gate, then decide from content.
        wal_newest = -1.0
        for name in ("thread_history_1.sqlite-wal", "state_5.sqlite-wal"):
            try:
                wal_newest = max(wal_newest, (codex / name).stat().st_mtime)
            except OSError:
                pass
        if wal_newest > 0 and time.time() - wal_newest < self._CODEX_WAL_QUIET_S:
            newest_item = self._codex_newest_item()     # secs; newest turn-content write
            completed   = self._codex_last_completed()  # secs; last finished turn
            if (newest_item is not None
                    and time.time() - newest_item < self._CODEX_ITEM_FRESH_S
                    and (completed is None or newest_item > completed + 2)):
                return "thinking"
            # else: fresh WAL but no fresh in-progress content = just viewing, or done
        # 2) Codex CLI — rollout task_started / task_complete markers (fallback)
        root = codex / "sessions"
        if root.exists():
            best, best_mt = None, -1.0
            for f in root.glob("**/*.jsonl"):
                try:
                    mt = f.stat().st_mtime
                except OSError:
                    continue
                if mt > best_mt:
                    best, best_mt = f, mt
            if best is not None and time.time() - best_mt < 900:
                try:
                    size = best.stat().st_size
                    with open(best, "r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(max(0, size - 65536))
                        tail = fh.read()
                    for line in reversed(tail.splitlines()):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            o = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if o.get("type") == "event_msg":
                            sub = (o.get("payload") or o.get("msg") or {}).get("type", "")
                            if sub == "task_complete":
                                break
                            if sub == "task_started":
                                return "thinking"
                except OSError:
                    pass
        return "idle"

    def _codex_last_completed(self):
        """Epoch of the most recently completed Codex turn (thread_turns.completed_at),
        or None. Read-only; tolerates the DB being locked by the app."""
        p = Path.home() / ".codex" / "thread_history_1.sqlite"
        try:
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=1)
            try:
                r = con.execute("select max(completed_at) from thread_turns").fetchone()[0]
            finally:
                con.close()
            return float(r) if r is not None else None
        except Exception:
            return None

    def _codex_newest_item(self):
        """Epoch (secs) of the newest thread_items write — created/started/completed.
        thread_items only grows when the app writes real turn content, so this ignores
        idle window viewing (which only rewrites UI/projection state). *_ms columns are
        milliseconds. Read-only; tolerates the DB being locked by the app."""
        p = Path.home() / ".codex" / "thread_history_1.sqlite"
        try:
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=1)
            try:
                r = con.execute(
                    "select max(max(coalesce(created_at_ms,0), "
                    "coalesce(started_at_ms,0), coalesce(completed_at_ms,0))) "
                    "from thread_items").fetchone()[0]
            finally:
                con.close()
            return (float(r) / 1000.0) if r else None
        except Exception:
            return None

    _CODEX_LIVE_TTL = 120.0       # re-read live limits every 2 min
    _CODEX_LIVE_RETRY = 300.0     # back off 5 min after a failed live read
    _CODEX_LIVE_MAX_AGE = 900.0   # trust a live snapshot for up to 15 min

    def get_codex_usage(self) -> dict:
        """ChatGPT/Codex rate limits {sess_pct, sess_reset_min, week_pct, week_reset,
        plan, reached, live, as_of}.

        Primary source is a LIVE read from the ChatGPT app's bundled codex.exe
        (`app-server` -> account/rateLimits/read), refreshed in a background thread so
        callers never block. The rollout logs are only a fallback: they hold the limits
        as of the last LOCAL Codex turn, so usage on the web/phone/other machines never
        shows up there (that's how a stale 78% hid an exhausted weekly limit)."""
        now = time.monotonic()
        if not self._codex_live_busy and now >= self._codex_live_next:
            self._codex_live_busy = True
            threading.Thread(target=self._refresh_codex_live, daemon=True).start()
        live = self._codex_live
        if live and time.time() - live.get("as_of", 0) < self._CODEX_LIVE_MAX_AGE:
            return live
        return self._codex_usage_from_rollout()

    def _refresh_codex_live(self) -> None:
        try:
            snap = self._read_codex_live_limits()
            if snap:
                self._codex_live = snap
                self._codex_live_next = time.monotonic() + self._CODEX_LIVE_TTL
                self._write_shared(gpt=snap, gpt_ts=time.time())
                print(f"[Monitor] ChatGPT live: 5h {snap['sess_pct']}%  "
                      f"week {snap['week_pct']}%" + (f"  ({snap['reached']})" if snap["reached"] else ""))
                return
        except Exception as e:
            print(f"[Monitor] ChatGPT live read failed: {e}")
        finally:
            self._codex_live_busy = False
        self._codex_live_next = time.monotonic() + self._CODEX_LIVE_RETRY

    @staticmethod
    def _codex_exe():
        """The ChatGPT app's bundled codex.exe (newest build), else a `codex` on PATH."""
        base = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
        exes = list(base.glob("*/codex.exe"))
        if exes:
            return str(max(exes, key=lambda p: p.stat().st_mtime))
        return shutil.which("codex")

    def _read_codex_live_limits(self) -> dict:
        """One read-only JSON-RPC exchange with `codex app-server` over stdio:
        initialize -> initialized -> account/rateLimits/read. ~1 s."""
        exe = self._codex_exe()
        if not exe:
            return {}
        p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace",
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        q: queue.Queue = queue.Queue()

        def _reader():
            for line in p.stdout:
                q.put(line)
        threading.Thread(target=_reader, daemon=True).start()

        def send(msg):
            p.stdin.write(json.dumps(msg) + "\n")
            p.stdin.flush()

        def wait(msg_id, timeout=15.0):
            end = time.monotonic() + timeout
            while (left := end - time.monotonic()) > 0:
                try:
                    line = q.get(timeout=left)
                except queue.Empty:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == msg_id:
                    return msg
            return None

        try:
            send({"id": 1, "method": "initialize",
                  "params": {"clientInfo": {"name": "stopwatch_bridge", "version": "1.0"}}})
            if not wait(1):
                return {}
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read"})
            resp = wait(2)
        finally:
            try:
                p.kill()
                p.wait(timeout=3)
            except Exception:
                pass
        rl = ((resp or {}).get("result") or {}).get("rateLimits") or {}
        prim, sec = rl.get("primary") or {}, rl.get("secondary") or {}
        if not (prim or sec):
            return {}
        return {
            "sess_pct": int(round(prim.get("usedPercent") or 0)),
            "sess_reset_min": self._mins_until_ts(prim.get("resetsAt")),
            "week_pct": int(round(sec.get("usedPercent") or 0)),
            "week_reset": self._fmt_reset_ts(sec.get("resetsAt")),
            "plan": rl.get("planType") or "",
            "reached": rl.get("rateLimitReachedType") or "",
            "live": True,
            "as_of": time.time(),
        }

    def _codex_usage_from_rollout(self) -> dict:
        """Fallback: rate_limits from the newest ~/.codex rollout (primary=5h,
        secondary=weekly). Stale by design (last local turn only), so it is flagged
        live=False with its snapshot time, and any window whose reset time has passed
        since the snapshot is shown as 0%. Cached 60s; {} if unavailable."""
        if self._codex_usage and time.monotonic() - self._codex_usage_ts < 60.0:
            return self._codex_usage
        root = Path.home() / ".codex" / "sessions"
        if not root.exists():
            return self._codex_usage
        files = []
        for f in root.glob("**/*.jsonl"):
            try:
                files.append((f.stat().st_mtime, f))
            except OSError:
                pass
        files.sort(reverse=True)
        for _, f in files[:3]:                     # newest few sessions
            try:
                size = f.stat().st_size
                with open(f, "r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(max(0, size - 131072))
                    tail = fh.read()
            except OSError:
                continue
            for line in reversed(tail.splitlines()):
                if "rate_limits" not in line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rl = (o.get("payload") or o.get("msg") or {}).get("rate_limits") or o.get("rate_limits")
                if not rl:
                    continue
                prim = rl.get("primary") or {}
                sec = rl.get("secondary") or {}

                def pct(w):   # a window that reset since the snapshot restarts at 0
                    try:
                        if float(w.get("resets_at")) < time.time():
                            return 0
                    except (TypeError, ValueError):
                        pass
                    return int(round(w.get("used_percent", 0)))
                try:
                    as_of = datetime.datetime.fromisoformat(
                        str(o.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    as_of = 0.0
                self._codex_usage = {
                    "sess_pct": pct(prim),
                    "sess_reset_min": self._mins_until_ts(prim.get("resets_at")),
                    "week_pct": pct(sec),
                    "week_reset": self._fmt_reset_ts(sec.get("resets_at")),
                    "plan": rl.get("plan_type", ""),
                    "reached": rl.get("rate_limit_reached_type") or "",
                    "live": False,
                    "as_of": as_of,
                }
                self._codex_usage_ts = time.monotonic()
                return self._codex_usage
        return self._codex_usage

    @staticmethod
    def _mins_until_ts(ts) -> int:
        try:
            return max(0, int((float(ts) - time.time()) // 60))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _fmt_reset_ts(ts) -> str:
        try:
            dt = datetime.datetime.fromtimestamp(float(ts)).astimezone()
        except (TypeError, ValueError, OSError):
            return ""
        h12 = dt.hour % 12 or 12
        ap = "AM" if dt.hour < 12 else "PM"
        return f"{dt.strftime('%a')} {h12}:{dt.minute:02d}{ap}"

    # ── Session tokens ────────────────────────────────────────────────────────

    def get_tokens(self) -> dict:
        """Current-session token counts from the active JSONL file."""
        self._ingest_new_lines()
        display_in = self._tok_in + self._tok_cw + self._tok_cr
        cost = (self._tok_in  * _COST_IN  +
                self._tok_out * _COST_OUT +
                self._tok_cw  * _COST_CACHE_W +
                self._tok_cr  * _COST_CACHE_R)
        return {"in": display_in, "out": self._tok_out, "cost": cost}

    # ── Daily totals ──────────────────────────────────────────────────────────

    def get_daily(self) -> dict:
        """
        Total tokens across ALL Claude Code sessions today.
        Cached for 60 seconds to avoid re-scanning on every 2-second status tick.
        Returns {"din": N, "dout": N, "dcost": F}
        """
        if time.monotonic() - self._daily_ts < _DAILY_TTL:
            return self._daily

        projects = Path.home() / ".claude" / "projects"
        today = datetime.date.today()
        t_in = t_out = t_cw = t_cr = 0

        if projects.exists():
            for f in projects.glob("**/*.jsonl"):
                try:
                    if datetime.date.fromtimestamp(f.stat().st_mtime) != today:
                        continue
                    with open(f, "r", encoding="utf-8") as fh:
                        for raw in fh:
                            raw = raw.strip()
                            if not raw:
                                continue
                            try:
                                obj = json.loads(raw)
                                if obj.get("type") == "assistant":
                                    u = obj.get("message", {}).get("usage", {})
                                    t_in  += u.get("input_tokens", 0)
                                    t_out += u.get("output_tokens", 0)
                                    t_cw  += u.get("cache_creation_input_tokens", 0)
                                    t_cr  += u.get("cache_read_input_tokens", 0)
                            except (json.JSONDecodeError, KeyError):
                                pass
                except OSError:
                    pass

        dcost = (t_in * _COST_IN + t_out * _COST_OUT +
                 t_cw * _COST_CACHE_W + t_cr * _COST_CACHE_R)
        self._daily = {"din": t_in + t_cw + t_cr, "dout": t_out, "dcost": dcost}
        self._daily_ts = time.monotonic()
        print(f"[Monitor] Daily total: {self._daily['din']+self._daily['dout']:,} tokens  ${dcost:.4f}")
        return self._daily

    # ── Anthropic account usage limits ───────────────────────────────────────

    def get_usage_limits(self) -> dict:
        """
        Fetch rate-limit usage via the Claude Code OAuth token in .credentials.json.
        Returns the last good value on failure. Polled every 5 min on success. On a
        429 it waits as long as the server's Retry-After says (min 5 min): retrying
        every 5 min while the server asked for ~26 kept the lockout going for hours.
        A 401 means the token expired; the ClaudeTokenRefresh task renews it and the
        token is re-read on every call, so it recovers on its own.
        """
        self._apply_statusline_usage()
        if time.monotonic() - self._usage_ts < self._USAGE_POLL_S:
            return self._usage
        if time.time() < self._usage_retry_at:      # still inside a server-requested backoff
            return self._usage

        creds_file = Path.home() / ".claude" / ".credentials.json"
        try:
            with open(creds_file) as f:
                token = json.load(f)["claudeAiOauth"]["accessToken"]
        except (OSError, KeyError, json.JSONDecodeError) as e:
            print(f"[Monitor] Credentials unavailable: {e}")
            return self._usage

        headers = {
            "Authorization":     f"Bearer {token}",
            "anthropic-beta":    "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
            "Content-Type":      "application/json",
        }
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/api/oauth/usage", headers=headers)
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read())
            parsed = self._parse_usage(data)
            if parsed:
                self._usage    = parsed
                self._usage_ts = time.monotonic()
                if self._usage_429_streak:
                    self._usage_429_streak = 0
                    self._write_shared(usage_429_streak=0)
                self._write_usage_cache(parsed)   # share with the desktop widget
                print(f"[Monitor] Usage: session {parsed['session_pct']}%  "
                      f"weekly {parsed['weekly_all_pct']}%  "
                      f"scoped {parsed['weekly_scoped_pct']}%")
                return self._usage
        except urllib.error.HTTPError as e:
            wait = 300.0
            if e.code == 429:
                # repeated 429s double the wait (cap 6 h); never shorter than Retry-After
                self._usage_429_streak += 1
                wait = min(self._USAGE_BACKOFF_MAX, 300.0 * 2 ** self._usage_429_streak)
                ra = e.headers.get("retry-after")
                if ra and ra.strip().isdigit():
                    wait = max(wait, float(ra) + 30.0)
            hint = " (token expired - refresh task will renew it)" if e.code == 401 else ""
            print(f"[Monitor] Usage fetch failed: HTTP {e.code}{hint}; retry in {int(wait)}s")
            self._set_usage_backoff(wait)
            return self._usage
        except Exception as e:
            print(f"[Monitor] Usage fetch failed: {e}")

        self._set_usage_backoff(300.0)
        return self._usage

    def _apply_statusline_usage(self) -> None:
        """Merge the live 5h / weekly numbers that Claude Code passes to its status
        line (captured by statusline_tap.py) into the usage dict. They come from
        Claude Code's normal API responses, so they work even while the usage
        endpoint 429s. The scoped (Fable) bar isn't in that payload, so it keeps the
        last endpoint value. Checked at most every 10 s."""
        now = time.time()
        if now - self._sl_checked < 10:
            return
        self._sl_checked = now
        try:
            d = json.loads(self._SHARED.read_text())
        except Exception:
            return
        sl, sl_ts = d.get("sl_usage") or {}, float(d.get("sl_ts") or 0)
        if not sl or sl_ts <= self._sl_applied_ts or now - sl_ts > 1800:
            return
        # Start from the last saved snapshot too, so bars the status line doesn't
        # carry (Fable / per-model weekly) survive even if memory was never seeded.
        u = {**(d.get("usage") or {}), **self._usage}
        for key, pct_k, at_k, min_k, str_k in (
                ("five_hour", "session_pct", "session_reset_at", "session_reset_min", None),
                ("seven_day", "weekly_all_pct", "weekly_reset_at", None, "weekly_reset_str")):
            w = sl.get(key) or {}
            if w.get("used_percentage") is None:
                continue
            u[pct_k] = int(round(float(w["used_percentage"])))
            if w.get("resets_at"):
                u[at_k] = float(w["resets_at"])
                if min_k:
                    u[min_k] = self._mins_until_ts(w["resets_at"])
                if str_k:
                    u[str_k] = self._fmt_reset_ts(w["resets_at"])
        at = float(u.get("weekly_scoped_reset_at") or 0)
        if at and now > at:
            u["weekly_scoped_pct"] = 0
        self._usage, self._sl_applied_ts = u, sl_ts
        self._write_shared(usage=u, ts=sl_ts, usage_src="statusline")
        print(f"[Monitor] Usage (status line): session {u.get('session_pct')}%  "
              f"weekly {u.get('weekly_all_pct')}%")

    def _set_usage_backoff(self, wait: float) -> None:
        """Persist the retry time so a bridge restart doesn't fire a request inside
        the server's penalty window (which can extend the lockout)."""
        self._usage_retry_at = time.time() + wait
        self._usage_ts = time.monotonic()
        self._write_shared(usage_retry_at=self._usage_retry_at,
                           usage_429_streak=self._usage_429_streak)

    def _load_shared_usage(self) -> None:
        """Seed the last good Claude usage (<12 h old, windows that have since reset
        zeroed) and any pending backoff from usage_state.json, so the watch keeps its
        bars across a bridge restart instead of dropping to 'waiting for data'."""
        try:
            d = json.loads(self._SHARED.read_text())
        except Exception:
            return
        self._usage_retry_at = float(d.get("usage_retry_at") or 0)
        self._usage_429_streak = int(d.get("usage_429_streak") or 0)
        u, ts = dict(d.get("usage") or {}), float(d.get("ts") or 0)
        if not u or time.time() - ts > 12 * 3600:
            return
        if not u.get("session_reset_at") and u.get("session_reset_min"):
            u["session_reset_at"] = ts + 60 * float(u["session_reset_min"])
        for pct_key, at_key in (("session_pct", "session_reset_at"),
                                ("weekly_all_pct", "weekly_reset_at"),
                                ("weekly_scoped_pct", "weekly_scoped_reset_at")):
            at = float(u.get(at_key) or 0)
            if at and time.time() > at:
                u[pct_key] = 0
        self._usage = u

    _USAGE_POLL_S = 900.0     # Claude usage poll interval (it changes slowly; stay under daily caps)
    _USAGE_BACKOFF_MAX = 6 * 3600.0

    _SHARED = Path(__file__).resolve().parent / "usage_state.json"

    def _write_shared(self, **fields) -> None:
        """Merge fields into usage_state.json (atomic replace). Other local readers
        (the desktop widget) display these WITHOUT making their own API calls — a
        second poller was tripping the Claude endpoint's rate limit (429)."""
        try:
            try:
                cur = json.loads(self._SHARED.read_text())
            except Exception:
                cur = {}
            cur.update(fields)
            tmp = self._SHARED.with_suffix(".tmp")
            tmp.write_text(json.dumps(cur))
            os.replace(tmp, self._SHARED)
        except Exception:
            pass

    def _write_usage_cache(self, parsed: dict) -> None:
        self._write_shared(usage=parsed, ts=time.time())

    def _parse_usage(self, data: dict) -> dict:
        """
        Parse the /api/oauth/usage response. Shape:
          {"five_hour":        {"utilization": 3.0, "resets_at": "<iso>"},
           "seven_day":        {"utilization": 8.0, "resets_at": "<iso>"},
           "seven_day_sonnet": {"utilization": 9.0, "resets_at": "<iso>"}, ...}
        """
        five = data.get("five_hour") or {}
        week = data.get("seven_day") or {}
        son  = data.get("seven_day_sonnet") or {}
        if not (five or week):
            print(f"[Monitor] Unknown usage shape — keys: {list(data.keys())}")
            return {}

        # Per-model weekly limit now lives in the `limits` array as kind
        # "weekly_scoped" (seven_day_sonnet is deprecated/None). Its scope names the
        # model — currently "Fable". Surface it dynamically so the label follows the
        # plan's scoped model.
        scoped_pct, scoped_reset, scoped_label, scoped_at = 0, "", "", 0.0
        for lim in (data.get("limits") or []):
            if lim.get("kind") == "weekly_scoped":
                scoped_pct   = int(round(lim.get("percent", 0)))
                scoped_reset = self._fmt_reset(lim.get("resets_at", ""))
                scoped_at    = self._iso_epoch(lim.get("resets_at", ""))
                model        = (lim.get("scope") or {}).get("model") or {}
                scoped_label = model.get("display_name") or "Scoped"
                break

        return {
            "session_pct":       int(round(five.get("utilization", 0))),
            "session_reset_min": self._mins_until(five.get("resets_at", "")),
            "weekly_all_pct":    int(round(week.get("utilization", 0))),
            "weekly_sonnet_pct": int(round(son.get("utilization", 0))),
            "weekly_reset_str":  self._fmt_reset(week.get("resets_at", "")),
            "weekly_scoped_pct":   scoped_pct,
            "weekly_scoped_reset": scoped_reset,
            "weekly_scoped_label": scoped_label,
            "session_reset_at":    self._iso_epoch(five.get("resets_at", "")),
            "weekly_reset_at":     self._iso_epoch(week.get("resets_at", "")),
            "weekly_scoped_reset_at": scoped_at,
        }

    @staticmethod
    def _iso_epoch(iso: str) -> float:
        """Epoch seconds for an ISO8601 timestamp (0.0 if missing/unparseable)."""
        try:
            return datetime.datetime.fromisoformat(iso).timestamp() if iso else 0.0
        except ValueError:
            return 0.0

    @staticmethod
    def _mins_until(iso: str) -> int:
        """Minutes from now until an ISO8601 timestamp (0 if past/unparseable)."""
        if not iso:
            return 0
        try:
            dt = datetime.datetime.fromisoformat(iso)
            now = datetime.datetime.now(datetime.timezone.utc)
            return max(0, int((dt - now).total_seconds() // 60))
        except ValueError:
            return 0

    @staticmethod
    def _fmt_reset(iso: str) -> str:
        """ISO8601 (UTC) → compact local string like 'Sat 6:00PM' ('' if unparseable)."""
        if not iso:
            return ""
        try:
            dt = datetime.datetime.fromisoformat(iso).astimezone()
            hour12 = dt.hour % 12 or 12
            ampm = "AM" if dt.hour < 12 else "PM"
            return f"{dt.strftime('%a')} {hour12}:{dt.minute:02d}{ampm}"
        except ValueError:
            return ""

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _find_claude_procs(self) -> list:
        procs = []
        for p in psutil.process_iter(["name"]):
            try:
                name = (p.info["name"] or "").lower()
                if name in CLAUDE_NAMES:
                    procs.append(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return procs

    def _find_latest_jsonl(self) -> Path | None:
        # Scan both Claude Code sessions AND the Claude desktop app's Cowork
        # ("local-agent-mode") sessions, so the watch tracks whichever is active.
        roots = [
            Path.home() / ".claude" / "projects",
            Path.home() / "AppData" / "Roaming" / "Claude" / "local-agent-mode-sessions",
        ]
        files = []
        for r in roots:
            if r.exists():
                files.extend(r.glob("**/*.jsonl"))
        # Pick the most recently modified, tolerating files that vanish between the
        # glob and the stat (Cowork rotates/deletes its session logs concurrently).
        best, best_mt = None, -1.0
        for f in files:
            # The background token refresh (refresh_token.py) runs `claude -p` from its
            # own folder; those one-line sessions aren't user work — no spinner/push.
            if REFRESH_SLUG in f.parent.name:
                continue
            try:
                mt = f.stat().st_mtime
            except OSError:
                continue
            if mt > best_mt:
                best, best_mt = f, mt
        return best

    def _ingest_new_lines(self):
        latest = self._find_latest_jsonl()
        if latest is None:
            return

        if latest != self._jsonl_path:
            print(f"[Monitor] Reading session: {latest.name}")
            self._jsonl_path = latest
            self._jsonl_pos  = 0
            self._tok_in  = 0
            self._tok_out = 0
            self._tok_cw  = 0
            self._tok_cr  = 0

        try:
            with open(latest, "r", encoding="utf-8") as f:
                f.seek(self._jsonl_pos)
                for raw in f:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if obj.get("type") == "assistant":
                            u = obj.get("message", {}).get("usage", {})
                            self._tok_in  += u.get("input_tokens", 0)
                            self._tok_out += u.get("output_tokens", 0)
                            self._tok_cw  += u.get("cache_creation_input_tokens", 0)
                            self._tok_cr  += u.get("cache_read_input_tokens", 0)
                    except (json.JSONDecodeError, KeyError):
                        pass
                self._jsonl_pos = f.tell()
        except OSError as e:
            print(f"[Monitor] Cannot read JSONL: {e}")
