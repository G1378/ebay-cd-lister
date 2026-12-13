"""Optional OCR evidence. OCR_PROVIDER = none (default) | tesseract (needs the binary) | google (paid)."""
import base64, subprocess, time
import httpx
from . import imaging
from .llm import record
from ..config import env, num


def _tesseract(im):
    words = []
    for angle in ((0, 90, 270) if im.height > im.width * 2 else (0,)):  # spines read sideways
        out = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "11", "tsv"], input=imaging.jpeg(
            im.rotate(angle, expand=True)), capture_output=True, timeout=30, check=True).stdout.decode("utf8", "ignore")
        for line in out.splitlines()[1:]:
            f = line.split("\t")
            if len(f) == 12 and f[11].strip() and float(f[10]) >= 40:
                words.append((f[11], float(f[10]) / 100))
    conf = sum(c for _, c in words) / len(words) if words else None
    return " ".join(w for w, _ in words), conf


def _google(im):
    r = httpx.post("https://vision.googleapis.com/v1/images:annotate", timeout=30,
                   headers={"X-Goog-Api-Key": env("GOOGLE_VISION_API_KEY")},
                   json={"requests": [{"image": {"content": base64.b64encode(imaging.jpeg(im)).decode()},
                                       "features": [{"type": "DOCUMENT_TEXT_DETECTION"}]}]})
    r.raise_for_status()
    res = r.json()["responses"][0]
    if res.get("error"):
        raise RuntimeError(res["error"].get("message", "vision error"))
    full = res.get("fullTextAnnotation") or {}
    confs = [p["confidence"] for p in full.get("pages", []) if "confidence" in p]
    return full.get("text", ""), sum(confs) / len(confs) if confs else None


def read(im):
    """Returns (text, confidence|None, calls). Failure never blocks identification."""
    provider = env("OCR_PROVIDER", "none")
    fn = {"tesseract": _tesseract, "google": _google}.get(provider)
    if not fn:
        return "", None, []
    t = time.time()
    try:
        text, conf = fn(im)
        cost = num("GOOGLE_OCR_COST", 0.0015) if provider == "google" else 0.0
        return text.strip()[:1500], conf, [record("ocr", provider, None, t, cost_usd=cost)]
    except Exception as e:
        return "", None, [record("ocr", provider, None, t, ok=0, error=str(e)[:200])]
