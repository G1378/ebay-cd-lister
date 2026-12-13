"""Object detection behind a provider interface: detect(image, tiles) -> (detections, calls, warnings).
A detection is {"box":[x0,y0,x1,y1] original pixels, "score", "category", "truncated"}."""
import time, base64
from concurrent.futures import ThreadPoolExecutor
import httpx
from . import imaging, llm
from ..config import env, num, detector_model, CATEGORIES

PROMPT = """This image is {w}x{h} pixels. It is a photo (or part of a photo) of physical media.
Find EVERY individual physical item: CD, DVD, Blu-ray, vinyl record, video game, book.
Include spines in a row or stack, partly hidden items, items cut off by the image edge and items you cannot identify.
Identical copies are separate items. Do not report artwork or text printed on an item as another item.
Reply ONLY with JSON: {{"items":[{{"left":0,"top":0,"right":0,"bottom":0,"category":"cd|dvd|bluray|vinyl|game|book|unknown","score":0.0}}]}}
Coordinates are {units}. score is how sure you are that this is a distinct physical item."""


def category(v):
    v = str(v or "").lower().replace("-", "").replace(" ", "")
    v = {"videogame": "game", "record": "vinyl", "lp": "vinyl"}.get(v, v)
    return v if v in CATEGORIES else "unknown"


def grid(w, h, n, overlap=0.15):
    if n <= 1:
        return [(0, 0, w, h)]
    tw, th = w / (n - (n - 1) * overlap), h / (n - (n - 1) * overlap)
    return [(int(i * tw * (1 - overlap)), int(j * th * (1 - overlap)),
             w if i == n - 1 else int(i * tw * (1 - overlap) + tw),
             h if j == n - 1 else int(j * th * (1 - overlap) + th)) for j in range(n) for i in range(n)]


class VLMDetector:
    def _one(self, im, region):
        x0, y0, x1, y1 = region
        tile = imaging.fit(im.crop(region), 1568, 1_150_000)
        norm = env("DETECTOR_COORDS", "pixels") == "norm1000"
        units = "integers 0-1000 relative to width and height" if norm else "pixels of this image"
        try:
            text, calls, truncated = llm.chat("detect", detector_model(), [
                imaging.jpeg(tile), PROMPT.format(w=tile.width, h=tile.height, units=units)],
                num("DETECT_MAX_TOKENS", 8000))
        except llm.LLMError as e:
            return [], e.calls, f"detection failed on region {region}: {e}"
        found, warning = [], None
        sx = (x1 - x0) / (1000 if norm else tile.width)
        sy = (y1 - y0) / (1000 if norm else tile.height)
        for d in llm.objects(text):
            try:
                box = [x0 + float(d["left"]) * sx, y0 + float(d["top"]) * sy,
                       x0 + float(d["right"]) * sx, y0 + float(d["bottom"]) * sy]
                score = max(0.0, min(1.0, float(d.get("score", 0.5))))
            except (KeyError, TypeError, ValueError):
                warning = "a detection had unusable coordinates"
                continue
            box = [max(x0, box[0]), max(y0, box[1]), min(x1, box[2]), min(y1, box[3])]
            if box[2] - box[0] < 4 or box[3] - box[1] < 4:
                warning = "a detection had unusable coordinates"
                continue
            mx, my = (x1 - x0) * .01, (y1 - y0) * .01
            cut = ((x0 > 0 and box[0] - x0 < mx) or (y0 > 0 and box[1] - y0 < my) or
                   (x1 < im.width and x1 - box[2] < mx) or (y1 < im.height and y1 - box[3] < my))
            found.append({"box": [round(v) for v in box], "score": score,
                          "category": category(d.get("category")), "truncated": cut})
        if truncated:
            warning = "detector reply was cut off; some items may be missing"
        elif not found and not llm.objects(text):
            warning = f"unreadable detector reply for region {region}"
        return found, calls, warning

    def detect(self, im, tiles):
        regions = [r for n in tiles for r in grid(im.width, im.height, n)]
        with ThreadPoolExecutor(num("CONCURRENCY", 4)) as pool:
            results = list(pool.map(lambda r: self._one(im, r), regions))
        calls = [c for _, cs, _ in results for c in cs]
        warnings = [w for _, _, w in results if w]
        if all(c["ok"] == 0 for c in calls):
            raise llm.LLMError(warnings[0] if warnings else "detection failed", calls)
        return [d for ds, _, _ in results for d in ds], calls, warnings


class HTTPDetector:
    """Your own service (e.g. a custom-trained model). POST {"image": base64 jpeg} ->
    {"detections":[{"box":[x0,y0,x1,y1] pixels of the sent image,"score":0.9,"category":"cd"}]}"""
    def detect(self, im, tiles):
        small = imaging.fit(im, num("DETECTOR_MAX_SIDE", 2048))
        s, t = im.width / small.width, time.time()
        token = env("DETECTOR_TOKEN")
        r = httpx.post(env("DETECTOR_URL"), timeout=90, headers={"Authorization": f"Bearer {token}"} if token else {},
                       json={"image": base64.b64encode(imaging.jpeg(small)).decode()})
        r.raise_for_status()
        out = [{"box": [round(v * s) for v in d["box"]], "score": float(d.get("score", 0.5)),
                "category": category(d.get("category")), "truncated": False} for d in r.json()["detections"]]
        return out, [llm.record("detect", "http", None, t, image_dims=f"{small.width}x{small.height}")], []


def detector():
    return HTTPDetector() if env("DETECTOR_PROVIDER", "vlm") == "http" else VLMDetector()


def _area(b):
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


def _inter(a, b):
    return _area([max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])])


def iou(a, b):
    i = _inter(a, b)
    return i / (_area(a) + _area(b) - i) if i else 0.0


def merge(dets):
    """Remove repeat boxes for the same object. Deliberately conservative: only near-identical boxes, or a
    tile-edge fragment lying inside a whole box, are merged. Returns (kept, suppressed)."""
    kept, dropped = [], []
    for d in sorted(dets, key=lambda d: (d["truncated"], -d["score"])):
        dup = any(iou(d["box"], k["box"]) > num("NMS_IOU", 0.55) or
                  (d["truncated"] and _inter(d["box"], k["box"]) > 0.7 * _area(d["box"])) for k in kept)
        (dropped if dup else kept).append(d)
    for k in kept:
        k["overlaps"] = any(o is not k and iou(k["box"], o["box"]) > 0.12 for o in kept)
    # reading order: rows, then left to right
    row = sorted(k["box"][3] - k["box"][1] for k in kept)[len(kept) // 2] if kept else 1
    kept.sort(key=lambda k: (int((k["box"][1] + k["box"][3]) / 2 // max(1, row * .6)), k["box"][0]))
    return kept, dropped
