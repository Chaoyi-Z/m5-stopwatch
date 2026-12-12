"""Desk presence window: live camera view, status, today's numbers, switches, settings
and calibration - opened from the tray icon. Runs inside presence.py (which owns the
camera). The camera view is only drawn on screen while the window is open; nothing
from it is saved.
"""
import os
import time
import tkinter as tk
from tkinter import ttk

import cv2
import numpy as np

from common import LOG, VISITORS

BG, CARD, LINE = "#0E0E14", "#15151F", "#24243A"
TXT, DIM, FAINT = "#E6E6F0", "#8A8AA0", "#5A5A72"
GREEN, AMBER, RED, BLUE, VIOLET = "#3FB950", "#D29922", "#F85149", "#58A6FF", "#AF78FF"
STATE_COL = {"present": GREEN, "away": "#6E7681", "paused": AMBER, "remote": BLUE,
             "camera offline": RED, "not enrolled": RED, "starting": "#6E7681"}
VIEW_W, VIEW_H = 512, 288
F = "Segoe UI"


def _mmss(s):
    s = max(0, int(s))
    return f"{s // 60}:{s % 60:02d}"


def _fmt_min(seconds):
    m = int(seconds // 60)
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m} min"


class Card(tk.Frame):
    def __init__(self, parent, title, **kw):
        super().__init__(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1, **kw)
        tk.Label(self, text=title.upper(), bg=CARD, fg=FAINT, font=(F, 8, "bold"),
                 anchor="w").pack(fill="x", padx=12, pady=(9, 3))


