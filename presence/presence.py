"""Desk presence with the OAK-D Pro: lock Windows and turn the displays off when you
leave, wake the displays when it sees *your* face again.

  * "Away" = your enrolled face not seen AND no keyboard/mouse input for lock_after_s
    (default 2 min). Then: lock Windows, displays off.
  * "Back" = your face recognised (2 of the last 4 frames, within 1.5 m). Then: displays
    on, showing the lock screen. It NEVER unlocks Windows - you sign in as usual.
  * Other people's faces neither keep it awake nor wake it.
  * Does nothing while: paused from the tray, the camera is offline, or you're using
    the PC over Remote Desktop (locking would drop the RDP session).
  * Sit timer: after 50 min at the desk without a 2-min break, a reminder to stand up
    (Windows notification + StopWatch buzz). Tray shows time seated / at desk today.
  * Hand gestures (depth camera -> media keys, e.g. Spotify): hold your hand still
    towards the camera = play/pause, swipe to your right/left = next/previous.
  * Auto-framing (virtual webcam): digital pan/zoom keeps you framed head-and-shoulders.
  * After 30 s away: pauses whatever media is playing (never touches Zoom).
  * Expression log: your facial expression each minute -> mood/<date>.csv + chart.
  * Open-mouth reminder: after calibrating your mouth (tray), reminds you when your
    mouth stays open for ~30 s.
  * Frown tracker: after calibrating your brow (tray), tracks how much of the day you
    frown and reminds you to relax your forehead after ~1 min of frowning.
  * Weekly report: frowning / sitting / desk time vs the week before, and which apps
    and hours you frown in (report.py). Built automatically at the start of each week.
  * Visitor log: while you're away, an unknown face close to the desk is photographed
    to visitors/<date>/; you're told when you come back. Photos deleted after 30 days.

Run:  pythonw presence.py            (tray icon; the DeskPresence scheduled task does this)
      pythonw presence.py --window   (also open the window right away; else click the tray)
      python  presence.py --dry-run  (log what it would do, don't lock / blank)
      python  presence.py --lock-after 30
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

# ── Start-up guard (before the heavy imports, so a redundant launch costs nothing) ──
# The DeskPresence scheduled task starts this at logon and again every 2 minutes; while
# it's running those extra launches are ignored by Task Scheduler. If you Quit from the
# tray, a marker file keeps it from coming back until your next logon (or until you
# start it yourself with --start, e.g. the Start-menu shortcut).
QUIT_FLAG = Path(__file__).resolve().parent / ".quit"


def _quit_by_user() -> bool:
    if "--start" in sys.argv or not QUIT_FLAG.exists():
        QUIT_FLAG.unlink(missing_ok=True)
        return False
    try:
        import psutil
        me = os.environ.get("USERNAME", "").lower()
        logon = max((u.started for u in psutil.users() if u.name.lower() == me),
                    default=psutil.boot_time())
    except Exception:
        return False
    if QUIT_FLAG.stat().st_mtime > logon:
        return True                      # quit during this logon session: stay quit
    QUIT_FLAG.unlink(missing_ok=True)
    return False


APP_ID = "Stopwatch.DeskPresence"      # own taskbar button/icon, not grouped with other pythonw apps

if __name__ == "__main__":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass
    if _quit_by_user():
        sys.exit(0)
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\StopwatchDeskPresence")
    if ctypes.windll.kernel32.GetLastError() == 183:        # already running
        if "--window" in sys.argv:       # desktop shortcut: ask the running copy to show it
            k32 = ctypes.windll.kernel32
            k32.OpenEventW.restype = ctypes.c_void_p
            k32.SetEvent.argtypes = [ctypes.c_void_p]
            ev = k32.OpenEventW(0x0002, False, "Local\\StopwatchDeskPresenceShow")
            if ev:
                k32.SetEvent(ev)
        sys.exit(0)

import numpy as np

from common import (CONFIG, EMB_FILE, HERE, LOG, STATE, VISITORS, WEBCAM_FPS, WEBCAM_H, WEBCAM_W, FaceEngine,
                    face_distance_m, load_config, load_embeddings, match_score, oak_frames)
from expressions import (MOOD, ExpressionModel, FrownLog, HabitModel, HabitWatch, MoodLog,
                         align, chart)
from framing import Framer
from gestures import HandGestures

WATCH_NOTIFY = HERE.parent / "bridge" / "notify.json"    # the bridge buzzes the StopWatch

user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
kernel32.SetThreadExecutionState.argtypes = [wt.DWORD]
kernel32.CreateEventW.restype = wt.HANDLE
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.SetThreadExecutionState.restype = wt.DWORD

HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER = 0xFFFF, 0x0112, 0xF170
ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED = 0x2, 0x1
MOUSEEVENTF_MOVE = 0x1
SM_REMOTESESSION = 0x1000


# ── Windows helpers ─────────────────────────────────────────────────────────────

class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


def idle_seconds() -> float:
    li = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not user32.GetLastInputInfo(ctypes.byref(li)):
        return 0.0
    return ((kernel32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000.0


def on_local_console() -> bool:
    """False when this session is a Remote Desktop session or not attached to the
    physical console (e.g. disconnected after an RDP login)."""
    if user32.GetSystemMetrics(SM_REMOTESESSION):
        return False
    sid = wt.DWORD()
    kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(sid))
    return kernel32.WTSGetActiveConsoleSessionId() == sid.value


def lock_windows():
    user32.LockWorkStation()


def displays_off():
    user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)


def displays_on():
    kernel32.SetThreadExecutionState(ES_DISPLAY_REQUIRED | ES_SYSTEM_REQUIRED)
    user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, -1)
    user32.mouse_event(MOUSEEVENTF_MOVE, 0, 1, 0, 0)       # tiny nudge, then back
    user32.mouse_event(MOUSEEVENTF_MOVE, 0, -1, 0, 0)


def log(msg: str):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    try:
        print(line, flush=True)
    except Exception:
        pass                                                  # pythonw: no console
    try:
        if LOG.exists() and LOG.stat().st_size > 500_000:
            LOG.write_text("\n".join(LOG.read_text(encoding="utf-8").splitlines()[-1000:]) + "\n",
                           encoding="utf-8")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


_APP_NAMES = {"chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox", "code": "VS Code",
              "claude": "Claude", "zoom": "Zoom", "outlook": "Outlook", "olk": "Outlook",
              "winword": "Word", "excel": "Excel", "powerpnt": "PowerPoint", "onenote": "OneNote",
              "explorer": "File Explorer", "windowsterminal": "Terminal", "spotify": "Spotify",
              "slack": "Slack", "teams": "Teams", "ms-teams": "Teams", "matlab": "MATLAB",
              "illustrator": "Illustrator", "photoshop": "Photoshop", "acrobat": "Acrobat",
              "acrord32": "Acrobat", "pythonw": "Python app", "python": "Python",
              "lockapp": "", "searchhost": "", "shellexperiencehost": ""}
_app_cache = {}


def foreground_app() -> str:
    """Friendly name of the program whose window is in front (never its title/content)."""
    try:
        hwnd = user32.GetForegroundWindow()
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        name = _app_cache.get(pid.value)
        if name is None:
            import psutil
            exe = psutil.Process(pid.value).name().rsplit(".", 1)[0]
            name = _APP_NAMES.get(exe.lower(), exe)
            if len(_app_cache) > 500:
                _app_cache.clear()
            _app_cache[pid.value] = name
        return name
    except Exception:
        return ""


def watch_notify(msg: str):
    """Buzz the StopWatch with a short message (via the bridge's notify.json)."""
    try:
        WATCH_NOTIFY.write_text(json.dumps({"ts": time.time(), "msg": msg,
                                            "kind": "notification"}), encoding="utf-8")
    except Exception:
        pass


def fmt_min(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m} min"


# ── Visitor log ─────────────────────────────────────────────────────────────────

class VisitorLog:
    """Photos of unknown faces close to the desk while you're away.

    A face counts when it's within visitor_max_m, scores clearly below your match
    threshold, and is seen in 3 of 4 frames. A photo is only kept if you aren't
    recognised in the next 4 s (so your own face at an odd angle as you sit back down
    isn't logged). One photo per visit, then one a minute, max 10 per visit."""

    CONFIRM_S, NEW_VISIT_S, EVERY_S, PER_VISIT = 4.0, 30.0, 60.0, 10

    def __init__(self, cfg):
        self.cfg = cfg
        self.seen = deque(maxlen=4)
        self.pending = None            # (t, image, first photo of a visit)
        self.visit_last = 0.0          # last time a visitor was seen
        self.visit_shots = 0
        self.last_shot = 0.0
        self.unreported_visits = 0
        self.unreported_photos = 0
        self.cleanup()

    def cleanup(self):
        if not VISITORS.exists():
            return
        cutoff = time.strftime("%Y-%m-%d",
                               time.localtime(time.time() - 86400 * self.cfg["visitor_keep_days"]))
        for d in VISITORS.iterdir():
            if d.is_dir() and len(d.name) == 10 and d.name < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                log(f"visitors: deleted old photos {d.name}")

    def observe(self, now, img, strangers, recognised, watching):
        if recognised or not watching:
            self.seen.clear()
            if self.pending:             # recognised / back at the keyboard within 4 s: it was you
                if not recognised and now - self.pending[0] >= self.CONFIRM_S:
                    self._save(*self.pending)
                self.pending = None
            return
        self.seen.append(bool(strangers))
        if self.pending and now - self.pending[0] >= self.CONFIRM_S:
            self._save(*self.pending)
            self.pending = None
        if not strangers or sum(self.seen) < 3:
            return
        new_visit = now - self.visit_last > self.NEW_VISIT_S
        self.visit_last = now
        if new_visit:
            self.visit_shots = 0
        if self.pending or self.visit_shots >= self.PER_VISIT:
            return
        if new_visit or now - self.last_shot >= self.EVERY_S:
            import cv2
            shot = img.copy()
            for f, d, sc in strangers:
                x, y, w, h = map(int, f[:4])
                cv2.rectangle(shot, (x, y), (x + w, y + h), (0, 0, 255), 2)
                cv2.putText(shot, f"{d:.1f} m", (x, max(15, y - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
            cv2.putText(shot, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                        (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
            self.pending = (now, shot, new_visit)
            self.last_shot = now
            self.visit_shots += 1

    def _save(self, t, shot, new_visit):
        import cv2
        day = VISITORS / time.strftime("%Y-%m-%d", time.localtime(t))
        day.mkdir(parents=True, exist_ok=True)
        path = day / time.strftime("%H%M%S.jpg", time.localtime(t))
        cv2.imwrite(str(path), shot, [cv2.IMWRITE_JPEG_QUALITY, 85])
        self.unreported_photos += 1
        self.unreported_visits += new_visit
        log(f"visitor: unknown face at your desk -> {path.relative_to(HERE)}")

    def report(self):
        """(visits, photos) since the last report."""
        r = (self.unreported_visits, self.unreported_photos)
        self.unreported_visits = self.unreported_photos = 0
        return r


def say(text: str):
    """Speak a short instruction (Windows' built-in voice), without blocking."""
    def run():
        try:
            import pythoncom
            import win32com.client
            pythoncom.CoInitialize()
            win32com.client.Dispatch("SAPI.SpVoice").Speak(text)
        except Exception as e:
            log(f"speech failed: {e}")
    threading.Thread(target=run, daemon=True).start()


PAUSE_MEDIA_PS1 = HERE / "pause_media.ps1"


def pause_media():
    """Pause whatever is playing (Spotify, browser video...) - never Zoom, and never
    starts anything. Uses Windows' media-session API via pause_media.ps1."""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", str(PAUSE_MEDIA_PS1)], capture_output=True, text=True,
                           timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        out = " | ".join(l for l in r.stdout.splitlines() if l.strip()) or "nothing playing"
        log(f"media: {out}" + (f" (error: {r.stderr.strip()[:200]})" if r.returncode else ""))
    except Exception as e:
        log(f"media: pause failed ({e})")


# ── Virtual webcam ──────────────────────────────────────────────────────────────

class VirtualWebcam:
    """Feeds the OAK-D colour stream to "OBS Virtual Camera" so Camera / Teams / Zoom
    can use it. Any failure here only disables the webcam - presence keeps running."""

    def __init__(self):
        self.cam = None
        self.failed = False

    def send(self, frame):
        """frame: dai.ImgFrame. NV12 is passed straight through (OBS's native format,
        no colour conversion); anything else falls back to BGR."""
        if self.failed:
            return
        try:
            data = frame.getData()
            nv12 = data.size == WEBCAM_W * WEBCAM_H * 3 // 2
            if self.cam is None:
                import pyvirtualcam
                fmt = pyvirtualcam.PixelFormat.NV12 if nv12 else pyvirtualcam.PixelFormat.BGR
                self.cam = pyvirtualcam.Camera(WEBCAM_W, WEBCAM_H, WEBCAM_FPS, fmt=fmt)
                self.nv12 = nv12
                log(f"webcam: streaming to {self.cam.device} ({'NV12' if nv12 else 'BGR'})")
            if self.nv12 and nv12:
                self.cam.send(data.reshape(WEBCAM_H * 3 // 2, WEBCAM_W))
            else:
                import cv2
                bgr = frame.getCvFrame()
                if bgr.shape[:2] != (WEBCAM_H, WEBCAM_W):
                    bgr = cv2.resize(bgr, (WEBCAM_W, WEBCAM_H))
                if self.nv12:            # cam opened as NV12 but got an odd frame
                    return
                self.cam.send(bgr)
        except Exception as e:
            self.failed = True
            log(f"webcam: disabled after error ({e}); presence unaffected")
            self.close()

    def send_nv12(self, nv12):
        """nv12: (720*3/2, 1280) uint8 array (auto-framing output)."""
        if self.failed:
            return
        try:
            if self.cam is None:
                import pyvirtualcam
                self.cam = pyvirtualcam.Camera(WEBCAM_W, WEBCAM_H, WEBCAM_FPS,
                                               fmt=pyvirtualcam.PixelFormat.NV12)
                self.nv12 = True
                log(f"webcam: streaming to {self.cam.device} (auto-framing)")
            self.cam.send(nv12)
        except Exception as e:
            self.failed = True
            log(f"webcam: disabled after error ({e}); presence unaffected")
            self.close()

    def close(self):
        if self.cam is not None:
            try:
                self.cam.close()
            except Exception:
                pass
            self.cam = None


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(**kw):
    try:
        d = load_state()
        d.update(kw)
        STATE.write_text(json.dumps(d))
    except Exception:
        pass


# ── Presence logic ──────────────────────────────────────────────────────────────

class Presence:
    def __init__(self, cfg: dict, dry_run: bool):
        self.cfg, self.dry = cfg, dry_run
        self.state = "starting"          # present | away | paused | remote | camera offline | not enrolled
        self.mode = "present"            # internal: present / away
        self.paused_until = 0.0          # 0 = not paused; inf = until resumed
        self.last_me = time.time()
        self.hits = deque(maxlen=4)
        self._last_tick = 0.0
        self.stop = threading.Event()
        self.on_change = lambda: None
        self.webcam = VirtualWebcam()
        st = load_state()
        self.webcam_on = bool(st.get("webcam", False))
        self.framing_on = bool(st.get("framing", True))
        self.framer = Framer()
        self.rebuild = False             # camera pipeline must be rebuilt (webcam toggled)
        self.notify = lambda title, msg: None     # set by the tray
        self._media_paused = False
        self.db = None                   # your face signatures
        self.preview_on = False          # the window is open: keep the latest frame
        self.preview = None              # (frame, [(face, dist m, score or None)], framing on)
        self.enroll = None               # face enrollment in progress
        self.last_info = {}              # for the window: your distance / score etc.
        self.now_vals = {}               # "right now": key -> (smoothed value, time)
        self.last_active = time.time()
        # sit timer + desk time today
        self.seated_since = None
        self.next_remind = 0.0
        self.desk_day = st.get("desk_day", "")
        self.desk_s = float(st.get("desk_s", 0)) if self.desk_day == time.strftime("%Y-%m-%d") else 0.0
        self._desk_t = time.time()
        self._desk_saved = 0.0
        self._minute = -1
        # hand gestures
        self.gestures_on = bool(st.get("gestures", True))
        self.hands = HandGestures(cfg["gesture_near_m"],
                                  on_gesture=lambda a: log(f"gesture: {a}"),
                                  on_hand=lambda mm: log(f"gesture: hand in view at {mm / 10:.0f} cm"),
                                  on_note=lambda m: log(f"gesture: {m}"))
        self.hands.enabled = lambda: self.gestures_on and self.state == "present"
        self._face_seen = 0.0
        # expression log + open-mouth reminder
        self.mood_on = bool(st.get("mood", True))
        self.mouth_on = bool(st.get("mouth", True))
        self.mood = MoodLog()
        self.mouth = HabitModel("mouth")
        self.mouth_watch = HabitWatch(cfg["mouth_open_s"], cfg["mouth_remind_gap_min"], 0.8)
        self.frown_on = bool(st.get("frown", True))
        self.brow = HabitModel("brow")
        self.frown_watch = HabitWatch(cfg["frown_s"], cfg["frown_remind_gap_min"], 0.7)
        self.frown_log = FrownLog()
        self.calib = None                # mouth calibration in progress
        # visitor log
        self.visitors_on = bool(st.get("visitors", True))
        self.visitors = VisitorLog(cfg)

    def toggle_framing(self):
        self.framing_on = not self.framing_on
        save_state(framing=self.framing_on)
        log(f"auto-framing {'on' if self.framing_on else 'off'}")
        self.webcam.close()              # reopened with the new stream
        self.rebuild = True
        self.on_change()

    def _framed_frame(self, f):
        """Auto-framing webcam sink: MJPEG frame -> crop around faces -> NV12 out."""
        import cv2
        import numpy as np
        bgr = cv2.imdecode(np.frombuffer(f.getData(), np.uint8), cv2.IMREAD_COLOR)
        if bgr is not None:
            self.webcam.send_nv12(self.framer.render(bgr))

    def toggle_gestures(self):
        self.gestures_on = not self.gestures_on
        save_state(gestures=self.gestures_on)
        log(f"hand gestures {'on' if self.gestures_on else 'off'}")
        self.rebuild = True              # depth stream only runs while gestures are on
        self.on_change()

    def toggle_mood(self):
        self.mood_on = not self.mood_on
        save_state(mood=self.mood_on)
        log(f"expression log {'on' if self.mood_on else 'off'}")
        self.on_change()

    def toggle_mouth(self):
        self.mouth_on = not self.mouth_on
        save_state(mouth=self.mouth_on)
        log(f"open-mouth reminder {'on' if self.mouth_on else 'off'}")
        self.on_change()

    # Calibration, guided by voice: relaxed / habit / relaxed / habit, ~5 s each.
    # Alternating keeps the model from learning "early vs late" (head pose, light)
    # instead of your face. Samples start ~1.5 s after each instruction.
    CAL = [("say_neg1", 3.0), ("neg1", 4.5), ("say_pos1", 1.5), ("pos1", 4.5),
           ("say_neg2", 1.5), ("neg2", 4.5), ("say_pos2", 1.5), ("pos2", 4.5)]
    CAL_TEXT = {
        "mouth": {"title": "Mouth calibration",
                  "how": "Face the screen and follow the voice: close your mouth, then open it.",
                  "say_neg1": "Mouth calibration. Close your mouth.", "say_pos1": "Open your mouth.",
                  "say_neg2": "Close.", "say_pos2": "Open.", None: "Done."},
        "brow": {"title": "Frown calibration",
                 "how": "Face the screen and follow the voice. When it says frown, frown the "
                        "way you do when you concentrate - not an exaggerated face.",
                 "say_neg1": "Frown calibration. Relax your face.",
                 "say_pos1": "Now frown, like when you concentrate.",
                 "say_neg2": "Relax.", "say_pos2": "Frown.", None: "Done."},
    }

    def start_calibration(self, kind="mouth"):
        t = self.CAL_TEXT[kind]
        if self.calib or self.state != "present":
            self.notify(t["title"], "Can't start now - sit at the desk first.")
            return
        self.calib = {"kind": kind, "start": time.time(), "phase": None, "neg": [], "pos": []}
        log(f"{kind} calibration: started")
        self.notify(f"{t['title']} (25 s)", t["how"])

    def _calibrate(self, now, crop):
        c = self.calib
        text = self.CAL_TEXT[c["kind"]]
        t = now - c["start"]
        phase, end = None, 0
        for name, dur in self.CAL:
            end += dur
            if t < end:
                phase = name
                break
        if phase != c["phase"]:
            c["phase"] = phase
            if phase in text:
                say(text[phase])
        if phase and phase[:-1] in ("neg", "pos") and crop is not None:
            c[phase[:-1]].append(crop)
        if phase is None:
            self.calib = None
            threading.Thread(target=self._train, args=(c["kind"], c["neg"], c["pos"]),
                             daemon=True).start()

    def _train(self, kind, neg, pos):
        model = HabitModel(kind)
        try:
            ok, msg = model.train(neg, pos)
        except Exception as e:
            ok, msg = False, f"error: {e}"
        log(f"{kind} calibration: {'done' if ok else 'failed'} - {msg}")
        title = self.CAL_TEXT[kind]["title"]
        if ok:
            if kind == "mouth":
                self.mouth = model
            else:
                self.brow = model
            self.notify(f"{title} done", f"Ready ({msg}).")
        else:
            self.notify(f"{title} didn't work",
                        f"{msg}. Try again, keep facing the screen and make the two clearly different.")
        self.on_change()

    def _face_analysis(self, now, img, me_face):
        """Expression log, calibration, open-mouth and frown tracking for your face."""
        crop = align(img, me_face) if me_face is not None else None
        if self.calib:
            self._calibrate(now, crop)
            return
        if crop is None:
            self.mouth_watch.feed(now, None)
            self.frown_watch.feed(now, None)
            return
        if self.mood_on or self.preview_on:
            probs = self.fer.probs(crop)
            self._live("expr", probs, now)
            if self.mood_on:
                self.mood.add(now, probs)
        at_desk = self.state == "present"
        pm = None
        if self.mouth.ready:
            pm = self.mouth.p(crop)
            self._live("mouth", pm, now)
        if self.mouth_on and self.mouth.ready and at_desk:
            if self.mouth_watch.feed(now, pm):
                log("mouth: open for a while -> reminder")
                self.notify("Mouth open", "Your mouth has been open for a while - "
                            "close it and breathe through your nose.")
                watch_notify("Close your mouth")
        p = None
        if self.brow.ready:
            p = self.brow.p(crop)
            self._live("brow", p, now)
        if at_desk and (p is not None or pm is not None):
            self.frown_log.add(now, None if p is None else p > 0.5,
                               None if pm is None else pm > 0.5, foreground_app())
        if self.brow.ready and at_desk:
            if self.frown_on and self.frown_watch.feed(now, p):
                log("frown: frowning for a while -> reminder")
                self.notify("Relax your forehead",
                            "You've been frowning for about a minute. Soften your brow and eyes, "
                            "drop your shoulders, take a slow breath.")
                watch_notify("Relax your brow")

    def _live(self, key, value, now, tau=2.5):
        """Smoothed 'right now' readings for the window (~2.5 s average)."""
        prev = self.now_vals.get(key)
        if prev is None or now - prev[1] > 5:
            v = value
        else:
            k = 1 - np.exp(-(now - prev[1]) / tau)
            v = prev[0] + (value - prev[0]) * k
        self.now_vals[key] = (v, now)

    # ── window actions ──
    def set_setting(self, key, value):
        """Change a setting now and keep it in config.json."""
        self.cfg[key] = value
        if key == "sit_remind_min" and self.seated_since:
            self.next_remind = max(time.time(), self.seated_since + value * 60)
        try:
            d = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
            d[key] = value
            CONFIG.write_text(json.dumps(d, indent=2))
        except Exception as e:
            log(f"config save failed: {e}")
        log(f"setting: {key} = {value}")
        self.on_change()

    def test_screens(self):
        def run():
            log("test: screens off for 3 s")
            displays_off()
            time.sleep(3)
            displays_on()
        threading.Thread(target=run, daemon=True).start()

    def start_enroll(self, add: bool):
        if self.enroll or self.calib:
            return
        self.enroll = {"add": add, "start": time.time(), "embs": [], "last": 0.0}
        log(f"face enrollment ({'add samples' if add else 'replace'}): started")
        say("Face enrollment. Look at the screen, and slowly turn your head a little.")
        self.notify("Face enrollment (about 15 s)",
                    "Only you in view. Look at the screen and turn your head a little, "
                    "slowly - left, right, up, down.")

    def _enroll_step(self, now, img, faces, fx, eng):
        e = self.enroll
        if len(faces) == 1 and faces[0][-1] >= 0.9 and face_distance_m(faces[0], fx) <= 1.5 \
                and now - e["last"] >= 0.3:
            e["embs"].append(eng.embed(img, faces[0]))
            e["last"] = now
        if len(e["embs"]) < 30 and now - e["start"] < 25:
            return
        self.enroll = None
        n = len(e["embs"])
        if n < 20:
            log(f"face enrollment: failed - only {n} good samples")
            say("Enrollment failed.")
            self.notify("Face enrollment didn't work",
                        f"Only {n} good views of your face. Make sure only you are in view, "
                        "within 1.5 m, and try again.")
            return
        new = np.array(e["embs"], np.float32)
        if e["add"] and EMB_FILE.exists():
            new = np.concatenate([np.load(EMB_FILE), new])
        EMB_FILE.parent.mkdir(exist_ok=True)
        np.save(EMB_FILE, new)
        self.db = load_embeddings()
        log(f"face enrollment: saved {len(new)} signatures ({n} new)")
        say("Done.")
        self.notify("Face enrollment done", f"{len(new)} face signatures saved.")
        self.on_change()

    def toggle_frown(self):
        self.frown_on = not self.frown_on
        save_state(frown=self.frown_on)
        log(f"frown reminder {'on' if self.frown_on else 'off'}")
        self.on_change()

    def toggle_visitors(self):
        self.visitors_on = not self.visitors_on
        save_state(visitors=self.visitors_on)
        log(f"visitor log {'on' if self.visitors_on else 'off'}")
        self.on_change()

    def seated_s(self) -> float:
        return time.time() - self.seated_since if self.seated_since else 0.0

    def _sit(self, now: float, last_active: float):
        """Sit timer + desk time today. Runs every frame while on the local console."""
        today = time.strftime("%Y-%m-%d")
        if today != self.desk_day:
            self.desk_day, self.desk_s = today, 0.0
        dt, self._desk_t = min(now - self._desk_t, 2.0), now
        if now - last_active < 60:
            self.desk_s += dt
        if now - self._desk_saved >= 60:
            self._desk_saved = now
            save_state(desk_day=self.desk_day, desk_s=round(self.desk_s))
        if now - last_active < self.cfg["sit_break_s"]:
            if self.seated_since is None:
                self.seated_since = last_active
                self.next_remind = now + self.cfg["sit_remind_min"] * 60
            elif now >= self.next_remind and self.cfg["sit_remind"]:
                mins = (now - self.seated_since) / 60
                self.next_remind = now + self.cfg["sit_repeat_min"] * 60
                log(f"sit: {mins:.0f} min at the desk -> reminder")
                self.notify("Time to stand up", f"You've been sitting for {fmt_min(now - self.seated_since)}. "
                            "Stretch, walk, rest your eyes - the timer resets after a 2-min break.")
                if self.cfg["sit_notify_watch"]:
                    watch_notify(f"Stand up! Seated {mins:.0f} min")
        elif self.seated_since is not None:
            log(f"sit: break - had been seated {fmt_min(max(0.0, last_active - self.seated_since))}")
            self.seated_since = None
        m = int(now // 60)
        if m != self._minute:            # keep the tray tooltip's minutes fresh
            self._minute = m
            self.on_change()
            self._weekly_report_due()

    def _weekly_report_due(self):
        """Once a week (first time you're at the desk that week): build last week's
        report in the background and tell you it's ready."""
        import datetime as dt
        today = dt.date.today()
        week = "%d-W%02d" % today.isocalendar()[:2]
        if self.state != "present" or load_state().get("report_week") == week:
            return
        save_state(report_week=week)
        last_sunday = today - dt.timedelta(days=today.weekday() + 1)

        def run():
            try:
                import report
                self.frown_log.flush()
                path = report.build(last_sunday)
                if path:
                    log(f"weekly report: {path.name}")
                    self.notify("Your weekly report is ready",
                                "Last week's frowning, sitting and desk time vs the week before. "
                                "Open it from the tray icon: Weekly report.")
            except Exception as e:
                log(f"weekly report failed: {e}")
        threading.Thread(target=run, daemon=True).start()

    def toggle_webcam(self):
        self.webcam_on = not self.webcam_on
        self.webcam.failed = False
        save_state(webcam=self.webcam_on)
        log(f"webcam {'on' if self.webcam_on else 'off'}")
        self.rebuild = True
        self.on_change()

    # tray actions
    def pause(self, seconds=float("inf")):
        self.paused_until = time.time() + seconds
        log(f"paused ({'until resumed' if seconds == float('inf') else f'{seconds/60:.0f} min'})")
        self._set("paused")

    def resume(self):
        self.paused_until = 0.0
        self.last_me = time.time()
        self.mode = "present"
        log("resumed")
        self._set("present")

    @property
    def paused(self) -> bool:
        if self.paused_until and time.time() >= self.paused_until:
            self.resume()
        return bool(self.paused_until)

    def _set(self, state):
        if state != self.state:
            self.state = state
            self.on_change()

    def _act(self, what: str):
        if self.dry:
            log(f"[dry run] would: {what}")
            return
        if what == "leave":
            if self.cfg["lock"]:
                lock_windows()
            if self.cfg["displays_off"]:
                time.sleep(1.5)          # let the lock screen settle, then blank
                displays_off()
        elif what == "back" and self.cfg["wake_displays"]:
            displays_on()

    def step(self, recognised: bool, now: float, n_faces: int = 0):
        self.hits.append(recognised)
        if recognised:
            self.last_me = now
        console = on_local_console()
        idle = idle_seconds()
        last_active = max(self.last_me, now - idle)
        if console:
            self.last_active = last_active
            self._sit(now, last_active)  # keeps counting while paused (you're still sitting)
        if self.paused:
            self._set("paused")
            return
        if not console:
            self.last_me = now           # don't count remote time as "away"
            self._set("remote")
            return
        # Heartbeat for diagnosing, only while counting down to a lock or away.
        if now - self._last_tick >= 10 and (now - last_active >= 10 or self.mode == "away"):
            self._last_tick = now
            log(f"tick: {self.mode}, you seen {now - self.last_me:.0f}s ago, "
                f"input {idle:.0f}s ago, faces in view {n_faces}, "
                f"locks in {max(0, self.cfg['lock_after_s'] - (now - last_active)):.0f}s"
                if self.mode == "present" else
                f"tick: away, faces in view {n_faces}, input {idle:.0f}s ago")
        gone = now - last_active
        if gone < 5:
            self._media_paused = False       # you're back: next absence pauses again
        elif (self.cfg["pause_media"] and not self._media_paused
              and gone >= self.cfg["pause_media_after_s"]):
            self._media_paused = True
            log(f"media: gone {gone:.0f}s -> pausing what's playing")
            if self.dry:
                log("[dry run] would: pause media")
            else:
                threading.Thread(target=pause_media, daemon=True).start()
        if self.mode == "present":
            if now - last_active >= self.cfg["lock_after_s"]:
                self.mode = "away"
                log(f"away: no face/input for {now - last_active:.0f}s -> lock + displays off")
                self._act("leave")
        else:
            if sum(self.hits) >= self.cfg["wake_hits"]:
                self.mode = "present"
                self.last_me = now
                log("back: recognised you -> displays on")
                self._act("back")
                self._report_visitors()
            elif idle < 3:
                self.mode = "present"    # signed in / used without being seen
                log("back: keyboard/mouse input")
                self._report_visitors()
        self._set(self.mode)

    def _report_visitors(self):
        visits, photos = self.visitors.report()
        if photos:
            msg = f"{visits} visit{'s' * (visits != 1)} at your desk while you were away"
            log(f"visitors: {msg} ({photos} photo{'s' * (photos != 1)})")
            self.notify("Someone was at your desk",
                        f"{msg} - {photos} photo{'s' * (photos != 1)}. Tray > Visitor photos.")
            watch_notify(f"{visits} visitor{'s' * (visits != 1)} at desk")

    def watching(self, now) -> bool:
        """Visitor log is active: you've left (locked, or no face/input for 30 s)."""
        return (self.visitors_on and self.state in ("present", "away")
                and (self.mode == "away" or now - self.last_active >= 30))

    def run(self):
        eng = FaceEngine()
        self.fer = ExpressionModel()
        self.db = load_embeddings()
        if self.db is None:
            log("no face enrolled - enroll from the window (or run enroll.py)")
            self._set("not enrolled")
        else:
            log(f"started: {len(self.db)} signatures, lock after {self.cfg['lock_after_s']}s"
                + (" [DRY RUN]" if self.dry else ""))
        backoff = 2
        while not self.stop.is_set():
            self.rebuild = False
            sink = None
            if self.webcam_on:
                sink = self._framed_frame if self.framing_on else self.webcam.send
            else:
                self.webcam.close()          # apps see the "camera off" placeholder
            depth = self.hands.feed if self.gestures_on else None
            gen = oak_frames(self.cfg["fps"], webcam_sink=sink, depth_sink=depth,
                             webcam_mjpeg=self.webcam_on and self.framing_on)
            try:
                for img, fx in gen:
                    if self.stop.is_set():
                        return
                    if self.rebuild:
                        break                # webcam toggled: reopen with/without it
                    backoff = 2
                    now = time.time()
                    faces = eng.faces(img)
                    if self.enroll:
                        self._enroll_step(now, img, faces, fx, eng)
                    db = self.db
                    thr, max_d = self.cfg["match_threshold"], self.cfg["max_distance_m"]
                    scored = []                  # (face, distance m, similarity to you)
                    view = []                    # every face, for the window
                    for i, f in enumerate(faces):
                        d = face_distance_m(f, fx)
                        sc = None
                        if i < 3 and d <= max_d and db is not None:
                            sc = match_score(db, eng.embed(img, f))
                            scored.append((f, d, sc))
                        view.append((f, d, sc))
                    if self.preview_on:
                        self.preview = (img, view, self.webcam_on and self.framing_on)
                    if db is None:
                        self._set("not enrolled")
                        continue
                    me = [x for x in scored if x[2] >= thr]
                    if me:
                        self.last_info = {"t": now, "dist": me[0][1], "score": me[0][2]}
                    recognised = bool(me)
                    if me:                       # gestures: a hand must be nearer than you
                        self.hands.face_m, self._face_seen = me[0][1], now
                    elif now - self._face_seen > 3:
                        self.hands.face_m = None
                    self.step(recognised, now, len(faces))
                    try:
                        self._face_analysis(now, img, me[0][0] if me else None)
                    except Exception as e:
                        log(f"face analysis error: {e}")
                    if self.webcam_on and self.framing_on:
                        ih, iw = img.shape[:2]
                        self.framer.update([(f[0] / iw, f[1] / ih, f[2] / iw, f[3] / ih)
                                            for f, d, _ in scored
                                            if d <= self.cfg["framing_max_m"]], now)
                    strangers = [x for x in scored if x[1] <= self.cfg["visitor_max_m"]
                                 and x[2] < self.cfg["visitor_max_score"]]
                    self.visitors.observe(now, img, strangers, recognised, self.watching(now))
            except Exception as e:
                # Camera gone: never lock on stale info. Retry with backoff.
                self._set("camera offline")
                log(f"camera: {e} - retrying in {backoff}s")
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 60)
                self.last_me = time.time()
                self.mode = "present"
            finally:
                gen.close()
        self.webcam.close()


# ── Tray ────────────────────────────────────────────────────────────────────────

COLOURS = {"present": "#3FB950", "away": "#6E7681", "paused": "#D29922",
           "remote": "#58A6FF", "camera offline": "#F85149", "not enrolled": "#F85149",
           "starting": "#6E7681"}


def tray_image(state: str):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=COLOURS.get(state, "#6E7681"))
    d.ellipse((22, 14, 42, 34), fill="white")            # head
    d.pieslice((14, 34, 50, 70), 180, 360, fill="white")  # shoulders
    return img


def main():
    import cv2
    # Many small images: OpenCV's thread pool costs more than it saves here.
    cv2.setNumThreads(int(os.environ.get("PRESENCE_CV_THREADS", "1")))
    cfg = load_config()
    dry = "--dry-run" in sys.argv
    if "--lock-after" in sys.argv:
        cfg["lock_after_s"] = float(sys.argv[sys.argv.index("--lock-after") + 1])
    pres = Presence(cfg, dry)

    import pystray
    icon = pystray.Icon("desk_presence", tray_image("starting"), "Desk presence")

    def sit_line(_i=None):
        seated = f"seated {fmt_min(pres.seated_s())}" if pres.seated_since else "not seated"
        return f"{seated} · at desk today {fmt_min(pres.desk_s)}"

    def refresh():
        icon.icon = tray_image(pres.state)
        icon.title = (f"Desk presence: {pres.state}" + (" (dry run)" if dry else "")
                      + f"\n{sit_line()}")[:127]
        icon.update_menu()
    pres.on_change = refresh

    def notify(title, msg):
        try:
            icon.notify(msg, title)
        except Exception as e:
            log(f"notify failed: {e}")
    pres.notify = notify

    def show_chart():
        pres.mood.flush()
        pres.frown_log.flush()
        path = chart()
        if path:
            os.startfile(path)
        else:
            notify("Expression chart", "No expression data yet today.")

    def open_visitors():
        VISITORS.mkdir(exist_ok=True)
        os.startfile(VISITORS)

    def show_report():
        import report
        pres.mood.flush()
        pres.frown_log.flush()
        path = report.build()
        if path:
            os.startfile(path)
        else:
            notify("Weekly report", "No data yet for the last 7 days.")

    # The window (tkinter) lives on the main thread; tray clicks arrive on pystray's
    # thread and are handed over through this queue.
    import queue
    import tkinter as tk
    from window import PresenceWindow
    ui = queue.Queue()
    root = tk.Tk()
    root.withdraw()
    win = PresenceWindow(root, pres, lambda: ui.put(show_chart), lambda: ui.put(open_visitors),
                         icon_image=tray_image("present"), show_report=lambda: ui.put(show_report))

    def pump():
        while True:
            try:
                fn = ui.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:
                log(f"window: {e}")
        root.after(100, pump)

    def quit_(icon_, _item):
        log("quit from the tray (stays off until next logon or a manual start)")
        try:
            QUIT_FLAG.write_text("quit by user")
        except Exception:
            pass
        pres.stop.set()
        icon_.stop()
        ui.put(root.quit)

    icon.menu = pystray.Menu(
        pystray.MenuItem("Open window", lambda: ui.put(win.show), default=True),
        pystray.MenuItem(lambda _i: f"Status: {pres.state}", None, enabled=False),
        pystray.MenuItem(sit_line, None, enabled=False),
        pystray.MenuItem(lambda _i: f"Expression today: {pres.mood.summary()}", None,
                         enabled=False),
        pystray.MenuItem(lambda _i: f"Frowning today: {pres.frown_log.summary()}", None,
                         enabled=False, visible=lambda _i: pres.brow.ready),
        pystray.MenuItem("Pause 30 min", lambda: pres.pause(1800)),
        pystray.MenuItem(lambda _i: "Resume" if pres.paused_until else "Pause",
                         lambda: pres.resume() if pres.paused_until else pres.pause()),
        pystray.MenuItem("Webcam (OBS Virtual Camera)", lambda: pres.toggle_webcam(),
                         checked=lambda _i: pres.webcam_on),
        pystray.MenuItem("Auto-framing", lambda: pres.toggle_framing(),
                         checked=lambda _i: pres.framing_on, enabled=lambda _i: pres.webcam_on),
        pystray.MenuItem("Hand gestures (play/pause, next, previous)",
                         lambda: pres.toggle_gestures(), checked=lambda _i: pres.gestures_on),
        pystray.MenuItem("Expression log", lambda: pres.toggle_mood(),
                         checked=lambda _i: pres.mood_on),
        pystray.MenuItem("Expression chart (today)", show_chart),
        pystray.MenuItem("Weekly report", lambda: ui.put(show_report)),
        pystray.MenuItem(lambda _i: "Open-mouth reminder" + ("" if pres.mouth.ready
                                                             else " (calibrate first)"),
                         lambda: pres.toggle_mouth(), checked=lambda _i: pres.mouth_on,
                         enabled=lambda _i: pres.mouth.ready),
        pystray.MenuItem("Calibrate mouth...", lambda: pres.start_calibration("mouth")),
        pystray.MenuItem(lambda _i: "Frown reminder" + ("" if pres.brow.ready
                                                        else " (calibrate first)"),
                         lambda: pres.toggle_frown(), checked=lambda _i: pres.frown_on,
                         enabled=lambda _i: pres.brow.ready),
        pystray.MenuItem("Calibrate frown...", lambda: pres.start_calibration("brow")),
        pystray.MenuItem("Visitor log", lambda: pres.toggle_visitors(),
                         checked=lambda _i: pres.visitors_on),
        pystray.MenuItem("Visitor photos", open_visitors),
        pystray.MenuItem("Open log", lambda: os.startfile(LOG)),
        pystray.MenuItem("Quit", quit_),
    )
    def run_logged():
        try:
            pres.run()
        except Exception:
            import traceback
            log("presence thread crashed:\n" + traceback.format_exc())
            pres._set("camera offline")
    threading.Thread(target=run_logged, daemon=True).start()

    # The desktop shortcut (presence.py --window) signals this event when we're
    # already running: show the window.
    show_ev = kernel32.CreateEventW(None, False, False, "Local\\StopwatchDeskPresenceShow")

    def wait_show():
        while not pres.stop.is_set():
            if kernel32.WaitForSingleObject(show_ev, 1000) == 0:
                ui.put(win.show)
    threading.Thread(target=wait_show, daemon=True).start()
    icon.run_detached()
    if "--window" in sys.argv:
        ui.put(win.show)
    root.after(100, pump)
    root.mainloop()
    pres.stop.set()
    try:
        icon.stop()
    except Exception:
        pass


if __name__ == "__main__":
    # pythonw has no console: make every way of exiting visible in the log.
    log(f"launch (pid {os.getpid()})")
    try:
        main()
    except SystemExit as e:
        log(f"exit: {e.code}")
        raise
    except BaseException:
        import traceback
        log("crashed:\n" + traceback.format_exc())
        raise
