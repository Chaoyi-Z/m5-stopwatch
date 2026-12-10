"""
AI Usage — a small always-on-top Windows desktop widget that shows Claude Code
and ChatGPT/Codex usage limits (and live working status), mirroring the watch's
page 2. Reuses the bridge's ClaudeMonitor so it needs no extra data plumbing and
works even when the bridge isn't running.

Run:  pythonw usage_widget.py      (no console)
  or:  python  usage_widget.py      (with console / logs)
Drag the header to move it; click the x to close. Position is remembered.
"""
import os
import sys
import json
import time
import threading
import tkinter as tk
from pathlib import Path

try:
    import pystray
    from PIL import Image, ImageDraw
    _HAS_TRAY = True
except Exception:
    _HAS_TRAY = False

# Import the bridge's monitor (same folder).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from monitor import ClaudeMonitor  # noqa: E402

# ── Palette (matches the firmware usage screen) ───────────────────────────────
BG        = "#0E0E14"
CARD      = "#15151F"
BAR_BG    = "#1E1E2E"
TXT       = "#E6E6F0"
DIM       = "#8A8AA0"
FAINT     = "#5A5A72"
NEAR_LIMIT = "#FF4646"          # bar flips red at >=90%

CLAUDE_NAME  = "#00B4FF"
CLAUDE_5H    = "#0096FF"
CLAUDE_WEEK  = "#AF78FF"
CLAUDE_FABLE = "#2FD4C4"          # model-scoped weekly (e.g. Fable)
GPT_NAME    = "#FF5A46"
GPT_5H      = "#FF5A46"
GPT_WEEK    = "#FFA528"

DOT_IDLE    = "#3CC85A"
DOT_THINK   = "#FFC83C"
DOT_WAIT    = "#3CC85A"
DOT_OFF     = "#555566"

W, H = 340, 276
POS_FILE = Path(__file__).resolve().parent / ".usage_widget_pos"

def _tray_image():
    """Tray icon — reuse the shortcut's .ico so the tray matches the desktop icon.
    Falls back to a simple drawn 3-bar glyph if the .ico can't be loaded."""
    try:
        ico = Path(__file__).resolve().parent / "usage_widget.ico"
        return Image.open(ico).convert("RGBA").resize((64, 64), Image.LANCZOS)
    except Exception:
        img = Image.new("RGBA", (64, 64), (14, 14, 20, 255))
        d = ImageDraw.Draw(img)
        d.rectangle([14, 34, 24, 52], fill=(0, 150, 255, 255))    # blue
        d.rectangle([28, 22, 38, 52], fill=(175, 120, 255, 255))  # violet
        d.rectangle([42, 30, 52, 52], fill=(255, 90, 70, 255))    # red
        return img


mon = ClaudeMonitor()

USAGE_STATE = Path(__file__).resolve().parent / "usage_state.json"


CLAUDE_FRESH_S = 1200       # bridge polls every 15 min; older than this = "as of"
CLAUDE_KEEP_S = 7 * 86400   # hard cap; normally kept until the weekly window resets


def _read_claude_usage():
    """Claude usage from the bridge's shared file — the bridge is the ONLY process
    that calls the rate-limited Anthropic API. If the bridge is backing off (429),
    keep the last-known numbers (usage only rises until a reset) but mark them with
    _as_of/_stale, and zero any window whose reset time has passed since then."""
    try:
        d = json.loads(USAGE_STATE.read_text())
        ts = float(d.get("ts", 0))
        age = time.time() - ts
        u = dict(d.get("usage") or {})
        expired = {"_auth_expired": True} if d.get("claude_auth_expired") else {}
        # A last-known weekly % stays meaningful (a lower bound) until the weekly
        # window resets, so keep the snapshot until then rather than a fixed 12 h.
        weekly_at = float(u.get("weekly_reset_at") or 0)
        if not u or age > CLAUDE_KEEP_S or (weekly_at and time.time() > weekly_at and age > 12 * 3600):
            return expired
        now = time.time()
        if not u.get("session_reset_at") and u.get("session_reset_min"):
            u["session_reset_at"] = ts + 60 * float(u["session_reset_min"])   # older snapshots
        for pct_key, at_key in (("session_pct", "session_reset_at"),
                                ("weekly_all_pct", "weekly_reset_at"),
                                ("weekly_scoped_pct", "weekly_scoped_reset_at")):
            at = float(u.get(at_key) or 0)
            if at and now > at:
                u[pct_key] = 0
        u["_as_of"], u["_stale"] = ts, age > CLAUDE_FRESH_S
        u.update(expired)
        return u
    except Exception:
        pass
    return {}


