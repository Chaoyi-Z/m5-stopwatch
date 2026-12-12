"""Hand gestures from the OAK-D depth camera -> Windows media keys (Spotify, YouTube, ...).

No hand model: a "hand" is anything held clearly closer to the camera than you are
(default: nearer than 45 cm, and at least 20 cm in front of your face). That keeps
typing, drinking and leaning back from triggering anything.

  hold still ~0.8 s     -> play / pause
  swipe to your right   -> next track
  swipe to your left    -> previous track

Each gesture fires once; take your hand away before the next one.
"""
import ctypes
import time
from collections import deque

import cv2
import numpy as np

KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x1, 0x2
VK = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1}


def press_media_key(action: str):
    vk = VK[action]
    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)


class HandGestures:
    HOLD_S = 0.8           # hand still this long -> play/pause
    HOLD_SPAN = 0.08       # "still" = centre moved less than this (fraction of frame)
    SWIPE_WIN_S = 0.7      # a swipe must cover SWIPE_DIST within this window
    SWIPE_DIST = 0.22      # fraction of frame width
    GONE_S = 0.35          # hand absent this long -> ready for the next gesture
    SETTLE_S = 0.35        # ignore movement this long after the hand appears (raising
                           # your arm towards the camera is not a swipe)
    REVERSE_S = 3.5        # after a swipe, ignore the opposite swipe (bringing the hand back)
    MIN_AREA = 0.02        # blob must cover this fraction of the frame

    def __init__(self, near_m: float = 0.45, on_gesture=None, on_hand=None, on_note=None):
        self.near_mm = near_m * 1000
        self.face_m = None             # updated by presence: your distance, if known
        self.on_gesture = on_gesture or (lambda a: None)
        self.on_hand = on_hand or (lambda mm: None)   # a hand appeared (for the log)
        self.on_note = on_note or (lambda msg: None)  # hand left without a gesture
        self.enabled = lambda: True    # presence gates this (only while you're present)
        self.track = deque()           # (t, x, y) of the hand, normalised 0..1
        self.seen_at = 0.0
        self.entered_at = 0.0
        self.last_swipe = (0.0, None)  # (time, action)
        self.armed = True
        self.exit_checked = False
        self.kernel = np.ones((5, 5), np.uint8)

    def _hand(self, z: np.ndarray):
        """(x, y, depth mm) of the nearest big blob, x/y normalised, or None."""
        h, w = z.shape
        near = self.near_mm
        if self.face_m:
            near = min(near, (self.face_m - 0.20) * 1000)
        if near < 180:
            return None
        mask = ((z > 150) & (z < near)).astype(np.uint8)
        mask[int(h * 0.8):] = 0        # bottom of view: desk edge, arms on the keyboard
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self.kernel)
        n, labels, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
        if n <= 1:
            return None
        i = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        if stats[i, cv2.CC_STAT_AREA] < self.MIN_AREA * h * w:
            return None
        return cents[i][0] / w, cents[i][1] / h, float(np.median(z[labels == i]))

    def feed(self, z: np.ndarray, now: float = None):
        """z: depth frame in millimetres (uint16)."""
        now = now or time.time()
        if not self.enabled():
            self.track.clear()
            self.armed = True
            return
        c = self._hand(z)
        if c is None:
            if self.track and self.armed and not self.exit_checked:
                # Hand just left: judge the swipe by its last moments, which is the
                # real swipe (raising the arm happens at the start, not the end).
                self.exit_checked = True
                last = self.track[-1][0]
                res = self._swipe([p for p in self.track if last - p[0] <= self.SWIPE_WIN_S], now)
                x_end = self.track[-1][1]
                # A swipe leaves through the side it's heading to; pulling the hand
                # straight back leaves from the middle and isn't a swipe.
                if res and not ((res[0] == "next" and x_end < 0.3)
                                or (res[0] == "previous" and x_end > 0.7)):
                    res = None
                if res:
                    self._fire(*res, now)
                else:
                    t0, x0, _ = self.track[0]
                    self.on_note(f"no gesture: hand x {x0:.2f} -> {x_end:.2f} "
                                 f"over {last - t0:.2f}s")
            if now - self.seen_at > self.GONE_S:
                self.track.clear()
                self.armed = True
                self.exit_checked = False
            return
        self.exit_checked = False
        if not self.track:
            self.entered_at = now
            if self.armed:
                self.on_hand(c[2])
        self.seen_at = now
        self.track.append((now, c[0], c[1]))
        while self.track and now - self.track[0][0] > max(self.HOLD_S, self.SWIPE_WIN_S) + 0.2:
            self.track.popleft()
        if not self.armed:
            return
        res = self._classify(now)
        if res:
            self._fire(*res, now)

    def _fire(self, action, detail, now):
        self.armed = False
        self.track.clear()
        if action != "play_pause":
            self.last_swipe = (now, action)
        try:
            press_media_key(action)
        finally:
            self.on_gesture(f"{action} ({detail})")

    def _swipe(self, pts, now):
        if len(pts) < 3:
            return None
        dx = pts[-1][1] - pts[0][1]
        dy = pts[-1][2] - pts[0][2]
        if abs(dx) < self.SWIPE_DIST or abs(dx) < 1.5 * abs(dy):
            return None
        # The camera faces you, so your right is the image's left.
        action = "next" if dx < 0 else "previous"
        t, last = self.last_swipe
        if last and last != action and now - t < self.REVERSE_S:
            return None                  # the return stroke of the previous swipe
        return action, f"dx {dx:+.2f} in {pts[-1][0] - pts[0][0]:.2f}s"

    def _classify(self, now: float):
        # Swipe that stays in view: only count movement after the hand has settled.
        res = self._swipe([p for p in self.track if now - p[0] <= self.SWIPE_WIN_S
                           and p[0] >= self.entered_at + self.SETTLE_S], now)
        if res:
            return res
        held = [p for p in self.track if now - p[0] <= self.HOLD_S]
        if held and now - self.track[0][0] >= self.HOLD_S and len(held) >= 5:
            xs, ys = [p[1] for p in held], [p[2] for p in held]
            if max(xs) - min(xs) < self.HOLD_SPAN and max(ys) - min(ys) < self.HOLD_SPAN:
                return "play_pause", f"held {now - self.track[0][0]:.1f}s"
        return None
