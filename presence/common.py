"""Shared pieces for desk presence: paths, settings, the OAK-D colour camera, face models.

Privacy: frames are processed in memory and never saved. The only thing stored is
face_db/me.npy (128-number face signatures from enroll.py), which stays on this PC
and is gitignored.
"""
import json
import time
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
MODELS = HERE / "models"
FACE_DB = HERE / "face_db"
EMB_FILE = FACE_DB / "me.npy"
CONFIG = HERE / "config.json"
STATE = HERE / "state.json"          # remembers tray toggles (webcam on/off)
LOG = HERE / "presence.log"

W, H = 960, 540                      # colour frame size used for detection

DEFAULTS = {
    "lock_after_s": 120,       # none of: your face / keyboard / mouse for this long -> lock + displays off
    "wake_hits": 2,            # you recognised in this many of the last 4 frames -> wake displays
    "match_threshold": 0.40,   # SFace cosine similarity (OpenCV suggests 0.363; a bit stricter)
    "max_distance_m": 1.5,     # ignore faces farther away (someone walking past)
    "fps": 5,
    "lock": True,              # lock Windows when you leave
    "displays_off": True,      # turn the displays off when you leave
    "wake_displays": True,     # turn them back on when it sees you
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG.read_text()))
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"config.json ignored ({e})")
    return cfg


class FaceEngine:
    """YuNet face detector + SFace face recogniser (OpenCV, runs on the CPU)."""

    def __init__(self):
        self.det = cv2.FaceDetectorYN.create(
            str(MODELS / "face_detection_yunet_2023mar.onnx"), "", (W, H), 0.8, 0.3, 50)
        self.rec = cv2.FaceRecognizerSF.create(
            str(MODELS / "face_recognition_sface_2021dec.onnx"), "")

    def faces(self, img) -> list:
        """Detected faces, largest first. Each row: x,y,w,h, 5 landmarks (x,y), score."""
        h, w = img.shape[:2]
        self.det.setInputSize((w, h))
        _, f = self.det.detect(img)
        if f is None:
            return []
        return sorted(f, key=lambda r: -r[2] * r[3])

    def embed(self, img, face) -> np.ndarray:
        crop = self.rec.alignCrop(img, face)
        e = self.rec.feature(crop).flatten().astype(np.float32)
        return e / (np.linalg.norm(e) + 1e-9)


def face_distance_m(face, fx: float) -> float:
    """Rough distance from the camera using the gap between the eyes (~63 mm)."""
    eye_px = float(np.hypot(face[4] - face[6], face[5] - face[7]))
    return fx * 0.063 / eye_px if eye_px > 1 else 99.0


def load_embeddings():
    try:
        e = np.load(EMB_FILE)
        return e / (np.linalg.norm(e, axis=1, keepdims=True) + 1e-9)
    except FileNotFoundError:
        return None


def match_score(emb_db: np.ndarray, e: np.ndarray) -> float:
    """Best cosine similarity between a face and the enrolled signatures."""
    return float(np.max(emb_db @ e))


WEBCAM_W, WEBCAM_H, WEBCAM_FPS = 1280, 720, 30


def oak_frames(fps: float, stall_s: float = 5.0, webcam_sink=None):
    """Yield (bgr_frame, fx) from the OAK-D colour camera for face detection. Raises
    RuntimeError if the stream stalls, so callers can reconnect.

    webcam_sink: optional callable(dai.ImgFrame). If given, a second, independent 720p30
    stream is read on its own thread and handed to it (the virtual webcam). The face
    stream never waits on it, and errors in the sink stay in that thread."""
    import threading
    import depthai as dai
    with dai.Pipeline() as p:
        dev = p.getDefaultDevice()
        cam = p.create(dai.node.Camera).build(dai.CameraBoardSocket.CAM_A)
        q = cam.requestOutput((W, H), dai.ImgFrame.Type.BGR888i, fps=fps) \
               .createOutputQueue(maxSize=2, blocking=False)
        wq = None
        if webcam_sink is not None:
            wq = cam.requestOutput((WEBCAM_W, WEBCAM_H), dai.ImgFrame.Type.NV12, fps=WEBCAM_FPS) \
                    .createOutputQueue(maxSize=2, blocking=False)
        try:
            fx = dev.readCalibration().getCameraIntrinsics(dai.CameraBoardSocket.CAM_A, W, H)[0][0]
        except Exception:
            fx = W / 2 / np.tan(np.radians(69 / 2))
        p.start()

        done = threading.Event()

        def pump():
            while not done.is_set() and p.isRunning():
                f = wq.tryGet()
                if f is None:
                    time.sleep(0.005)
                    continue
                try:
                    webcam_sink(f)           # raw dai.ImgFrame (NV12)
                except Exception:
                    pass                     # sink handles/logs its own errors
        t = threading.Thread(target=pump, daemon=True) if wq is not None else None
        if t:
            t.start()
        try:
            last = time.time()
            while p.isRunning():
                f = q.tryGet()
                if f is None:
                    if time.time() - last > stall_s:
                        raise RuntimeError("camera stream stalled")
                    time.sleep(0.02)
                    continue
                last = time.time()
                yield f.getCvFrame(), fx
            raise RuntimeError("camera pipeline stopped")
        finally:
            done.set()
            if t:
                t.join(timeout=2)