def _read_gpt_usage():
    """Live ChatGPT limits the bridge wrote to the shared file, or None if missing /
    older than 15 min (bridge off) — then the widget does its own non-blocking read."""
    try:
        d = json.loads(USAGE_STATE.read_text())
        if time.time() - float(d.get("gpt_ts", 0)) < 900:
            return d.get("gpt") or None
    except Exception:
        pass
    return None


# Shared state written by the poller thread, read by the UI.
state = {
    "claude":  {},      # get_usage_limits()
    "gpt":     {},      # get_codex_usage()
    "cstatus": "idle",
    "gstatus": "idle",
    "model":   "",
    "updated": 0.0,
    "err":     "",
}
_lock = threading.Lock()


def _poller():
    """Background thread: cheap status every 2s, usage (incl. network) every 30s."""
    last_usage = 0.0
    while True:
        try:
            cs = mon.get_status()
            gs = mon.get_codex_status()
            # Claude usage: cheap file read every cycle (bridge is the sole API caller).
            g = _read_gpt_usage()
            upd = {"cstatus": cs, "gstatus": gs, "err": "",
                   "claude": _read_claude_usage(),
                   # bridge's live snapshot; else our own (non-blocking, cached) read
                   "gpt": g if g is not None else (mon.get_codex_usage() or {})}
            if time.monotonic() - last_usage > 30.0:
                try:
                    upd["model"] = mon.get_model() or ""
                except Exception:
                    pass
                last_usage = time.monotonic()
            upd["updated"] = time.time()
            with _lock:
                state.update(upd)
        except Exception as e:
            with _lock:
                state["err"] = str(e)
        time.sleep(2.0)


