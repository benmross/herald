"""Usage anchors became opt-in for new installs. One that had them by default
keeps them, because its owner's day is already planned around the resets."""
import json

from herald import config

DESCRIPTION = "keep timing your five-hour usage windows, now off for new installs"


def apply(con):
    saved = json.loads(config.CONFIG_PATH.read_text()) if config.CONFIG_PATH.exists() else {}
    anchors = (saved.get("usage") or {}).get("anchors") or {}
    if "enabled" in anchors:
        return "already set; left alone"
    config.set_user("usage.anchors.enabled", True)
    return DESCRIPTION
