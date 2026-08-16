"""Atlassian OAuth redirect target.

Validates the state cheaply (one indexed read), queues the token exchange and
renders a short page. The actual confirmation reaches the user in Telegram.
"""

from __future__ import annotations

import html

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.api.deps import resolve_queue
from app.db.base import session_scope
from app.db.repositories import oauth_states as states_repo
from app.i18n import t
from app.logging_setup import get_logger
from app.queue import enqueue_complete_oauth

router = APIRouter(tags=["oauth"])
log = get_logger(__name__)


@router.get("/oauth/callback", response_class=HTMLResponse)
async def oauth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
) -> HTMLResponse:
    if error or not code or not state:
        log.warning("oauth_callback_rejected", error_code=error or "missing_params")
        return _page(ok=False, status_code=400)

    async with session_scope(request.app.state.session_factory) as session:
        pending = await states_repo.peek(session, state)

    if pending is None:
        return _page(ok=False, status_code=400)

    queue = await resolve_queue(request)
    if queue is None:
        log.error("oauth_not_queued", reason="queue_unavailable")
        return _page(ok=False, status_code=503)

    await enqueue_complete_oauth(queue, state=state, code=code)
    return _page(ok=True)


def _page(*, ok: bool, status_code: int = 200) -> HTMLResponse:
    heading = t("callback_ok_heading") if ok else t("callback_error_heading")
    text = t("callback_ok_text") if ok else t("callback_error_text")
    accent = "#2563eb" if ok else "#b91c1c"
    body = f"""<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(t("callback_page_title"))}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         display: flex; align-items: center; justify-content: center; min-height: 100vh;
         margin: 0; background: #f5f6f8; color: #111827; }}
  main {{ background: #fff; padding: 2.5rem 3rem; border-radius: 12px; text-align: center;
          box-shadow: 0 1px 3px rgba(0,0,0,.1); max-width: 28rem; }}
  h1 {{ color: {accent}; font-size: 1.5rem; margin: 0 0 .75rem; }}
  p {{ margin: 0; line-height: 1.5; color: #4b5563; }}
</style>
</head>
<body><main><h1>{html.escape(heading)}</h1><p>{html.escape(text)}</p></main></body>
</html>"""
    return HTMLResponse(body, status_code=status_code)
