"""All tunables. Read at call time so env changes (and tests) take effect."""
import os, json

CATEGORIES = ("cd", "dvd", "bluray", "vinyl", "game", "book", "unknown")


def env(name, default=""):
    return os.environ.get(name) or default


def num(name, default):
    return type(default)(env(name, str(default)))


def on_vercel():
    return bool(os.environ.get("VERCEL"))


def model():
    return env("AI_MODEL", "anthropic/claude-haiku-4.5")


def detector_model():
    return env("DETECTOR_MODEL", model())


def verify_model():
    return env("VERIFY_MODEL", model())


# tiles: detection grids (1 = whole photo, 2 = 2x2 overlapping tiles). batch: objects per AI call.
_LEVELS = {
    "economy": {"tiles": [1, 2], "batch": 6, "crop_px": 448, "context": False, "validate": False, "escalate": False},
    "standard": {"tiles": [1, 2], "batch": 1, "crop_px": 768, "context": True, "validate": True, "escalate": False},
    "high": {"tiles": [1, 2, 3], "batch": 1, "crop_px": 1092, "context": True, "validate": True, "escalate": True},
}
LEVEL_NAMES = tuple(_LEVELS)


def level(name):
    """LEVELS_JSON overrides, e.g. {"economy":{"batch":4,"model":"some/model"}}"""
    cfg = {"model": model(), **_LEVELS[name]}
    cfg.update(json.loads(env("LEVELS_JSON", "{}")).get(name, {}))
    return cfg


def thresholds():
    return {"high": num("CONF_HIGH", 0.80), "medium": num("CONF_MEDIUM", 0.55),
            "identified": num("CONF_IDENTIFIED", 0.65)}
