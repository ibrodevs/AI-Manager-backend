"""Minimal public release marker; environment values other than full hashes never leave the process."""
import os
import re


def release_identity():
    values = [os.environ.get(key, "").strip() for key in ("RENDER_GIT_COMMIT", "RELEASE_COMMIT_SHA")]
    configured = {value.lower() for value in values if value}
    if not configured:
        return None, "missing" if os.environ.get("REQUIRE_RELEASE_IDENTITY") == "1" else None
    if len(configured) != 1 or not re.fullmatch(r"[0-9a-f]{40}", next(iter(configured))):
        return None, "invalid"
    return configured.pop(), "ok"
