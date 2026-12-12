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
  * When you leave: also pauses whatever media is playing (never touches Zoom).
  * Expression log: your facial expression each minute -> mood/<date>.csv + chart.
  * Open-mouth reminder: after calibrating your mouth (tray), reminds you when your
    mouth stays open for ~30 s.
  * Visitor log: while you're away, an unknown face close to the desk is photographed
    to visitors/<date>/; you're told when you come back. Photos deleted after 30 days.

Run:  pythonw presence.py            (tray icon; Startup shortcut does this)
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

from common import (HERE, LOG, STATE, VISITORS, WEBCAM_FPS, WEBCAM_H, WEBCAM_W, FaceEngine,
                    face_distance_m, load_config, load_embeddings, match_score, oak_frames)
from expressions import (MOOD, ExpressionModel, MoodLog, MouthModel, MouthWatch, align,
                         chart)
from framing import Framer
from gestures import HandGestures

WATCH_NOTIFY = HERE.parent / "bridge" / "notify.json"    # the bridge buzzes the StopWatch

user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
kernel32.SetThreadExecutionState.argtypes = [wt.DWORD]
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


def single_instance() -> bool:
    kernel32.CreateMutexW(None, False, "Local\\StopwatchDeskPresence")
    return kernel32.GetLastError() != 183                    # ERROR_ALREADY_EXISTS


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
        self.mouth = MouthModel()
        self.mouth_watch = MouthWatch(cfg["mouth_open_s"], cfg["mouth_remind_gap_min"])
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

    # Mouth calibration, guided by voice: close / open / close / open, ~5 s each.
    # Alternating keeps the model from learning "early vs late" (head pose, light)
    # instead of your mouth. Samples start ~1.5 s after each instruction.
    CAL = [("say_closed1", 3.0), ("closed1", 4.5), ("say_open1", 1.5), ("open1", 4.5),
           ("say_closed2", 1.5), ("closed2", 4.5), ("say_open2", 1.5), ("open2", 4.5)]
    SAY = {"say_closed1": "Mouth calibration. Close your mouth.",
           "say_open1": "Open your mouth.",
           "say_closed2": "Close.",
           "say_open2": "Open.",
           None: "Done."}

    def start_calibration(self):
        if self.calib or self.state != "present":
            self.notify("Mouth calibration", "Can't start now - sit at the desk first.")
            return
        self.calib = {"start": time.time(), "phase": None, "closed": [], "open": []}
        log("mouth calibration: started")
        self.notify("Mouth calibration (20 s)",
                    "Face the screen and follow the voice: close your mouth, then open it.")

    def _calibrate(self, now, crop):
        c = self.calib
        t = now - c["start"]
        phase, end = None, 0
        for name, dur in self.CAL:
            end += dur
            if t < end:
                phase = name
                break
        if phase != c["phase"]:
            c["phase"] = phase
            if phase in self.SAY:
                say(self.SAY[phase])
        if phase and phase[:-1] in ("closed", "open") and crop is not None:
            c[phase[:-1]].append(crop)
        if phase is None:
            self.calib = None
            threading.Thread(target=self._train_mouth, args=(c["closed"], c["open"]),
                             daemon=True).start()

    def _train_mouth(self, closed, opened):
        try:
            ok, msg = MouthModel.train(closed, opened)
        except Exception as e:
            ok, msg = False, f"error: {e}"
        log(f"mouth calibration: {'done' if ok else 'failed'} - {msg}")
        if ok:
            self.mouth = MouthModel()
            self.notify("Mouth calibration done", f"Open-mouth reminder is ready ({msg}).")
        else:
            self.notify("Mouth calibration didn't work",
                        f"{msg}. Try again: keep facing the screen, clearly closed vs open.")
        self.on_change()

    def _face_analysis(self, now, img, me_face):
        """Expression log, mouth calibration / reminder, for your recognised face."""
        crop = align(img, me_face) if me_face is not None else None
        if self.calib:
            self._calibrate(now, crop)
            return
        if crop is None:
            self.mouth_watch.feed(now, None)
            return
        if self.mood_on:
            self.mood.add(now, self.fer.probs(crop))
        if self.mouth_on and self.mouth.ready and self.state == "present":
            p = self.mouth.p_open(crop)
            if self.mouth_watch.feed(now, p):
                log("mouth: open for a while -> reminder")
                self.notify("Mouth open", "Your mouth has been open for a while - "
                            "close it and breathe through your nose.")
                watch_notify("Close your mouth")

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
            elif now >= self.next_remind:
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
            if self.cfg["pause_media"]:
                threading.Thread(target=pause_media, daemon=True).start()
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
        db = load_embeddings()
        if db is None:
            log("no face enrolled - run enroll.py first")
            self._set("not enrolled")
            return
        thr, max_d = self.cfg["match_threshold"], self.cfg["max_distance_m"]
        log(f"started: {len(db)} signatures, lock after {self.cfg['lock_after_s']}s"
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
                    scored = []                  # (face, distance m, similarity to you)
                    for f in faces[:3]:
                        d = face_distance_m(f, fx)
                        if d <= max_d:
                            scored.append((f, d, match_score(db, eng.embed(img, f))))
                    me = [x for x in scored if x[2] >= thr]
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
    if not single_instance():
        sys.exit("already running")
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
        path = chart()
        if path:
            os.startfile(path)
        else:
            notify("Expression chart", "No expression data yet today.")

    def open_visitors():
        VISITORS.mkdir(exist_ok=True)
        os.startfile(VISITORS)

    def quit_(icon_, _item):
        pres.stop.set()
        icon_.stop()

    icon.menu = pystray.Menu(
        pystray.MenuItem(lambda _i: f"Status: {pres.state}", None, enabled=False),
        pystray.MenuItem(sit_line, None, enabled=False),
        pystray.MenuItem(lambda _i: f"Expression today: {pres.mood.summary()}", None,
                         enabled=False),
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
        pystray.MenuItem(lambda _i: "Open-mouth reminder" + ("" if pres.mouth.ready
                                                             else " (calibrate first)"),
                         lambda: pres.toggle_mouth(), checked=lambda _i: pres.mouth_on,
                         enabled=lambda _i: pres.mouth.ready),
        pystray.MenuItem("Calibrate mouth...", lambda: pres.start_calibration()),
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
    icon.run()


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
