"""Facial expression log + open-mouth reminder.

Expression: OpenCV Zoo's MobileFaceNet facial-expression model (Apache-2.0) gives
angry / disgust / fearful / happy / neutral / sad / surprised for your face. It reads
your *expression*, not how you feel. Each minute's average goes to mood/<date>.csv
(stays on this PC, gitignored); tray > Expression chart draws today's timeline.

Frown: same idea for your brow (tray > Calibrate frown): tracks how much of the day
you frown, and reminds you to relax your forehead when you frown for most of a minute.

Mouth: a tiny classifier trained on *your* mouth (tray > Calibrate mouth: a voice
says close / open / close / open, ~5 s each), saved to face_db/mouth.npz; the
calibration crops are kept in face_db/mouth_samples.npz for retraining. If your mouth stays open for most of
mouth_open_s (default 30 s), you get a reminder (talking doesn't trigger it: speech
opens and closes the mouth all the time).
"""
import csv
import time
from collections import deque

import cv2
import numpy as np

from common import FACE_DB, HERE, MODELS

NAMES = ["angry", "disgust", "fearful", "happy", "neutral", "sad", "surprised"]
FER_MODEL = MODELS / "facial_expression_recognition_mobilefacenet_2022july.onnx"
MOUTH_FILE = FACE_DB / "mouth.npz"
MOUTH_SAMPLES = FACE_DB / "mouth_samples.npz"     # calibration crops, to retrain offline
MOOD = HERE / "mood"

# 112x112 face template the model was trained with (eyes, nose tip, mouth corners)
_TEMPLATE = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
                      [41.5493, 92.3655], [70.7299, 92.2041]])


def align(img, face) -> np.ndarray:
    """112x112 face crop, aligned with a least-squares similarity transform of the five
    YuNet landmarks onto the template (same as OpenCV Zoo's reference code)."""
    src = np.asarray(face[4:14], np.float64).reshape(5, 2)
    x, y = src[:, 0:1], src[:, 1:2]
    one, zero = np.ones((5, 1)), np.zeros((5, 1))
    A = np.vstack([np.hstack([x, -y, one, zero]), np.hstack([y, x, zero, one])])
    b = np.concatenate([_TEMPLATE[:, 0], _TEMPLATE[:, 1]])
    a, c, tx, ty = np.linalg.lstsq(A, b, rcond=None)[0]
    M = np.array([[a, -c, tx], [c, a, ty]])
    return cv2.warpAffine(img, M, (112, 112))


class ExpressionModel:
    def __init__(self):
        self.net = cv2.dnn.readNet(str(FER_MODEL))

    def probs(self, crop) -> np.ndarray:
        x = (cv2.cvtColor(crop, cv2.COLOR_BGR2RGB).astype(np.float32) / 255 - 0.5) / 0.5
        self.net.setInput(cv2.dnn.blobFromImage(x), "data")
        o = self.net.forward(["label"])[0][0].astype(np.float64)
        e = np.exp(o - o.max())
        return e / e.sum()


class MoodLog:
    """Averages expression probabilities per minute -> mood/<date>.csv."""

    def __init__(self):
        self.minute = None
        self.acc = np.zeros(len(NAMES))
        self.n = 0
        self.today = {}                  # dominant expression -> minutes, today
        self.day = time.strftime("%Y-%m-%d")
        self._load_today()

    def _path(self, day):
        return MOOD / f"{day}.csv"

    def _load_today(self):
        try:
            with open(self._path(self.day), newline="") as f:
                for row in csv.DictReader(f):
                    self.today[row["dominant"]] = self.today.get(row["dominant"], 0) + 1
        except FileNotFoundError:
            pass

    def add(self, now, p):
        m = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
        if m != self.minute:
            self.flush()
            self.minute = m
        self.acc += p
        self.n += 1

    def flush(self):
        if not self.minute or self.n < 10:          # need ~2 s of your face in that minute
            self.acc[:] = 0
            self.n = 0
            return
        day, hm = self.minute.split()
        if day != self.day:
            self.day, self.today = day, {}
        p = self.acc / self.n
        dom = NAMES[int(np.argmax(p))]
        self.today[dom] = self.today.get(dom, 0) + 1
        MOOD.mkdir(exist_ok=True)
        path = self._path(day)
        new = not path.exists()
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "dominant", "samples"] + NAMES)
            w.writerow([hm, dom, self.n] + [f"{v:.3f}" for v in p])
        self.acc[:] = 0
        self.n = 0

    def summary(self) -> str:
        tot = sum(self.today.values())
        if not tot:
            return "no expression data yet today"
        top = sorted(self.today.items(), key=lambda kv: -kv[1])[:3]
        return ", ".join(f"{k} {v * 100 // tot}%" for k, v in top)


