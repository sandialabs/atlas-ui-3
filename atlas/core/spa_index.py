"""Stamp authoritative runtime theme policy on the blocking SPA bootstrap script.

The first paint must not trust localStorage or last-visit config: a deployment
which revokes an allowed retro theme must not show even one unauthorized frame.
"""
from __future__ import annotations

import logging
from pathlib import Path

from atlas.core.theme_policy import BASE_THEME_IDS, parse_allowed_themes

logger = logging.getLogger(__name__)

BOOTSTRAP_TAG = '<script src="/theme-bootstrap.js"'

# Index files already reported as missing the bootstrap tag. Only dedupes the
# log line per process; it holds no request or user state.
_missing_tag_reported: set[str] = set()


def render_spa_index(
    index_path: Path,
    retro_themes_enabled: bool,
    allowed_themes: tuple[str, ...] | list[str] | None = None,
) -> str:
    """Stamp the live runtime gate and vetted allowed theme IDs before first paint."""
    html = index_path.read_text(encoding="utf-8")
    flag = "true" if retro_themes_enabled else "false"
    # Never interpolate arbitrary raw administrator input into HTML attributes.
    safe = parse_allowed_themes(",".join(allowed_themes or BASE_THEME_IDS))
    ids = ",".join(safe)
    if BOOTSTRAP_TAG not in html:
        # Without the tag the page ships neither the runtime flag nor the
        # allowlist, and first paint falls back to client-side policy only.
        # Say so once instead of serving the unstamped page silently.
        key = str(index_path)
        if key not in _missing_tag_reported:
            _missing_tag_reported.add(key)
            logger.warning(
                "SPA index has no theme bootstrap tag; theme policy is not stamped "
                "for first paint. Rebuild the frontend or restore the tag in index.html."
            )
        return html
    stamp = f'{BOOTSTRAP_TAG} data-retro-runtime="{flag}" data-allowed-themes="{ids}"'
    return html.replace(BOOTSTRAP_TAG, stamp, 1)
