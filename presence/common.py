"""Shared pieces for desk presence: paths, settings, the OAK-D camera, face models.

Privacy: frames are processed in memory. What is stored, all on this PC and gitignored:
face_db/me.npy (128-number face signatures from enroll.py) and, if the visitor log is
on, photos in visitors/ of unknown faces at your desk while you're away.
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
STATE = HERE / "state.json"          # remembers tray toggles + today's desk time
VISITORS = HERE / "visitors"         # photos of unknown faces at the desk while you're away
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
    "pause_media": True,       # pause Spotify/videos when you leave (never touches Zoom)
    "pause_media_after_s": 30, # ...after this long without your face or keyboard/mouse
    "framing_max_m": 1.2,      # auto-framing keeps faces this close in the picture
    # sit timer
    "sit_remind": True,        # stand-up reminders on/off
    "sit_remind_min": 50,      # remind you to stand up after this long at the desk
    "sit_repeat_min": 10,      # ...and again every this many minutes after that
    "sit_break_s": 120,        # gone (no face, no input) this long = a break, timer resets
    "sit_notify_watch": True,  # also buzz the StopWatch
    # hand gestures (media keys)
    "gesture_near_m": 0.45,    # a hand must be nearer than this (and 20 cm nearer than you)
    # visitor log
    "visitor_max_m": 1.0,      # an unknown face this close counts as "at your desk"
    "visitor_max_score": 0.25, # ...and clearly not you (well below match_threshold)
    "visitor_keep_days": 30,   # delete visitor photos older than this
    # expression log + open-mouth reminder
    "mouth_open_s": 30,        # mouth open for most of this long -> reminder
    "mouth_remind_gap_min": 10,  # at most one reminder per this many minutes
    "frown_s": 60,             # frowning for 70% of this long -> reminder
    "frown_remind_gap_min": 15,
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


DEPTH_FPS = 15


def oak_frames(fps: float, stall_s: float = 5.0, webcam_sink=None, depth_sink=None,
               webcam_mjpeg: bool = False):
    """Yield (bgr_frame, fx) from the OAK-D colour camera for face detection. Raises
    RuntimeError if the stream stalls, so callers can reconnect.

    Optional side streams, each read on its own thread so the face stream never waits
    on them (errors in a sink stay in that thread):
      webcam_sink(dai.ImgFrame)  - 720p30 NV12 colour, for the virtual webcam; with
                                   webcam_mjpeg, 1440p30 MJPEG (EncodedFrame) instead,
                                   for auto-framing on the PC
      depth_sink(np.ndarray)     - 15 fps depth in mm (uint16), for hand gestures"""
    import threading
    import depthai as dai
    with dai.Pipeline() as p:
        dev = p.getDefaultDevice()
        cam = p.create(dai.node.Camera).build(dai.CameraBoardSocket.CAM_A)
        q = cam.requestOutput((W, H), dai.ImgFrame.Type.BGR888i, fps=fps) \
               .createOutputQueue(maxSize=2, blocking=False)
        side = []                            # (queue, handler)
        if webcam_sink is not None and webcam_mjpeg:
            from framing import SRC_H, SRC_W
            src = cam.requestOutput((SRC_W, SRC_H), dai.ImgFrame.Type.NV12, fps=WEBCAM_FPS)
            enc = p.create(dai.node.VideoEncoder).build(
                src, frameRate=WEBCAM_FPS, profile=dai.VideoEncoderProperties.Profile.MJPEG,
                quality=85)
            wq = enc.out.createOutputQueue(maxSize=2, blocking=False)
            side.append((wq, webcam_sink))
        elif webcam_sink is not None:
            wq = cam.requestOutput((WEBCAM_W, WEBCAM_H), dai.ImgFrame.Type.NV12, fps=WEBCAM_FPS) \
                    .createOutputQueue(maxSize=2, blocking=False)
            side.append((wq, webcam_sink))
        if depth_sink is not None:
            st = p.create(dai.node.StereoDepth).build(
                autoCreateCameras=True, size=(640, 400), fps=DEPTH_FPS)
            st.setExtendedDisparity(True)    # sees down to ~15 cm (a hand near the camera)
            st.setSubpixel(False)
            st.setLeftRightCheck(True)
            # The median filter's memory, on top of a 1440p webcam stream, can exhaust the
            # camera and crash it; hand detection doesn't need it.
            st.initialConfig.setMedianFilter(dai.StereoDepthConfig.MedianFilter.MEDIAN_OFF)
            dq = st.depth.createOutputQueue(maxSize=2, blocking=False)
            side.append((dq, lambda f: depth_sink(f.getFrame())))
        try:
            fx = dev.readCalibration().getCameraIntrinsics(dai.CameraBoardSocket.CAM_A, W, H)[0][0]
        except Exception:
            fx = W / 2 / np.tan(np.radians(69 / 2))
        p.start()

        done = threading.Event()

        def pump(sq, handler):
            while not done.is_set() and p.isRunning():
                f = sq.tryGet()
                if f is None:
                    time.sleep(0.005)
                    continue
                try:
                    handler(f)
                except Exception:
                    pass                     # handlers deal with/log their own errors
        threads = [threading.Thread(target=pump, args=a, daemon=True) for a in side]
        for t in threads:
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
            for t in threads:
                t.join(timeout=2)