class Widget:
    def __init__(self, root):
        self.root = root
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=BG)
        self._place()

        self.cv = tk.Canvas(root, width=W, height=H, bg=BG,
                            highlightthickness=1, highlightbackground="#24243A")
        self.cv.pack()

        # Drag via the header strip (top 32px).
        self.cv.bind("<Button-1>", self._press)
        self.cv.bind("<B1-Motion>", self._drag)
        self._dx = self._dy = 0
        self.hidden = False
        self.icon = None

        self.redraw()
        self._ensure_onscreen()        # keep visible across RDP / monitor changes

    def _ensure_onscreen(self):
        """Pull the widget back onto the visible desktop and re-assert topmost. The
        virtual-screen size changes when connecting/disconnecting Remote Desktop (and
        RDP can drop always-on-top), so this runs continuously, not just at launch."""
        if not self.hidden:
            try:
                import ctypes
                u = ctypes.windll.user32
                vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
                vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
                x, y = self.root.winfo_x(), self.root.winfo_y()
                cx = max(vx, min(x, vx + vw - W))
                cy = max(vy, min(y, vy + vh - H))
                if (cx, cy) != (x, y):
                    self.root.geometry(f"+{cx}+{cy}")
                self.root.attributes("-topmost", True)   # RDP reconnect can drop this
            except Exception:
                pass
        self.root.after(2000, self._ensure_onscreen)

    # ── tray / show / hide ────────────────────────────────────────────────────
    def setup_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Show / Hide", self._tray_toggle, default=True),
            pystray.MenuItem("Exit", self._tray_exit),
        )
        self.icon = pystray.Icon("ai_usage", _tray_image(), "AI Usage", menu)
        threading.Thread(target=self.icon.run, daemon=True).start()

    def hide(self):
        self._save_pos()
        self.root.withdraw()
        self.hidden = True

    def show(self):
        self._place()                       # restore saved position
        self.root.deiconify()
        self.root.overrideredirect(True)    # re-assert frameless after deiconify
        self.root.attributes("-topmost", True)
        self.root.lift()
        self.hidden = False

    def toggle(self):
        self.hide() if not self.hidden else self.show()

    def quit(self):
        self._save_pos()
        try:
            if self.icon:
                self.icon.stop()
        except Exception:
            pass
        self.root.destroy()

    def _tray_toggle(self, icon=None, item=None):
        self.root.after(0, self.toggle)

    def _tray_exit(self, icon=None, item=None):
        self.root.after(0, self.quit)

    # ── window placement / drag ───────────────────────────────────────────────
    def _place(self):
        x = y = None
        try:
            pos = POS_FILE.read_text().strip()
            if "," in pos:
                x, y = (int(v) for v in pos.split(",")[:2])
        except Exception:
            x = y = None
        if x is None:
            x = self.root.winfo_screenwidth() - W - 24
            y = 48
        # Clamp onto the visible virtual desktop so a saved position never strands
        # the widget off-screen after a monitor/resolution change.
        try:
            import ctypes
            u = ctypes.windll.user32
            vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)   # X/Y virtual
            vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)   # CX/CY virtual
            x = max(vx, min(x, vx + vw - W))
            y = max(vy, min(y, vy + vh - H))
        except Exception:
            pass
        self.root.geometry(f"{W}x{H}+{x}+{y}")

    def _press(self, e):
        # x button hit-test (top-right 28px square)
        if e.x >= W - 30 and e.y <= 30:
            if _HAS_TRAY:
                self.hide()            # minimize to the tray (quit via tray > Exit)
            else:
                self._save_pos()
                self.root.destroy()
            return
        self._dx, self._dy = e.x, e.y

    def _drag(self, e):
        x = self.root.winfo_x() + e.x - self._dx
        y = self.root.winfo_y() + e.y - self._dy
        self.root.geometry(f"+{x}+{y}")

    def _save_pos(self):
        try:
            POS_FILE.write_text(f"{self.root.winfo_x()},{self.root.winfo_y()}")
        except OSError:
            pass

    # ── drawing helpers ───────────────────────────────────────────────────────
    def _round_rect(self, x0, y0, x1, y1, r, fill):
        self.cv.create_polygon(
            x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
            x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
            smooth=True, fill=fill, outline=fill)

    def _bar(self, y, label, pct, base_col):
        x0, x1 = 58, W - 52
        self._round_rect(x0, y, x1, y + 14, 6, BAR_BG)
        col = NEAR_LIMIT if pct >= 90 else base_col
        if pct > 0:
            fw = max(14, int((x1 - x0) * min(pct, 100) / 100))
            self._round_rect(x0, y, x0 + fw, y + 14, 6, col)
        self.cv.create_text(20, y + 7, text=label, fill=DIM,
                            font=("Segoe UI", 9), anchor="w")
        self.cv.create_text(W - 44, y + 7, text=f"{pct}%", fill=col,
                            font=("Segoe UI", 9, "bold"), anchor="w")

    def _dot(self, x, y, status):
        col = {"thinking": DOT_THINK, "waiting": DOT_WAIT,
               "idle": DOT_IDLE}.get(status, DOT_OFF)
        # pulse while thinking
        if status == "thinking" and int(time.time() * 2) % 2:
            col = "#6B5A1E"
        self.cv.create_oval(x - 5, y - 5, x + 5, y + 5, fill=col, outline="")

    def _provider(self, top, name, name_col, status, right_txt, bars, reset, have,
                  right_col=FAINT):
        """bars = list of (label, pct, color). Returns the y below this block."""
        self._dot(26, top + 8, status)
        self.cv.create_text(40, top + 8, text=name, fill=name_col,
                            font=("Segoe UI", 12, "bold"), anchor="w")
        if not have:
            self.cv.create_text(W - 16, top + 8, text="waiting for data",
                                fill=FAINT, font=("Segoe UI", 9), anchor="e")
            return top + 28
        if right_txt:
            self.cv.create_text(W - 16, top + 8, text=right_txt, fill=right_col,
                                font=("Segoe UI", 9), anchor="e")
        y = top + 22
        for label, pct, col in bars:
            self._bar(y, label, pct, col)
            y += 22
        if reset:
            self.cv.create_text(W - 16, y, text=f"resets {reset}",
                                fill=FAINT, font=("Segoe UI", 8), anchor="e")
            y += 14
        return y

    # ── full redraw ───────────────────────────────────────────────────────────
    def redraw(self):
        with _lock:
            s = dict(state)
            c = dict(s["claude"]); g = dict(s["gpt"])

        self.cv.delete("all")
        # header
        self.cv.create_text(16, 16, text="AI Usage", fill=TXT,
                            font=("Segoe UI", 12, "bold"), anchor="w")
        self.cv.create_text(W - 15, 15, text="✕", fill=DIM,
                            font=("Segoe UI", 12), anchor="e")
        self.cv.create_line(14, 32, W - 14, 32, fill="#24243A")

        # Claude — 5h, Week, and the model-scoped weekly (Fable) if present
        model = s["model"].replace("claude-", "").replace("-20", " ") if s["model"] else ""
        claude_bars = [
            ("5h",   c.get("session_pct", 0),    CLAUDE_5H),
            ("Week", c.get("weekly_all_pct", 0), CLAUDE_WEEK),
        ]
        scoped_label = c.get("weekly_scoped_label")
        if scoped_label:
            claude_bars.append((scoped_label, c.get("weekly_scoped_pct", 0), CLAUDE_FABLE))
        c_txt, c_col = model, FAINT
        if c.get("_auth_expired") and (c.get("_stale") or "_as_of" not in c):
            # CLI login expired: numbers can't refresh until `claude /login`
            c_txt, c_col = "login expired - run claude /login", NEAR_LIMIT
        elif c.get("_stale"):
            fmt = "%a %H:%M" if time.time() - c["_as_of"] > 12 * 3600 else "%H:%M"
            c_txt = "as of " + time.strftime(fmt, time.localtime(c["_as_of"]))
        y = self._provider(40, "Claude", CLAUDE_NAME, s["cstatus"], c_txt,
                           claude_bars, c.get("weekly_reset_str", ""), "_as_of" in c,
                           right_col=c_col)

        self.cv.create_line(14, y + 6, W - 14, y + 6, fill="#24243A")

        # ChatGPT — 5h, Week
        gpt_bars = [
            ("5h",   g.get("sess_pct", 0), GPT_5H),
            ("Week", g.get("week_pct", 0), GPT_WEEK),
        ]
        plan = (g.get("plan", "") or "").replace("_", " ").title()
        g_col = FAINT
        if g.get("reached"):
            g_txt, g_col = "limit reached", NEAR_LIMIT
        elif g and not g.get("live", True):
            # log-file fallback: only accurate as of the last local Codex turn
            t = time.strftime("%H:%M", time.localtime(g.get("as_of") or 0))
            g_txt = f"{plan} · as of {t}"
        else:
            g_txt = plan
        self._provider(y + 16, "ChatGPT", GPT_NAME, s["gstatus"], g_txt,
                       gpt_bars, g.get("week_reset", ""), bool(g), right_col=g_col)

        # footer
        if s["updated"]:
            t = time.strftime("%H:%M:%S", time.localtime(s["updated"]))
            foot = f"updated {t}"
        else:
            foot = "starting..."
        if not c and not g:
            foot += "   (re-login to Claude if blank)"
        self.cv.create_text(W / 2, H - 12, text=foot, fill=FAINT,
                            font=("Segoe UI", 8), anchor="c")

        self.root.after(500, self.redraw)


def main():
    threading.Thread(target=_poller, daemon=True).start()
    root = tk.Tk()
    root.title("AI Usage")
    w = Widget(root)
    if _HAS_TRAY:
        w.setup_tray()
    root.mainloop()


if __name__ == "__main__":
    main()