class PresenceWindow:
    def __init__(self, root: tk.Tk, pres, show_chart, open_visitors, icon_image=None,
                 show_report=None):
        self.root, self.pres = root, pres
        self.show_report = show_report
        self.icon_image = icon_image
        self.show_chart, self.open_visitors = show_chart, open_visitors
        self.win = None
        self._photo = None

    # ── open / close ──
    def toggle(self):
        if self.win and self.win.winfo_exists() and self.win.state() != "withdrawn":
            self.hide()
        else:
            self.show()

    def show(self):
        first = not (self.win and self.win.winfo_exists())
        if first:
            self._build()
        self.win.deiconify()
        self.win.update_idletasks()
        if first or not self._on_screen():
            self._place_near_cursor()
        self.win.lift()
        self.win.attributes("-topmost", True)          # come to the front once...
        self.win.after(300, lambda: self.win.attributes("-topmost", False))
        self.win.focus_force()
        self.pres.preview_on = True
        self._tick()

    def hide(self):
        self.pres.preview_on = False
        self.pres.preview = None
        if self.win and self.win.winfo_exists():
            self.win.withdraw()

    # ── placement: always on a real monitor (the one with the mouse) ──
    def _monitor_work_area(self, x, y):
        import ctypes
        import ctypes.wintypes as wt

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                        ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]
        u = ctypes.windll.user32
        u.MonitorFromPoint.restype = wt.HMONITOR
        mon = u.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)     # nearest monitor
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        u.GetMonitorInfoW(mon, ctypes.byref(mi))
        r = mi.rcWork
        return r.left, r.top, r.right, r.bottom

    def _on_screen(self):
        import ctypes
        import ctypes.wintypes as wt
        w = self.win
        cx = w.winfo_rootx() + w.winfo_width() // 2
        cy = w.winfo_rooty() + 20
        return bool(ctypes.windll.user32.MonitorFromPoint(wt.POINT(cx, cy), 0))  # 0 = null if none

    def _place_near_cursor(self):
        import ctypes
        import ctypes.wintypes as wt
        pt = wt.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        l, t, r, b = self._monitor_work_area(pt.x, pt.y)
        w = self.win
        ww, wh = w.winfo_reqwidth(), w.winfo_reqheight()
        x = l + max(0, (r - l - ww) // 2)
        y = t + max(0, (b - t - wh) // 2 - 20)
        w.geometry(f"+{x}+{y}")

    # ── layout ──
    def _build(self):
        w = self.win = tk.Toplevel(self.root, bg=BG)
        style = ttk.Style(w)
        style.theme_use("clam")
        style.configure("Dark.Horizontal.TScale", background=VIOLET, troughcolor="#26263A",
                        bordercolor=CARD, lightcolor=VIOLET, darkcolor=VIOLET,
                        gripcount=0, sliderthickness=14)
        style.map("Dark.Horizontal.TScale", background=[("active", "#C9A2FF")])
        w.title("Desk presence")
        w.resizable(False, False)
        w.protocol("WM_DELETE_WINDOW", self.hide)
        try:
            from pathlib import Path
            ico = Path(__file__).resolve().parent / "desk_presence.ico"
            if ico.exists():
                w.iconbitmap(default=str(ico))
            else:
                from PIL import ImageTk
                self._icon = ImageTk.PhotoImage(self.icon_image)
                w.iconphoto(False, self._icon)
        except Exception:
            pass

        left = tk.Frame(w, bg=BG)
        left.pack(side="left", fill="y", padx=(14, 7), pady=14)
        right = tk.Frame(w, bg=BG)
        right.pack(side="left", fill="y", padx=(7, 14), pady=14)

        # header: state + countdown
        head = tk.Frame(left, bg=BG)
        head.pack(fill="x")
        self.dot = tk.Canvas(head, width=14, height=14, bg=BG, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 8))
        self.state_lbl = tk.Label(head, text="", bg=BG, fg=TXT, font=(F, 14, "bold"))
        self.state_lbl.pack(side="left")
        self.count_lbl = tk.Label(head, text="", bg=BG, fg=DIM, font=(F, 10))
        self.count_lbl.pack(side="right")

        # live view
        self.view = tk.Label(left, bg="#000", width=VIEW_W, height=VIEW_H)
        self.view.pack(pady=(8, 4))
        self.view_lbl = tk.Label(left, text="", bg=BG, fg=DIM, font=(F, 9), anchor="w",
                                 justify="left")
        self.view_lbl.pack(fill="x")

        row = tk.Frame(left, bg=BG)
        row.pack(fill="x", pady=(8, 10))
        self.pause_btn = self._button(row, "Pause", self._pause_toggle)
        self._button(row, "Pause 30 min", lambda: self.pres.pause(1800))
        self._button(row, "Test screens", self.pres.test_screens)
        self._button(row, "Open log", lambda: os.startfile(LOG))

        nowc = Card(left, "Right now (last few seconds)")
        nowc.pack(fill="x", pady=(0, 10))
        self.now_cv = tk.Canvas(nowc, width=VIEW_W - 26, height=120, bg=CARD, highlightthickness=0)
        self.now_cv.pack(padx=12, pady=(0, 10))

        today = Card(left, "Today")
        today.pack(fill="x")
        self.today_rows = {}
        for key in ("Seated now", "At the desk", "Expression", "Frowning", "Visitors"):
            r = tk.Frame(today, bg=CARD)
            r.pack(fill="x", padx=12, pady=1)
            tk.Label(r, text=key, bg=CARD, fg=DIM, font=(F, 10), width=12, anchor="w").pack(side="left")
            v = tk.Label(r, text="", bg=CARD, fg=TXT, font=(F, 10, "bold"), anchor="w")
            v.pack(side="left", fill="x")
            self.today_rows[key] = v
        r = tk.Frame(today, bg=CARD)
        r.pack(fill="x", padx=12, pady=(6, 10))
        self._button(r, "Weekly report", self.show_report, bg=BG)
        self._button(r, "Expression chart", self.show_chart, bg=BG)
        self._button(r, "Visitor photos", self.open_visitors, bg=BG)

        # switches
        sw = Card(right, "Switches")
        sw.pack(fill="x")
        p = self.pres
        self.switches = []
        items = [
            ("Lock Windows when I leave", lambda: p.cfg["lock"], lambda: self._cfg_flip("lock"), None),
            ("Screens off when I leave", lambda: p.cfg["displays_off"],
             lambda: self._cfg_flip("displays_off"), None),
            ("Wake screens when it sees me", lambda: p.cfg["wake_displays"],
             lambda: self._cfg_flip("wake_displays"), None),
            ("Pause media when I leave", lambda: p.cfg["pause_media"],
             lambda: self._cfg_flip("pause_media"), None),
            ("Stand-up reminder", lambda: p.cfg["sit_remind"], lambda: self._cfg_flip("sit_remind"), None),
            ("Webcam (OBS Virtual Camera)", lambda: p.webcam_on, p.toggle_webcam, None),
            ("Auto-framing", lambda: p.framing_on, p.toggle_framing, lambda: p.webcam_on),
            ("Hand gestures (media keys)", lambda: p.gestures_on, p.toggle_gestures, None),
            ("Expression log", lambda: p.mood_on, p.toggle_mood, None),
            ("Open-mouth reminder", lambda: p.mouth_on, p.toggle_mouth, lambda: p.mouth.ready),
            ("Frown reminder", lambda: p.frown_on, p.toggle_frown, lambda: p.brow.ready),
            ("Visitor log", lambda: p.visitors_on, p.toggle_visitors, None),
        ]
        for text, get, flip, enabled in items:
            var = tk.BooleanVar(value=get())
            cb = tk.Checkbutton(sw, text=text, variable=var, command=flip, bg=CARD, fg=TXT,
                                selectcolor=BG, activebackground=CARD, activeforeground=TXT,
                                disabledforeground=FAINT, font=(F, 10), anchor="w", bd=0,
                                highlightthickness=0)
            cb.pack(fill="x", padx=10)
            self.switches.append((var, get, cb, enabled, text))
        tk.Frame(sw, bg=CARD, height=8).pack()

        # settings
        st = Card(right, "Settings")
        st.pack(fill="x", pady=(10, 0))
        self.sliders = []
        for label, key, lo, hi, step, fmt in [
            ("Lock after", "lock_after_s", 30, 600, 10, lambda v: _mmss(v)),
            ("Pause media after", "pause_media_after_s", 10, 120, 5, lambda v: f"{v:.0f} s"),
            ("Stand-up reminder after", "sit_remind_min", 20, 120, 5, lambda v: f"{v:.0f} min"),
            ("Recognise me within", "max_distance_m", 0.8, 2.5, 0.1, lambda v: f"{v:.1f} m"),
            ("Match strictness", "match_threshold", 0.30, 0.55, 0.01,
             lambda v: f"{v:.2f}" + ("  (strict)" if v >= 0.45 else "  (loose)" if v < 0.36 else "")),
        ]:
            self._slider(st, label, key, lo, hi, step, fmt)
        tk.Frame(st, bg=CARD, height=6).pack()

        # calibration
        cal = Card(right, "Teach it your face")
        cal.pack(fill="x", pady=(10, 0))
        r1 = tk.Frame(cal, bg=CARD)
        r1.pack(fill="x", padx=12, pady=(2, 4))
        self._button(r1, "Add face samples", lambda: self.pres.start_enroll(True), bg=BG)
        self._button(r1, "Re-enroll face", self._reenroll, bg=BG)
        r2 = tk.Frame(cal, bg=CARD)
        r2.pack(fill="x", padx=12, pady=(0, 6))
        self._button(r2, "Calibrate mouth", lambda: self.pres.start_calibration("mouth"), bg=BG)
        self._button(r2, "Calibrate frown", lambda: self.pres.start_calibration("brow"), bg=BG)
        self.cal_lbl = tk.Label(cal, text="", bg=CARD, fg=DIM, font=(F, 9), anchor="w",
                                justify="left", wraplength=330)
        self.cal_lbl.pack(fill="x", padx=12, pady=(0, 10))

    def _button(self, parent, text, cmd, bg=CARD):
        b = tk.Button(parent, text=text, command=cmd, bg=bg, fg=TXT, activebackground=LINE,
                      activeforeground=TXT, relief="flat", font=(F, 9), padx=10, pady=4,
                      bd=0, highlightthickness=0, cursor="hand2")
        b.pack(side="left", padx=(0, 6))
        return b

    def _slider(self, parent, label, key, lo, hi, step, fmt):
        r = tk.Frame(parent, bg=CARD)
        r.pack(fill="x", padx=12, pady=(2, 0))
        tk.Label(r, text=label, bg=CARD, fg=DIM, font=(F, 10), anchor="w").pack(side="left")
        val = tk.Label(r, text=fmt(self.pres.cfg[key]), bg=CARD, fg=TXT, font=(F, 10, "bold"))
        val.pack(side="right")
        var = tk.DoubleVar(value=self.pres.cfg[key])

        def moved(v):
            v = round(round(float(v) / step) * step, 2)
            val.config(text=fmt(v))
        sc = ttk.Scale(parent, from_=lo, to=hi, orient="horizontal", variable=var, length=330,
                       style="Dark.Horizontal.TScale", command=moved)
        sc.pack(padx=12, pady=(2, 4))

        def commit(_e=None):
            v = round(round(var.get() / step) * step, 2)
            if float(step).is_integer():
                v = int(v)
            var.set(v)
            if v != self.pres.cfg[key]:
                self.pres.set_setting(key, v)
        sc.bind("<ButtonRelease-1>", commit)
        self.sliders.append((var, key))

    # ── actions ──
    def _cfg_flip(self, key):
        self.pres.set_setting(key, not self.pres.cfg[key])

    def _pause_toggle(self):
        if self.pres.paused_until:
            self.pres.resume()
        else:
            self.pres.pause()

    def _reenroll(self):
        from tkinter import messagebox
        if messagebox.askyesno("Re-enroll face", "Replace your saved face signatures with a "
                               "fresh enrollment (about 15 s)? Only you should be in view.",
                               parent=self.win):
            self.pres.start_enroll(False)

    # ── refresh (every 200 ms while open) ──
    def _tick(self):
        if not (self.win and self.win.winfo_exists()) or self.win.state() == "withdrawn":
            return
        try:
            self._update_status()
            self._update_view()
            self._update_now()
        except Exception as e:                # never let a drawing glitch kill the window
            self.view_lbl.config(text=f"(display error: {e})")
        self.win.after(200, self._tick)

    def _update_status(self):
        p, now = self.pres, time.time()
        state = p.state
        self.dot.delete("all")
        self.dot.create_oval(1, 1, 13, 13, fill=STATE_COL.get(state, DIM), outline="")
        label = {"present": "At the desk", "away": "Away (locked)", "paused": "Paused",
                 "remote": "Remote Desktop", "camera offline": "Camera offline",
                 "not enrolled": "Face not enrolled", "starting": "Starting"}.get(state, state)
        if p.enroll:
            label = f"Enrolling your face... {len(p.enroll['embs'])}/30"
        elif p.calib:
            label = f"Calibrating ({p.calib['kind']})..."
        self.state_lbl.config(text=label)
        cd = ""
        if state == "present":
            gone = now - p.last_active
            if gone >= 10:
                cd = f"locks in {_mmss(p.cfg['lock_after_s'] - gone)} unless you're seen or active"
            else:
                cd = "you're here"
        elif state == "paused" and p.paused_until != float("inf"):
            cd = f"resumes in {_mmss(p.paused_until - now)}"
        self.count_lbl.config(text=cd)
        self.pause_btn.config(text="Resume" if p.paused_until else "Pause")

        seated = f"{_fmt_min(p.seated_s())}" if p.seated_since else "-"
        if p.seated_since and p.cfg["sit_remind"]:
            seated += f"   (stand-up reminder in {_fmt_min(max(0, p.next_remind - now))})"
        self.today_rows["Seated now"].config(text=seated)
        self.today_rows["At the desk"].config(text=_fmt_min(p.desk_s))
        self.today_rows["Expression"].config(text=p.mood.summary())
        self.today_rows["Frowning"].config(
            text=p.frown_log.summary() if p.brow.ready else "calibrate frown first")
        day = VISITORS / time.strftime("%Y-%m-%d")
        n = len(list(day.glob("*.jpg"))) if day.exists() else 0
        self.today_rows["Visitors"].config(text=f"{n} photo{'s' * (n != 1)}" if n else "none")

        for var, get, cb, enabled, _t in self.switches:
            v = bool(get())
            if var.get() != v:
                var.set(v)
            cb.config(state="normal" if (enabled is None or enabled()) else "disabled")

        parts = [f"face model: {len(p.db)} signatures" if p.db is not None else "face: not enrolled",
                 "mouth: " + ("calibrated" if p.mouth.ready else "not calibrated"),
                 "frown: " + ("calibrated" if p.brow.ready else "not calibrated")]
        self.cal_lbl.config(text=" · ".join(parts))

    def _fresh(self, key):
        v = self.pres.now_vals.get(key)
        return v[0] if v and time.time() - v[1] < 3 else None

    def _expr_now(self):
        from expressions import NAMES
        p = self._fresh("expr")
        if p is None:
            return None
        i = int(np.argmax(p))
        return NAMES[i], p

    def _update_now(self):
        from expressions import COLOURS, NAMES
        cv = self.now_cv
        cv.delete("all")
        W = int(cv["width"])
        ex = self._expr_now()
        if ex is None:
            cv.create_text(0, 50, anchor="w", fill=FAINT, font=(F, 10),
                           text="No reading - your face isn't in view (or it's paused).")
            return
        top, p = ex
        cv.create_text(0, 10, anchor="w", fill=COLOURS.get(top, TXT), font=(F, 13, "bold"),
                       text=top.capitalize())
        cv.create_text(W, 10, anchor="e", fill=FAINT, font=(F, 8),
                       text="facial expression, not feelings")
        order = ["neutral", "happy", "surprised", "sad", "angry", "fearful", "disgust"]
        colw = (W - 20) // 2
        for i, n in enumerate(order):
            col, row = (0, i) if i < 4 else (1, i - 4)
            x0, y = col * (colw + 20), 34 + row * 19
            v = float(p[NAMES.index(n)])
            cv.create_text(x0, y, anchor="w", fill=DIM, font=(F, 9), text=n)
            bx0, bx1 = x0 + 70, x0 + colw - 38
            cv.create_rectangle(bx0, y - 5, bx1, y + 5, fill="#26263A", outline="")
            cv.create_rectangle(bx0, y - 5, bx0 + (bx1 - bx0) * v, y + 5,
                                fill=COLOURS[n], outline="")
            cv.create_text(x0 + colw, y, anchor="e", fill=TXT, font=(F, 9), text=f"{v * 100:.0f}%")
        # brow + mouth
        x0, y = colw + 20, 34 + 3 * 19
        bits = []
        b = self._fresh("brow")
        if b is not None:
            bits.append(("Brow", "frowning" if b > 0.5 else "relaxed", RED if b > 0.5 else GREEN))
        m = self._fresh("mouth")
        if m is not None:
            bits.append(("Mouth", "open" if m > 0.5 else "closed", AMBER if m > 0.5 else GREEN))
        for j, (k, v, c) in enumerate(bits):
            xx = x0 + j * (colw // 2 + 10)
            cv.create_oval(xx, y - 5, xx + 10, y + 5, fill=c, outline="")
            cv.create_text(xx + 16, y, anchor="w", fill=TXT, font=(F, 9), text=f"{k}: {v}")

    def _update_view(self):
        from PIL import Image, ImageTk
        p = self.pres
        pv = p.preview
        if pv is None:
            self.view_lbl.config(text="camera view: waiting for the camera...")
            return
        img, faces, framing = pv
        h, w = img.shape[:2]
        sx, sy = VIEW_W / w, VIEW_H / h
        out = cv2.resize(img, (VIEW_W, VIEW_H), interpolation=cv2.INTER_AREA)
        thr, max_d = p.cfg["match_threshold"], p.cfg["max_distance_m"]
        info = []
        for f, d, sc in faces:
            x, y, fw, fh = f[0] * sx, f[1] * sy, f[2] * sx, f[3] * sy
            if sc is None:
                col, tag = (110, 110, 110), f"too far {d:.1f} m" if d > max_d else "not checked"
            elif sc >= thr:
                col, tag = (80, 185, 63), f"you {sc:.2f} · {d:.1f} m"
                ex = self._expr_now()
                if ex:
                    tag += f" · {ex[0]}"
            else:
                col, tag = (34, 153, 210), f"unknown {sc:.2f} · {d:.1f} m"
            cv2.rectangle(out, (int(x), int(y)), (int(x + fw), int(y + fh)), col, 2)
            cv2.putText(out, tag, (int(x), max(14, int(y) - 6)), cv2.FONT_HERSHEY_SIMPLEX,
                        0.45, col, 1, cv2.LINE_AA)
            info.append(tag)
        if framing:
            cx, cy, s = p.framer.cur
            cw, ch = VIEW_W * s, VIEW_H * s
            x0, y0 = cx * VIEW_W - cw / 2, cy * VIEW_H - ch / 2
            cv2.rectangle(out, (int(x0), int(y0)), (int(x0 + cw), int(y0 + ch)),
                          (255, 120, 175), 1)
        rgb = cv2.cvtColor(out, cv2.COLOR_BGR2RGB)
        self._photo = ImageTk.PhotoImage(Image.fromarray(rgb))
        self.view.config(image=self._photo, width=VIEW_W, height=VIEW_H)
        txt = "  |  ".join(info) if info else "no face in view"
        if framing:
            txt += "   (pink box = what the webcam sends)"
        self.view_lbl.config(text=txt)
