"""PROVISIONAL evidence score in [0, 0.99]. It is a ranking heuristic, NOT a probability of correctness:
calibrate the weights and thresholds with eval/run.py before trusting any number."""
from .validate import norm, similar
from ..config import thresholds


def ocr_agreement(value, ocr_text):
    want, have = set(norm(value).split()), set(norm(ocr_text).split())
    return len(want & have) / len(want) if want and have else 0.0


def score(res, ocr_text, db, second=None, detected_category="unknown"):
    """Returns (confidence, status, signals)."""
    title = res.title
    if not title:
        return 0.0, "unidentified", {"no_title": 0}
    s = {"model_returned_title": 0.40}
    if res.basis == "printed_text":
        s["read_from_printed_text"] = 0.20
    elif res.basis == "artwork":
        s["recognised_from_artwork"] = 0.10
    if res.certainty == "certain":
        s["model_says_certain"] = 0.05
    elif res.certainty != "likely":
        s["model_unsure"] = -0.15
    agree = ocr_agreement(title, ocr_text)
    if agree >= 0.5:
        s["ocr_agreement"] = round(0.20 * agree, 3)
    if db.get("status") == "match":
        if db.get("via") == "barcode":
            s["barcode_db_agrees" if similar(title, db.get("title")) >= 0.6 else "barcode_db_disagrees"] = \
                0.30 if similar(title, db.get("title")) >= 0.6 else -0.20
        else:
            s["database_title_match"] = 0.15
    if detected_category != "unknown":
        s["category"] = 0.05 if detected_category == res.category else -0.05
    if res.visibility != "clear":
        s["visibility"] = -0.20 if res.visibility == "poor" else -0.10
    if res.alternatives or res.ambiguity:
        s["ambiguity"] = -0.05
    disagreement = False
    if second is not None:
        result, independent = second
        if result.title and similar(title, result.title) >= 0.85:
            s["second_pass_agrees"] = 0.15 if independent else 0.05
        else:
            s["second_pass_disagrees"] = -0.20
            disagreement = True
    conf = round(max(0.0, min(0.99, sum(s.values()))), 3)
    ok = conf >= thresholds()["identified"] and not disagreement
    return conf, "identified" if ok else "needs_review", s


def band(conf):
    t = thresholds()
    if conf is None or conf <= 0:
        return "unidentified"
    return "high" if conf >= t["high"] else "medium" if conf >= t["medium"] else "low"
