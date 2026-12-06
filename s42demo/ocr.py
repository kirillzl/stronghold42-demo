"""Independent OCR pass used to ground Grok's vision extraction (hosted demo only).

This is a separate engine from Grok: PaddleOCR PP-OCRv6 small detection + recognition models (Apache-2.0,
ONNX files as shipped in the RapidOCR package), run with onnxruntime. Pre/post-processing is written here in
numpy + Pillow so it runs on Vercel's Python runtime without OpenCV.

Pipeline: detect text regions -> estimate skew from the detected lines -> rotate the probability map and the
image upright -> connected components -> crop each line -> recognise -> CTC decode.
Optional dependencies (hosted group): numpy, pillow, onnxruntime. The CLI and engine do not need them.
"""
from __future__ import annotations

import io
import math
import os
import threading
from pathlib import Path

MODELS = Path(__file__).resolve().parent / "models"
DET = MODELS / "PP-OCRv6_det_small.onnx"
REC = MODELS / "PP-OCRv6_rec_small.onnx"
MAX_SIDE = 1600          # images are downscaled to this before OCR (recognition crops come from this size)
DET_MAX_SIDE = 1024      # text detection runs on a smaller copy; its probability map is scaled back up
MAX_PIXELS = 30_000_000  # decompression-bomb guard for uploads

_lock = threading.Lock()
_sess: dict = {}


def available() -> bool:
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
        from PIL import Image  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return DET.exists() and REC.exists()


def _sessions():
    with _lock:
        if not _sess:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = max(1, min(4, os.cpu_count() or 1))
            so.log_severity_level = 3
            _sess["det"] = ort.InferenceSession(str(DET), so, providers=["CPUExecutionProvider"])
            _sess["rec"] = ort.InferenceSession(str(REC), so, providers=["CPUExecutionProvider"])
            chars = _sess["rec"].get_modelmeta().custom_metadata_map["character"].split("\n")
            _sess["chars"] = ["<blank>"] + chars + [" "]
        return _sess


def load_image(data: bytes):
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im).convert("RGB")
    s = MAX_SIDE / max(im.size)
    if s < 1:
        im = im.resize((round(im.width * s), round(im.height * s)), Image.BILINEAR)
    return im


def _components(mask):
    """Connected components of a boolean mask via run-length union-find. Returns [(x0, y0, x1, y1, npix)]."""
    import numpy as np
    parent: list[int] = []

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    runs = []  # (row, x0, x1, id)
    prev: list = []
    for y in range(mask.shape[0]):
        row = mask[y]
        if not row.any():
            prev = []
            continue
        d = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
        starts, ends = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
        cur = []
        j = 0
        for s, e in zip(starts.tolist(), ends.tolist()):
            rid = len(parent)
            parent.append(rid)
            while j < len(prev) and prev[j][1] < s - 1:
                j += 1
            k = j
            while k < len(prev) and prev[k][0] <= e:
                ra, rb = find(rid), find(prev[k][2])
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
                k += 1
            cur.append((s, e - 1, rid))
            runs.append((y, s, e - 1, rid))
        prev = [(s, e, r) for s, e, r in cur]
    boxes: dict[int, list] = {}
    for y, s, e, rid in runs:
        r = find(rid)
        b = boxes.get(r)
        if b is None:
            boxes[r] = [s, y, e, y, e - s + 1]
        else:
            b[0], b[1], b[2], b[3], b[4] = min(b[0], s), min(b[1], y), max(b[2], e), max(b[3], y), b[4] + e - s + 1
    return [tuple(b) for b in boxes.values()]


def _skew_deg(mask) -> float:
    """Median slope of wide detected text lines (degrees). Positive = text rises to the right."""
    import numpy as np
    slopes = []
    for x0, y0, x1, y1, n in _components(mask):
        w, h = x1 - x0 + 1, y1 - y0 + 1
        if w < 80 or w < 4 * h:
            continue
        sub = mask[y0:y1 + 1, x0:x1 + 1]
        cols = np.flatnonzero(sub.any(axis=0))
        if len(cols) < 40:
            continue
        ys = np.array([np.flatnonzero(sub[:, c]).mean() for c in cols])
        slopes.append(np.polyfit(cols, ys, 1)[0])
    if not slopes:
        return 0.0
    return float(-math.degrees(math.atan(float(np.median(slopes)))))


