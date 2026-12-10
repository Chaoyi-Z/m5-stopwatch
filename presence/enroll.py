"""Enroll your face for desk presence.

Sit in front of the OAK-D, look at the screen, and slowly turn your head a little
left/right/up/down while it collects samples. Only 128-number face signatures are
saved (face_db/me.npy, local and gitignored) - never images.

    python enroll.py           # new enrollment (replaces the old one)
    python enroll.py --add     # add samples, e.g. with glasses or different lighting
"""
import sys
import time

import numpy as np

from common import EMB_FILE, FACE_DB, FaceEngine, face_distance_m, oak_frames

TARGET = 30          # samples to collect
GAP_S = 0.3          # min time between samples
TIMEOUT_S = 60


def main():
    add = "--add" in sys.argv
    eng = FaceEngine()
    samples, last, t0 = [], 0.0, time.time()
    print("Look at the screen and slowly move your head a little in each direction...")
    for img, fx in oak_frames(fps=10):
        if time.time() - t0 > TIMEOUT_S:
            break
        faces = eng.faces(img)
        if len(faces) != 1:
            continue                               # need exactly one face in view
        f = faces[0]
        if f[-1] < 0.9 or face_distance_m(f, fx) > 1.5:
            continue
        if time.time() - last < GAP_S:
            continue
        last = time.time()
        samples.append(eng.embed(img, f))
        print(f"  sample {len(samples)}/{TARGET}  ({face_distance_m(f, fx):.2f} m)", flush=True)
        if len(samples) >= TARGET:
            break
    if len(samples) < 10:
        sys.exit(f"Only got {len(samples)} good samples - check lighting / camera angle and retry.")

    new = np.stack(samples).astype(np.float32)
    if add and EMB_FILE.exists():
        new = np.concatenate([np.load(EMB_FILE), new])
    FACE_DB.mkdir(exist_ok=True)
    np.save(EMB_FILE, new)
    sims = new @ new.T
    off = sims[~np.eye(len(new), dtype=bool)]
    print(f"Saved {len(new)} face signatures to {EMB_FILE}")
    print(f"Self-similarity: median {np.median(off):.2f}, min {off.min():.2f} "
          f"(match threshold is 0.40)")


if __name__ == "__main__":
    main()
