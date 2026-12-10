# Desk presence (OAK-D Pro PoE)

Locks Windows and turns the displays off when you leave the desk; turns the displays
back on when the OAK-D sees **your** face. It never unlocks Windows: you sign in as usual.

| Situation | What happens |
|---|---|
| Your face not seen **and** no keyboard/mouse for 2 min | Lock Windows, displays off |
| Your face recognised again (within 1.5 m) | Displays on (lock screen) |
| Someone else's face | Ignored: doesn't keep it awake or wake it |
| Remote Desktop session, camera offline, or paused | Does nothing |

## Setup

1. Camera: USB-Ethernet adapter → PoE injector (LAN in / PoE out) → OAK-D. It answers at 169.254.1.222.
2. `pip install depthai opencv-python pystray pillow`
3. Models (not in git) in `presence/models/`, from github.com/opencv/opencv_zoo:
   `face_detection_yunet_2023mar.onnx`, `face_recognition_sface_2021dec.onnx`
4. Enroll: `python enroll.py`. Sit at the desk and move your head slightly for ~15 s.
   Add more later with `python enroll.py --add` (glasses, different lighting).

## Run

```
pythonw presence.py               # tray icon (green = present, grey = away, amber = paused)
python  presence.py --dry-run     # log what it would do, never lock
```

Tray menu: **Pause 30 min**, **Pause / Resume**, **Open log**, **Quit**.
Log: `presence/presence.log` (state changes only).

Settings: create `presence/config.json` to override any of
`lock_after_s` (120), `max_distance_m` (1.5), `match_threshold` (0.40), `wake_hits` (2),
`lock`, `displays_off`, `wake_displays` (all true).

## Webcam (virtual camera)

The OAK-D is a network camera, so Windows apps can't see it directly. Tick
**Webcam (OBS Virtual Camera)** in the tray menu and the app also streams 1280×720 @ 30 fps
to "OBS Virtual Camera", which Camera / Teams / Zoom can select.

- Needs OBS Studio installed (it provides the driver; OBS itself doesn't have to run) and
  `pip install pyvirtualcam`.
- It's a separate stream on its own thread: presence detection is unaffected, and a
  webcam error only turns the webcam off. The choice is remembered (`state.json`).
- Cost while on: ~390 Mbit/s on the camera link and ~0.8 CPU core. Turn it off when not on a call.

## Privacy

Frames are processed in memory and never saved. Enrollment stores only 128-number face
signatures in `presence/face_db/me.npy`, which stays on this PC and is gitignored.
Delete that folder to forget your face.
