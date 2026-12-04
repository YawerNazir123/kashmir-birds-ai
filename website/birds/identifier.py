"""Bird identification with the trained ConvNeXt-Small model (ONNX).

Model: single flat 707-way classifier, trained on Kaggle (v2 run,
test top-1 66.38% / top-5 84.57% with test-time augmentation).
Exported to ONNX (fp32, external-data format) and verified against
the PyTorch checkpoint with onnxruntime.

The model is TWO files, both downloaded (not committed -- GitHub
blocks files over 100 MB and the API tooling caps arg size):
- model.onnx (1.2 MB graph)
- model.onnx.data (200 MB weights)
Both are fetched at Render build time by the `download_model`
management command (see render.yaml) from the public Hugging Face
model repo yawarnazir/kashmir-birds-v2-onnx, into this same directory.
The download URLs pin a specific Hugging Face revision and every
downloaded file is checked against its SHA-256 hash before it is
installed, so a changed or corrupted file can never be loaded.
ONNX Runtime loads model.onnx and automatically picks up
model.onnx.data from the same folder.
`classes.json` (the 707 species, in model output order) IS committed.

Inference is lazy: the ONNX session is created on the first photo,
not at import time, so the landing page and gallery stay fast and a
missing weights file never breaks the rest of the site.

How the weights get onto the server: the build-time download is
best-effort -- if it fails, the deploy still goes ahead and the
weights are fetched at runtime instead. The runtime download runs
in a BACKGROUND thread with resume: the request returns immediately
(the page says the model is downloading), the thread keeps
downloading, a partial file survives worker restarts, and the next
attempt resumes from where it stopped via HTTP Range.

Bird-vs-not-bird gate and unknown-species handling (see `classify`):
the 707-way model always returns a top match, even for a photo with
no bird in it, so its own logits are used as the gate signal before
any species name is shown. Two cheap signals from the same single
forward pass (no extra model, no second run): the top-1 softmax
probability (MSP) and the top-1 minus top-2 margin. Energy and the
max logit were measured and do NOT separate birds from non-birds on
this model, so they are not used. The ONNX graph exposes only the
`logits` output, so no feature-space (prototype distance) signal is
available without a model change -- deliberately not done here.
Thresholds were calibrated 2026-12-04 on 50 held-out photos (20
in-database birds, 10 out-of-database birds, 20 non-birds; see
CALIBRATION.md in the workstream notes). On that set the gate keeps
14/20 in-database birds as confident (11 top-1 correct, all 14 with
the truth in the top 5), flags 4 as low-confidence and 2 as not-a-bird
(both top-1 wrong anyway); it rejects 16/20 non-bird photos outright
and 4 more as low-confidence (0 presented confidently, down from
20/20 before the gate), and rejects 8/10 out-of-database birds
outright. One out-of-database bird still passes confidently -- a
Great Spotted Woodpecker matched its congener the Himalayan
Woodpecker at 66% -- which no MSP/margin threshold can fix without
also rejecting most real birds; that is an honest limit of a
logits-only gate, not a tuning problem.
"""

import hashlib
import json
import os
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

MODEL_DIR = Path(__file__).resolve().parent / "model"
MODEL_PATH = MODEL_DIR / "model.onnx"  # 1.2 MB graph, downloaded
MODEL_TMP_PATH = MODEL_DIR / "model.onnx.download"
MODEL_DATA_PATH = MODEL_DIR / "model.onnx.data"  # 200 MB, downloaded
MODEL_DATA_TMP_PATH = MODEL_DIR / "model.onnx.data.download"
CLASSES_PATH = MODEL_DIR / "classes.json"

