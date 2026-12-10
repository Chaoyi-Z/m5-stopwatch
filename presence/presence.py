"""Desk presence with the OAK-D Pro: lock Windows and turn the displays off when you
leave, wake the displays when it sees *your* face again.

  * "Away" = your enrolled face not seen AND no keyboard/mouse input for lock_after_s
    (default 2 min). Then: lock Windows, displays off.
  * "Back" = your face recognised (2 of the last 4 frames, within 1.5 m). Then: displays
    on, showing the lock screen. It NEVER unlocks Windows - you sign in as usual.
  * Other people's faces neither keep it awake nor wake it.
  * Does nothing while: paused from the tray, the camera is offline, or you're using
    the PC over Remote Desktop (locking would drop the RDP session).

Run:  pythonw presence.py            (tray icon; Startup shortcut does this)
      python  presence.py --dry-run  (log what it would do, don't lock / blank)
      python  presence.py --lock-after 30
"""
import ctypes
import ctypes.wintypes as wt
import json
import sys
import threading
import time
from collections import deque

from common import (LOG, STATE, WEBCAM_FPS, WEBCAM_H, WEBCAM_W, FaceEngine,
                    face_distance_m, load_config, load_embeddings, match_score, oak_frames)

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
        self.webcam_on = bool(load_state().get("webcam", False))
        self.rebuild = False             # camera pipeline must be rebuilt (webcam toggled)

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
        if self.paused:
            self._set("paused")
            return
        if not on_local_console():
            self.last_me = now           # don't count remote time as "away"
            self._set("remote")
            return
        idle = idle_seconds()
        last_active = max(self.last_me, now - idle)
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
            elif idle < 3:
                self.mode = "present"    # signed in / used without being seen
                log("back: keyboard/mouse input")
        self._set(self.mode)

    def run(self):
        eng = FaceEngine()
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
            sink = self.webcam.send if self.webcam_on else None
            if sink is None:
                self.webcam.close()          # apps see the "camera off" placeholder
            gen = oak_frames(self.cfg["fps"], webcam_sink=sink)
            try:
                for img, fx in gen:
                    if self.stop.is_set():
                        return
                    if self.rebuild:
                        break                # webcam toggled: reopen with/without it
                    backoff = 2
                    recognised = False
                    faces = eng.faces(img)
                    for f in faces[:3]:
                        if face_distance_m(f, fx) > max_d:
                            continue
                        if match_score(db, eng.embed(img, f)) >= thr:
                            recognised = True
                            break
                    self.step(recognised, time.time(), len(faces))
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
    cfg = load_config()
    dry = "--dry-run" in sys.argv
    if "--lock-after" in sys.argv:
        cfg["lock_after_s"] = float(sys.argv[sys.argv.index("--lock-after") + 1])
    pres = Presence(cfg, dry)

    import pystray
    icon = pystray.Icon("desk_presence", tray_image("starting"), "Desk presence")

    def refresh():
        icon.icon = tray_image(pres.state)
        icon.title = f"Desk presence: {pres.state}" + (" (dry run)" if dry else "")
        icon.update_menu()
    pres.on_change = refresh

    def quit_(icon_, _item):
        pres.stop.set()
        icon_.stop()

    icon.menu = pystray.Menu(
        pystray.MenuItem(lambda _i: f"Status: {pres.state}", None, enabled=False),
        pystray.MenuItem("Pause 30 min", lambda: pres.pause(1800)),
        pystray.MenuItem(lambda _i: "Resume" if pres.paused_until else "Pause",
                         lambda: pres.resume() if pres.paused_until else pres.pause()),
        pystray.MenuItem("Webcam (OBS Virtual Camera)", lambda: pres.toggle_webcam(),
                         checked=lambda _i: pres.webcam_on),
        pystray.MenuItem("Open log", lambda: __import__("os").startfile(LOG)),
        pystray.MenuItem("Quit", quit_),
    )
    threading.Thread(target=pres.run, daemon=True).start()
    icon.run()


if __name__ == "__main__":
    main()
