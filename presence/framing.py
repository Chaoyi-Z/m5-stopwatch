"""Auto-framing for the virtual webcam: a smooth digital pan/zoom that keeps the
people at the desk framed head-and-shoulders.

The camera sends 2560x1440 MJPEG; each frame is cropped around the faces and scaled
to 1280x720 (up to 2x zoom with no upscaling). Face positions come from presence's
5 fps face detection; the crop glides toward them (no jitter: small moves are
ignored), and drifts back to the full view when nobody is there.
"""
import math
import threading
import time

import cv2
import numpy as np

SRC_W, SRC_H = 2560, 1440          # camera stream (16:9, same view as the face stream)
OUT_W, OUT_H = 1280, 720

MAX_ZOOM = 2.0                     # crop at least half the frame
FACE_SCALE = 3.0                   # crop height = this x face height (head + shoulders)
EYE_LINE = 0.40                    # face centre this far down the crop
DEADZONE = 0.06                    # ignore target moves smaller than this (fraction of frame)
TAU_S = 0.7                        # glide time constant
EMPTY_S = 4.0                      # nobody seen this long -> zoom back out


def bgr_to_nv12(bgr: np.ndarray) -> np.ndarray:
    h, w = bgr.shape[:2]
    i420 = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420)
    nv12 = np.empty((h * 3 // 2, w), np.uint8)
    nv12[:h] = i420[:h]
    uv = nv12[h:].reshape(h // 2, w // 2, 2)
    uv[..., 0] = i420[h:h + h // 4].reshape(h // 2, w // 2)
    uv[..., 1] = i420[h + h // 4:].reshape(h // 2, w // 2)
    return nv12


class Framer:
    def __init__(self):
        self.lock = threading.Lock()
        self.target = (0.5, 0.5, 1.0)      # crop centre x, y and size (fractions of frame)
        self.cur = list(self.target)
        self.last_face = 0.0
        self.last_t = time.time()

    def update(self, boxes, now=None):
        """boxes: [(x, y, w, h)] of faces to keep in frame, as fractions of the frame."""
        now = now or time.time()
        if not boxes:
            if now - self.last_face > EMPTY_S:
                with self.lock:
                    self.target = (0.5, 0.5, 1.0)
            return
        self.last_face = now
        x0 = min(b[0] for b in boxes)
        y0 = min(b[1] for b in boxes)
        x1 = max(b[0] + b[2] for b in boxes)
        y1 = max(b[1] + b[3] for b in boxes)
        fh = max(b[3] for b in boxes)
        # Size: head-and-shoulders for the tallest face, and wide enough for everyone.
        s = max(fh * FACE_SCALE, (x1 - x0) * 1.6, (y1 - y0) + fh * 2.5)
        s = min(1.0, max(1.0 / MAX_ZOOM, s))
        cx = (x0 + x1) / 2
        cy = (y0 + y1) / 2 - EYE_LINE * s + s / 2
        cx = min(1 - s / 2, max(s / 2, cx))
        cy = min(1 - s / 2, max(s / 2, cy))
        with self.lock:
            tx, ty, ts = self.target
            if (abs(cx - tx) > DEADZONE * ts or abs(cy - ty) > DEADZONE * ts
                    or abs(s - ts) > DEADZONE * 1.5):
                self.target = (cx, cy, s)

    def _step(self):
        now = time.time()
        dt, self.last_t = min(now - self.last_t, 0.5), now
        k = 1 - math.exp(-dt / TAU_S)
        with self.lock:
            t = self.target
        for i in range(3):
            self.cur[i] += (t[i] - self.cur[i]) * k
        return self.cur

    def render(self, bgr: np.ndarray) -> np.ndarray:
        """Crop + scale one camera frame; returns 1280x720 NV12 (for OBS Virtual Camera)."""
        cx, cy, s = self._step()
        h, w = bgr.shape[:2]
        cw, ch = int(w * s) & ~1, int(h * s) & ~1
        x = int(min(w - cw, max(0, cx * w - cw / 2)))
        y = int(min(h - ch, max(0, cy * h - ch / 2)))
        crop = bgr[y:y + ch, x:x + cw]
        interp = cv2.INTER_AREA if cw > OUT_W else cv2.INTER_LINEAR
        return bgr_to_nv12(cv2.resize(crop, (OUT_W, OUT_H), interpolation=interp))