# Public model files the build-time download_model command uses.
_HF_REPO = "yawarnazir/kashmir-birds-v2-onnx"
# Pinned Hugging Face revision (the main-branch commit of 2026-11-02)
# and the SHA-256 hashes of the two model files at that revision.
# The hashes were verified by downloading both files and hashing them
# (2026-11-10). Pinning stops the site silently loading different
# weights if the "main" branch of the model repo ever changes, and
# the hash check stops a corrupted download from being installed.
_HF_REVISION = "aee59c1b33d9f1b9d5c0cf0134d38f33863048c7"
MODEL_SHA256 = (
    "962ee8c244df88b6b402de8c47100bb458adaf05e89ab9876d6283e419c6b663"
)
MODEL_DATA_SHA256 = (
    "d3555db212cbb8c68efeb1132167c3ed7f45d61edd3841eb08daaaf325edc9a8"
)
MODEL_URL = os.environ.get(
    "MODEL_DOWNLOAD_URL",
    f"https://huggingface.co/{_HF_REPO}/resolve/{_HF_REVISION}/model.onnx",
)
MODEL_DATA_URL = os.environ.get(
    "MODEL_DATA_DOWNLOAD_URL",
    f"https://huggingface.co/{_HF_REPO}/resolve/{_HF_REVISION}/model.onnx.data",
)
_MIN_DATA_BYTES = 100_000_000  # weights file is ~200 MB
# Wait this long after a failed download before starting a new attempt.
_RETRY_SECONDS = 60

# Bird-vs-not-bird gate thresholds, calibrated 2026-12-04 (see module
# docstring and CALIBRATION.md). All three are applied to the SAME
# single forward pass that produces the species ranking -- the gate
# costs no extra inference and no extra model.
#
#   MSP_NOT_BIRD: below this top-1 probability the photo is treated
#       as not a bird at all (16/20 non-bird and 8/10 out-of-database
#       birds fall below it; only 2/20 in-database birds do, and both
#       were top-1 wrong anyway).
#   MSP_LOW_CONFIDENCE / MARGIN_LOW_CONFIDENCE: a photo that passes
#       the bird gate but scores below either of these is shown as
#       low-confidence -- ranked possibilities with percentages, never
#       a single confident species name. (On the calibration set this
#       tier catches the remaining 4/20 non-bird photos, including the
#       blue-thumbprints photo that previously returned "Long-eared
#       Owl" as a confident top match, and 1/10 out-of-database birds.)
MSP_NOT_BIRD = 0.30
MSP_LOW_CONFIDENCE = 0.50
MARGIN_LOW_CONFIDENCE = 0.35

# Must match the eval transform used in training (train_v2.py).
IMG_SIZE = 224
_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

_session = None
_classes = None

# One lock guards the download thread handle and the status dict.
_lock = threading.Lock()
_download_thread = None
_download_state = {
    "status": "idle",  # idle | downloading | done | failed
    "downloaded": 0,  # bytes in the partial file
    "total": None,  # total bytes, once known
    "error": None,  # last error message
    "finished_at": 0.0,  # time the last attempt ended
}


def _model_file_ok():
    return (
        MODEL_PATH.exists()
        and MODEL_PATH.stat().st_size > 100_000  # 1.2 MB graph
        and MODEL_DATA_PATH.exists()
        and MODEL_DATA_PATH.stat().st_size > _MIN_DATA_BYTES
    )