def _hog(g: np.ndarray, cell: int = 8, bins: int = 9) -> np.ndarray:
    """Small histogram-of-gradients (edge directions per 8x8 cell, L2-normalised)."""
    g = g.astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=1)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=1)
    mag = np.hypot(gx, gy)
    ang = (np.arctan2(gy, gx) % np.pi) / np.pi * bins
    b = np.minimum(ang.astype(int), bins - 1)
    h, w = g.shape
    ch, cw = h // cell, w // cell
    idx = (np.arange(h)[:, None] // cell * cw + np.arange(w)[None, :] // cell)
    hist = np.zeros((ch * cw, bins), np.float32)
    np.add.at(hist, (idx[:ch * cell, :cw * cell].ravel(), b[:ch * cell, :cw * cell].ravel()),
              mag[:ch * cell, :cw * cell].ravel())
    hist /= np.linalg.norm(hist, axis=1, keepdims=True) + 1e-6
    return hist.ravel()



# Areas of the 112x112 aligned face: (rows, cols)
REGIONS = {
    "mouth": ((76, 110), (30, 82)),      # lips
    "brow": ((14, 60), (14, 98)),        # forehead, eyebrows and the gap between, eyelids
}


def region_features(crop, region: str = "mouth") -> np.ndarray:
    """One face area: edge-shape (HOG) + contrast-normalised pixels."""
    (r0, r1), (c0, c1) = REGIONS[region]
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)[r0:r1, c0:c1]
    hog = _hog(cv2.resize(g, (48, 32), interpolation=cv2.INTER_AREA))
    px = cv2.resize(g, (26, 17), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
    px = (px - px.mean()) / (px.std() + 1e-6)
    return np.concatenate([hog * 4.0, px * 0.25]).astype(np.float32)


def mouth_features(crop) -> np.ndarray:
    return region_features(crop, "mouth")


class HabitModel:
    """A tiny personal classifier for one face area: relaxed (0) vs the habit (1),
    e.g. mouth closed vs open, brow relaxed vs frowning. face_db/<region>.npz."""

    def __init__(self, region: str = "mouth"):
        self.region = region
        self.file = FACE_DB / f"{region}.npz"
        self.samples_file = FACE_DB / f"{region}_samples.npz"
        self.w = self.b = None
        try:
            d = np.load(self.file)
            self.w, self.b = d["w"], float(d["b"])
        except (FileNotFoundError, KeyError):
            pass

    @property
    def ready(self):
        return self.w is not None

    def p(self, crop) -> float:
        z = float(region_features(crop, self.region) @ self.w + self.b)
        return 1 / (1 + np.exp(-z))

    p_open = p                           # mouth wording

    KEEP = 200                           # samples per class kept across calibrations

    def train(self, relaxed, habit, save_samples=True, accumulate=True):
        """Adds this calibration to earlier ones (newest KEEP per class), trains, and
        saves the model only if it's good; returns (ok, message). Accuracy is measured
        on held-out blocks of time (not random frames), so it reflects new moments,
        not neighbouring frames."""
        from sklearn.linear_model import LogisticRegression
        from sklearn.model_selection import StratifiedKFold, cross_val_score
        relaxed, habit = list(relaxed), list(habit)
        if accumulate and len(relaxed) >= 25 and len(habit) >= 25:
            try:
                d = np.load(self.samples_file)
                relaxed = (list(d["closed"]) + relaxed)[-self.KEEP:]
                habit = (list(d["opened"]) + habit)[-self.KEEP:]
            except FileNotFoundError:
                pass
        if save_samples and len(relaxed) >= 25 and len(habit) >= 25:
            FACE_DB.mkdir(exist_ok=True)
            np.savez_compressed(self.samples_file, closed=np.array(relaxed),
                                opened=np.array(habit))
        if len(relaxed) < 25 or len(habit) < 25:
            return False, f"not enough face samples ({len(relaxed)} + {len(habit)})"
        X = np.array([region_features(c, self.region) for c in relaxed + habit])
        y = np.array([0] * len(relaxed) + [1] * len(habit))
        clf = LogisticRegression(C=0.05, max_iter=5000)
        acc = cross_val_score(clf, X, y, cv=StratifiedKFold(5, shuffle=False)).mean()
        msg = f"accuracy {acc * 100:.0f}% on {len(relaxed)}+{len(habit)} samples"
        if acc < 0.9:
            return False, msg
        clf.fit(X, y)
        np.savez(self.file, w=clf.coef_[0].astype(np.float32), b=clf.intercept_[0],
                 n_closed=len(relaxed), n_open=len(habit), cv_acc=acc)
        self.w, self.b = clf.coef_[0].astype(np.float32), float(clf.intercept_[0])
        return True, msg


def MouthModel():
    return HabitModel("mouth")


HABIT_COLS = ["time", "frown", "samples", "mouth", "app"]


class FrownLog:
    """Per minute at the desk -> mood/<date>-frown.csv: share of the minute you were
    frowning, share your mouth was open, and which app was in front (program name
    only - never window titles or content)."""

    def __init__(self):
        self.minute = None
        self._reset()
        self.day = time.strftime("%Y-%m-%d")
        self.tot = self.fr = 0.0         # today: minutes logged, frowning-minutes
        try:
            with open(MOOD / f"{self.day}-frown.csv", newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("frown"):
                        self.tot += 1
                        self.fr += float(r["frown"])
        except FileNotFoundError:
            pass

    def _reset(self):
        self.n = self.k = 0              # frown samples / frowning
        self.mn = self.mk = 0            # mouth samples / open
        self.apps = {}

    def add(self, now, frowning=None, mouth_open=None, app=None):
        m = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
        if m != self.minute:
            self.flush()
            self.minute = m
        if frowning is not None:
            self.n += 1
            self.k += bool(frowning)
        if mouth_open is not None:
            self.mn += 1
            self.mk += bool(mouth_open)
        if app:
            self.apps[app] = self.apps.get(app, 0) + 1

    def flush(self):
        samples = max(self.n, self.mn)
        if self.minute and samples >= 10:
            day, hm = self.minute.split()
            if day != self.day:
                self.day, self.tot, self.fr = day, 0.0, 0.0
            frown = f"{self.k / self.n:.3f}" if self.n >= 10 else ""
            mouth = f"{self.mk / self.mn:.3f}" if self.mn >= 10 else ""
            app = max(self.apps, key=self.apps.get) if self.apps else ""
            if frown:
                self.tot += 1
                self.fr += float(frown)
            MOOD.mkdir(exist_ok=True)
            path = MOOD / f"{day}-frown.csv"
            rows = []
            if path.exists():
                with open(path, newline="") as f:
                    rd = csv.DictReader(f)
                    if rd.fieldnames != HABIT_COLS:      # older file: add the new columns
                        rows = [{c: r.get(c, "") or "" for c in HABIT_COLS} for r in rd]
                        with open(path, "w", newline="") as g:
                            w = csv.DictWriter(g, HABIT_COLS)
                            w.writeheader()
                            w.writerows(rows)
            new = not path.exists()
            with open(path, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(HABIT_COLS)
                w.writerow([hm, frown, samples, mouth, app])
        self._reset()

    def summary(self) -> str:
        if self.day != time.strftime("%Y-%m-%d") or not self.tot:
            return "no data yet today"
        return f"{self.fr / self.tot * 100:.0f}% of desk time"


class HabitWatch:
    """Reminds you when a habit (mouth open, frowning) held for most of the window."""

    def __init__(self, window_s=30.0, gap_min=10.0, frac=0.8):
        self.window_s, self.gap_s, self.frac = window_s, gap_min * 60, frac
        self.samples = deque()           # (t, is_open)
        self.last_remind = 0.0

    def feed(self, now, p_open) -> bool:
        """p_open None = face not visible. Returns True when it's time to remind."""
        if p_open is not None:
            self.samples.append((now, p_open > 0.5))
        while self.samples and now - self.samples[0][0] > self.window_s:
            self.samples.popleft()
        if now - self.last_remind < self.gap_s or not self.samples:
            return False
        # need the face for most of the window, mostly open
        span = now - self.samples[0][0]
        n = len(self.samples)
        if span < self.window_s * 0.9 or n < self.window_s * 2:
            return False
        if sum(o for _, o in self.samples) / n >= self.frac:
            self.last_remind = now
            self.samples.clear()
            return True
        return False


COLOURS = {"neutral": "#8b949e", "happy": "#3fb950", "surprised": "#d29922", "sad": "#58a6ff",
           "angry": "#f85149", "fearful": "#bc8cff", "disgust": "#a5732a"}


def chart(day: str = None):
    """Draw a day's expression timeline to mood/<date>.png and return its path (or None)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from datetime import datetime
    day = day or time.strftime("%Y-%m-%d")
    path = MOOD / f"{day}.csv"
    if not path.exists():
        return None
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return None
    t = [datetime.strptime(f"{day} {r['time']}", "%Y-%m-%d %H:%M") for r in rows]
    P = np.array([[float(r[n]) for n in NAMES] for r in rows])
    k = min(10, len(P))                              # 10-minute rolling mean
    P = np.array([P[max(0, i - k + 1):i + 1].mean(0) for i in range(len(P))])
    # leave gaps where you were away (> 5 min without data)
    from datetime import timedelta
    tt, PP = [], []
    for i, (ti, pi) in enumerate(zip(t, P)):
        if i and ti - t[i - 1] > timedelta(minutes=5):
            tt.append(t[i - 1] + timedelta(minutes=1))
            PP.append(np.full(len(NAMES), np.nan))
        tt.append(ti)
        PP.append(pi)
    t, P = tt, np.array(PP)
    order = ["neutral", "happy", "surprised", "sad", "angry", "fearful", "disgust"]
    frown_path = MOOD / f"{day}-frown.csv"
    fr = []
    if frown_path.exists():
        with open(frown_path, newline="") as f:
            fr = [(datetime.strptime(f"{day} {r['time']}", "%Y-%m-%d %H:%M"), float(r["frown"]))
                  for r in csv.DictReader(f) if r.get("frown")]
    if fr:
        fig, (ax, fx, bx) = plt.subplots(3, 1, figsize=(11, 7.5), height_ratios=[3, 1.6, 1],
                                         gridspec_kw={"hspace": 0.55}, sharex=False)
        ft = [x[0] for x in fr]
        fv = np.array([x[1] for x in fr])
        k2 = min(10, len(fv))
        fs = np.array([fv[max(0, i - k2 + 1):i + 1].mean() for i in range(len(fv))])
        fx.bar(ft, fv, width=1 / 1440, color="#f85149", alpha=0.35, label="each minute")
        fx.plot(ft, fs, color="#f85149", lw=2, label="10-min average")
        fx.set_ylim(0, 1)
        fx.set_ylabel("frowning")
        fx.set_title(f"Frowning (share of each minute) - {fv.mean() * 100:.0f}% of desk time today",
                     loc="left", fontsize=11)
        fx.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        fx.legend(loc="upper left", bbox_to_anchor=(1.0, 1.0), frameon=False, fontsize=9)
        for sp in ("top", "right"):
            fx.spines[sp].set_visible(False)
    else:
        fig, (ax, bx) = plt.subplots(2, 1, figsize=(11, 5.5), height_ratios=[3, 1],
                                     gridspec_kw={"hspace": 0.45})
    ax.stackplot(t, [P[:, NAMES.index(n)] for n in order], labels=order,
                 colors=[COLOURS[n] for n in order], alpha=0.9)
    ax.set_ylim(0, 1)
    ax.set_ylabel("share of expression")
    ax.set_title(f"Facial expression through the day - {day} (10-min average; at the desk only)",
                 loc="left", fontsize=11)
    ax.legend(loc="upper left", bbox_to_anchor=(1.0, 1.0), frameon=False, fontsize=9)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    dom = [r["dominant"] for r in rows]
    counts = {n: dom.count(n) for n in order if dom.count(n)}
    bx.barh([0] * len(counts), list(counts.values()),
            left=np.cumsum([0] + list(counts.values())[:-1]),
            color=[COLOURS[n] for n in counts], height=0.6)
    for (n, v), x0 in zip(counts.items(), np.cumsum([0] + list(counts.values())[:-1])):
        if v / len(dom) > 0.06:
            bx.text(x0 + v / 2, 0, f"{n}\n{v} min", ha="center", va="center", fontsize=8,
                    color="white")
    bx.set_xlim(0, len(dom))
    bx.set_yticks([])
    bx.set_xlabel("minutes at the desk, by main expression")
    for s in ("top", "right", "left"):
        bx.spines[s].set_visible(False)
    out = MOOD / f"{day}.png"
    fig.savefig(out, dpi=110, bbox_inches="tight")
    plt.close(fig)
    return out


MouthWatch = HabitWatch