def ocr(data: bytes) -> dict:
    """Run OCR on image bytes. Returns {width, height, skew_deg, lines: [{text, conf, poly}]} in original-image pixels."""
    import numpy as np
    from PIL import Image
    im = load_image(data)
    s = _sessions()
    W, H = im.size
    # detection on a copy scaled to DET_MAX_SIDE and padded to a multiple of 32; map scaled back to W x H
    k = min(1.0, DET_MAX_SIDE / max(W, H))
    dw, dh = max(32, round(W * k)), max(32, round(H * k))
    pw, ph = math.ceil(dw / 32) * 32, math.ceil(dh / 32) * 32
    canvas = Image.new("RGB", (pw, ph), (255, 255, 255))
    canvas.paste(im.resize((dw, dh), Image.BILINEAR) if k < 1 else im, (0, 0))
    x = np.asarray(canvas, dtype=np.float32)[:, :, ::-1] / 255.0  # BGR, as in PaddleOCR
    x = ((x - 0.5) / 0.5).transpose(2, 0, 1)[None]
    prob = s["det"].run(None, {s["det"].get_inputs()[0].name: x})[0][0, 0][:dh, :dw]
    if k < 1:
        prob = np.asarray(Image.fromarray(prob.astype(np.float32), mode="F").resize((W, H), Image.BILINEAR))
    skew = _skew_deg(prob > 0.3)
    if abs(skew) > 0.15:
        pim = Image.fromarray(prob.astype(np.float32), mode="F").rotate(-skew, resample=Image.BILINEAR, fillcolor=0)
        prob = np.asarray(pim)
        upright = im.rotate(-skew, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
    else:
        skew, upright = 0.0, im
    mask = prob > 0.3
    boxes = []
    for x0, y0, x1, y1, n in _components(mask):
        w, h = x1 - x0 + 1, y1 - y0 + 1
        if h < 3 or w < 3 or n < 12:
            continue
        if float(prob[y0:y1 + 1, x0:x1 + 1][mask[y0:y1 + 1, x0:x1 + 1]].mean()) < 0.5:
            continue
        d = (w * h * 1.6) / (2 * (w + h))  # DB unclip distance
        boxes.append((max(0, int(x0 - d)), max(0, int(y0 - d)), min(W, int(x1 + d + 1)), min(H, int(y1 + d + 1))))
    boxes.sort(key=lambda b: (b[1] // 12, b[0]))
    # recognition in batches of similar width
    crops = []
    for b in boxes:
        c = upright.crop(b)
        nw = max(16, min(1600, round(c.width * 48 / c.height)))
        crops.append(c.resize((nw, 48), Image.BICUBIC))
    texts: list = [None] * len(crops)
    order = sorted(range(len(crops)), key=lambda i: crops[i].width)
    for k in range(0, len(order), 8):
        idx = order[k:k + 8]
        mw = max(crops[i].width for i in idx)
        batch = np.zeros((len(idx), 3, 48, mw), dtype=np.float32)
        for j, i in enumerate(idx):
            a = np.asarray(crops[i], dtype=np.float32)[:, :, ::-1] / 255.0
            batch[j, :, :, :a.shape[1]] = ((a - 0.5) / 0.5).transpose(2, 0, 1)
        out = s["rec"].run(None, {s["rec"].get_inputs()[0].name: batch})[0]
        for j, i in enumerate(idx):
            ids, confs = out[j].argmax(-1), out[j].max(-1)
            chars, cs, last = [], [], 0
            for t, ci in enumerate(ids.tolist()):
                if ci != 0 and ci != last:
                    chars.append(s["chars"][ci])
                    cs.append(float(confs[t]))
                last = ci
            texts[i] = ("".join(chars).strip(), (sum(cs) / len(cs)) if cs else 0.0)
    # map boxes back to original-image coordinates (undo the deskew rotation about the centre)
    cx, cy, a = W / 2, H / 2, math.radians(skew)
    ca, sa = math.cos(a), math.sin(a)

    def back(px, py):
        dx, dy = px - cx, py - cy  # PIL rotate(-skew) turned the image clockwise by skew; turn the points back
        return [round(cx + dx * ca + dy * sa, 1), round(cy - dx * sa + dy * ca, 1)]

    lines = []
    for b, (t, conf) in zip(boxes, texts):
        if not t:
            continue
        x0, y0, x1, y1 = b
        lines.append({"text": t, "conf": round(conf, 3),
                      "poly": [back(x0, y0), back(x1, y0), back(x1, y1), back(x0, y1)]})
    return {"width": W, "height": H, "skew_deg": round(skew, 2), "lines": lines}