def _sha256(path):
    """SHA-256 of a file, streamed so the 200 MB weights file is safe."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _fetch_file(url, dest, tmp_dest, min_bytes, label, expected_sha256=None):
    """Download one file with resume. Returns bytes downloaded."""
    for attempt in range(2):
        existing = tmp_dest.stat().st_size if tmp_dest.exists() else 0
        headers = {"User-Agent": "Mozilla/5.0"}
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=300)
        except Exception as exc:
            raise RuntimeError(f"could not reach {label} URL: {exc}") from exc
        with resp:
            status = resp.status
            if status == 416:
                tmp_dest.unlink(missing_ok=True)
                continue
            if status == 206:
                mode, downloaded = "ab", existing
            elif status == 200:
                mode, downloaded = "wb", 0
            else:
                raise RuntimeError(f"unexpected HTTP status {status}")
            content_len = resp.headers.get("Content-Length")
            total = (downloaded + int(content_len)) if content_len else None
            with _lock:
                _download_state["total"] = total
                _download_state["downloaded"] = downloaded
            with open(tmp_dest, mode) as f:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    with _lock:
                        _download_state["downloaded"] = downloaded
        size = tmp_dest.stat().st_size
        if size < min_bytes:
            tmp_dest.unlink(missing_ok=True)
            raise RuntimeError(
                f"downloaded {label} too small ({size} bytes) -- "
                "the URL may have failed; refusing to install it"
            )
        if expected_sha256 is not None:
            digest = _sha256(tmp_dest)
            if digest != expected_sha256:
                tmp_dest.unlink(missing_ok=True)
                raise RuntimeError(
                    f"downloaded {label} failed its SHA-256 check "
                    f"(got {digest}) -- refusing to install it"
                )
        tmp_dest.replace(dest)
        print(f"identifier: {label} downloaded ({size / 1e6:.1f} MB)")
        return size
    raise RuntimeError(f"range requests refused twice for {label}")


def _download_model():
    """Background thread: fetch model files, resuming partial files.

    Downloads model.onnx (graph) then model.onnx.data (weights).
    Never raises: failures are recorded in _download_state so the
    next request can retry (after _RETRY_SECONDS).
    """
    try:
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        _fetch_file(MODEL_URL, MODEL_PATH, MODEL_TMP_PATH,
                    100_000, "model.onnx", MODEL_SHA256)
        _fetch_file(MODEL_DATA_URL, MODEL_DATA_PATH, MODEL_DATA_TMP_PATH,
                    _MIN_DATA_BYTES, "model.onnx.data", MODEL_DATA_SHA256)
        with _lock:
            _download_state.update(
                status="done", error=None, finished_at=time.time(),
            )
    except Exception as exc:  # noqa: BLE001 - stay available
        with _lock:
            _download_state.update(
                status="failed", error=str(exc), finished_at=time.time()
            )
        print(f"identifier: model download failed: {exc!r}")


def _ensure_model():
    """Start the background download if the weights file is missing.

    Returns True only when a usable model is already present.
    When it is missing this starts (or keeps) the download thread and
    returns False immediately -- the caller shows the download state
    instead of hanging. Concurrent requests never start a second
    download; a failed download is retried at most once a minute.
    """
    global _download_thread
    if _model_file_ok():
        with _lock:
            _download_state["status"] = "done"
        return True
    with _lock:
        thread = _download_thread
        if thread is not None and thread.is_alive():
            return False
        state = _download_state["status"]
        finished_at = _download_state["finished_at"]
        if state == "failed" and time.time() - finished_at < _RETRY_SECONDS:
            return False
        partial = (
            MODEL_DATA_TMP_PATH.stat().st_size
            if MODEL_DATA_TMP_PATH.exists()
            else 0
        )
        _download_state.update(
            status="downloading", error=None, downloaded=partial
        )
        thread = threading.Thread(
            target=_download_model, name="model-download", daemon=True
        )
        # Start while still holding the lock: otherwise a concurrent
        # request could see the thread assigned but not yet alive and
        # start a second download.
        thread.start()
        _download_thread = thread
    return False


def model_available():
    """True when the model graph, weights, and class list are present."""
    if _model_file_ok() and CLASSES_PATH.exists():
        return True
    if not CLASSES_PATH.exists():
        return False
    return _ensure_model()


def download_status():
    """Snapshot of the background download, for the template.

    Keys: status (idle/downloading/done/failed), downloaded (bytes),
    total (bytes or None), error, downloaded_mb / total_mb (rounded,
    for display), model_available.
    """
    with _lock:
        state = dict(_download_state)
    state["model_available"] = _model_file_ok()
    state["downloaded_mb"] = round(state["downloaded"] / 1e6, 1)
    state["total_mb"] = (
        round(state["total"] / 1e6, 1) if state["total"] else None
    )
    return state


def _load():
    global _session, _classes
    if _session is None:
        import onnxruntime as ort

        _classes = json.loads(CLASSES_PATH.read_text())
        _session = ort.InferenceSession(
            str(MODEL_PATH), providers=["CPUExecutionProvider"]
        )
    return _session, _classes


def _preprocess(image):
    """Resize shortest side to 256, centre-crop 224, normalise.

    `image` is a PIL image (already RGB). Returns a float32 array of
    shape (1, 3, 224, 224) -- the fp32 v2 model expects float32 input.
    """
    w, h = image.size
    scale = 256 / min(w, h)
    image = image.resize(
        (round(w * scale), round(h * scale)), Image.BILINEAR
    )
    w, h = image.size
    left, top = (w - IMG_SIZE) // 2, (h - IMG_SIZE) // 2
    image = image.crop((left, top, left + IMG_SIZE, top + IMG_SIZE))
    arr = np.asarray(image, dtype=np.float32) / 255.0
    arr = (arr - _MEAN) / _STD
    return arr.transpose(2, 0, 1)[None, :, :, :].astype(np.float32)


def _run_logits(image):
    """Raw 707-way logits for a PIL image (already RGB)."""
    session, _classes = _load()
    x = _preprocess(image.convert("RGB"))
    return session.run(None, {"image": x})[0][0].astype(np.float64)


def _softmax(logits):
    probs = np.exp(logits - logits.max())
    probs /= probs.sum()
    return probs


def predict(image, top_k=5):
    """Top-k predicted species for a PIL image.

    Returns a list of (scientific_name, confidence) with confidence
    in [0, 1], best first. Scientific names use underscores, exactly
    as in classes.json (e.g. "Passer_domesticus").

    NOTE: this returns a ranking unconditionally -- it does NOT apply
    the bird-vs-not-bird gate. Callers that show results to users
    must use `classify` instead.
    """
    _, classes = _load()
    probs = _softmax(_run_logits(image))
    idx = probs.argsort()[::-1][:top_k]
    return [(classes[i], float(probs[i])) for i in idx]


def classify(image, top_k=5):
    """Gated identification for a PIL image.

    Runs the model once and returns a dict:
      verdict: "confident" | "low_confidence" | "not_a_bird"
      results: top-k [(scientific_name, confidence)] -- empty when
          verdict is "not_a_bird", so no species is ever named for a
          photo the gate rejects.
      top1_prob: top-1 softmax probability (0..1).
      margin: top-1 minus top-2 probability (0..1).
      top1_name: top-1 scientific name, or None when not_a_bird.

    "not_a_bird" (top1_prob < MSP_NOT_BIRD): the photo does not look
    like a bird photo to the model. The caller must say so plainly
    and name no species.
    "low_confidence" (top1_prob < MSP_LOW_CONFIDENCE or margin <
    MARGIN_LOW_CONFIDENCE): probably a bird, but the model cannot
    pin it down -- it may be a species outside the 707, a hard or
    distant photo, or a non-bird photo that slipped past the gate.
    The caller must show the ranked top-k with percentages and a
    clear warning, and must NOT present the top-1 as the answer
    (no "Top match" tag, no detail card, no "new bird" banner).
    "confident": the top-1 may be presented as the match, with its
    percentage shown.
    """
    _, classes = _load()
    logits = _run_logits(image)
    probs = _softmax(logits)
    idx = probs.argsort()[::-1][:top_k]
    top1_prob = float(probs[idx[0]])
    margin = float(probs[idx[0]] - probs[idx[1]])
    if top1_prob < MSP_NOT_BIRD:
        verdict = "not_a_bird"
    elif top1_prob < MSP_LOW_CONFIDENCE or margin < MARGIN_LOW_CONFIDENCE:
        verdict = "low_confidence"
    else:
        verdict = "confident"
    results = (
        []
        if verdict == "not_a_bird"
        else [(classes[i], float(probs[i])) for i in idx]
    )
    return {
        "verdict": verdict,
        "results": results,
        "top1_prob": top1_prob,
        "margin": margin,
        "top1_name": None if verdict == "not_a_bird" else classes[int(idx[0])],
    }
