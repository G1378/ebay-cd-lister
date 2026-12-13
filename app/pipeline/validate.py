"""Optional database checks (MusicBrainz: CD/vinyl, Open Library: books). Evidence only, never overwrites."""
import re, time, threading
from difflib import SequenceMatcher
import httpx
from ..config import env

UA = {"User-Agent": "media-lister/2.0 (personal use)"}
_mb_lock, _mb_last = threading.Lock(), [0.0]


def norm(s):
    s = re.sub(r"[^\w\s]", " ", (s or "").casefold().replace("&", " and "))
    return " ".join(w for w in s.split() if w != "the")


def similar(a, b):
    a, b = norm(a), norm(b)
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def _musicbrainz(query):
    with _mb_lock:  # 1 request/second policy (per instance)
        time.sleep(max(0, 1.1 - (time.time() - _mb_last[0])))
        _mb_last[0] = time.time()
        r = httpx.get("https://musicbrainz.org/ws/2/release/", params={"query": query, "fmt": "json", "limit": 5},
                      headers=UA, timeout=15)
    r.raise_for_status()
    return [(x.get("title"), "".join(a.get("name", "") for a in x.get("artist-credit", [])))
            for x in r.json().get("releases", [])]


def _openlibrary(params):
    r = httpx.get("https://openlibrary.org/search.json", headers=UA, timeout=15,
                  params={**params, "limit": 5, "fields": "title,author_name"})
    r.raise_for_status()
    return [(x.get("title"), ", ".join(x.get("author_name", [])[:2])) for x in r.json().get("docs", [])]


def check(category, title, creator, barcodes):
    """Returns {provider, status: match|no_match|error|skipped, title, creator, via}."""
    if env("VALIDATION_ENABLED", "true") != "true" or category not in ("cd", "vinyl", "book"):
        return {"status": "skipped"}
    provider = "openlibrary" if category == "book" else "musicbrainz"
    clean = lambda s: re.sub(r'["\\]', " ", s or "")
    try:
        for code in barcodes[:2]:
            hits = _openlibrary({"isbn": code}) if category == "book" else _musicbrainz(f"barcode:{code}")
            if hits:
                return {"provider": provider, "status": "match", "via": "barcode",
                        "title": hits[0][0], "creator": hits[0][1]}
        if not title:
            return {"status": "skipped"}
        if category == "book":
            hits = _openlibrary({"title": title, **({"author": creator} if creator else {})})
        else:
            hits = _musicbrainz(f'release:"{clean(title)}"' + (f' AND artist:"{clean(creator)}"' if creator else ""))
        for t, c in hits:
            if similar(title, t) >= 0.85 and (not creator or similar(creator, c) >= 0.6):
                return {"provider": provider, "status": "match", "via": "title", "title": t, "creator": c}
        return {"provider": provider, "status": "no_match"}
    except Exception as e:
        return {"provider": provider, "status": "error", "error": str(e)[:200]}
