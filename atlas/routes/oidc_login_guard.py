"""Stopping an automatic OIDC sign-in loop (issue #1292).

When something between the browser and a usable session keeps failing -- an
unreachable session store, replicas that disagree on a secret, a callback the
IdP keeps rejecting -- the page navigation is sent to sign in, the IdP signs
the user in silently, the callback fails, and the next navigation starts it
all again. The browser bounces between Atlas and the IdP until it gives up.

The login route counts the sign-ins this browser started recently (in the
signed session cookie, so it holds on whichever replica serves the request)
and, past a small limit, answers with a page that explains the problem and
offers a manual retry instead of redirecting to the IdP again. A completed
login clears the count.
"""

from __future__ import annotations

import html
import time
from typing import Any, List, MutableMapping
from urllib.parse import urlencode

from fastapi.responses import HTMLResponse

# Session key holding the start times of recent sign-in attempts.
LOGIN_ATTEMPTS_KEY = "oidc_login_attempts"
# Sign-ins started within the window before the loop is stopped.
MAX_LOGIN_ATTEMPTS = 6
LOGIN_ATTEMPT_WINDOW_SECONDS = 120
RETRY_AFTER_SECONDS = 30


def _recent_attempts(session: MutableMapping[str, Any], now: float) -> List[int]:
    raw = session.get(LOGIN_ATTEMPTS_KEY)
    if not isinstance(raw, list):
        return []
    cutoff = now - LOGIN_ATTEMPT_WINDOW_SECONDS
    return [int(t) for t in raw if isinstance(t, (int, float)) and t >= cutoff][-MAX_LOGIN_ATTEMPTS:]


def login_loop_detected(session: MutableMapping[str, Any], *, retry: bool) -> bool:
    """Record this sign-in attempt; True when it should not go to the IdP.

    ``retry`` is the user's explicit click on the retry link: it starts a
    fresh count, so a person can always try again, while an automatic loop
    (which never carries it) stays stopped.
    """
    now = time.time()
    attempts = [] if retry else _recent_attempts(session, now)
    if len(attempts) >= MAX_LOGIN_ATTEMPTS:
        session[LOGIN_ATTEMPTS_KEY] = attempts
        return True
    attempts.append(int(now))
    session[LOGIN_ATTEMPTS_KEY] = attempts
    return False


def clear_login_attempts(session: MutableMapping[str, Any]) -> None:
    session.pop(LOGIN_ATTEMPTS_KEY, None)


def login_loop_response(return_to: str) -> HTMLResponse:
    """A self-contained page (no external assets) offering a manual retry."""
    retry_url = "/auth/oidc/login?" + urlencode({"next": return_to, "retry": "1"})
    body = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign-in paused</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="font-family: sans-serif; max-width: 36rem; margin: 4rem auto; padding: 0 1rem;">
<h1>Sign-in paused</h1>
<p>Sign-in was attempted several times in a row without completing, so it has
been paused to avoid an endless redirect loop. This is usually temporary.</p>
<p><a href="{html.escape(retry_url, quote=True)}">Try signing in again</a></p>
<p>If this keeps happening, contact your administrator.</p>
</body>
</html>
"""
    return HTMLResponse(
        body,
        status_code=429,
        headers={"Cache-Control": "no-store", "Retry-After": str(RETRY_AFTER_SECONDS)},
    )
