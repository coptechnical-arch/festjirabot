"""Jira webhook receiver.

Dynamic webhooks are not signed, so the shared secret lives in the path and is
compared in constant time. The handler stores the event and enqueues a job —
nothing else. Jira retries anything slow, which would duplicate work.
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from app.db.base import session_scope
from app.logging_setup import get_logger
from app.pipeline.inbox import parse_event, store_event
from app.queue import enqueue_process_event

router = APIRouter(tags=["jira"])
log = get_logger(__name__)


@router.post("/webhooks/jira/{secret}")
async def jira_webhook(secret: str, request: Request) -> dict[str, Any]:
    expected = request.app.state.settings.jira_webhook_secret.get_secret_value()
    if not hmac.compare_digest(secret, expected):
        log.warning("jira_webhook_bad_secret")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")

    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="bad payload")

    parsed = parse_event(payload)
    async with session_scope(request.app.state.session_factory) as session:
        event_id = await store_event(session, payload, parsed)

    if event_id is None:
        # Jira redelivered something already accepted — acknowledge and stop.
        log.info("jira_event_duplicate", issue_key=parsed.issue_key)
        return {"ok": True, "duplicate": True}

    await enqueue_process_event(request.app.state.redis, event_id)
    log.info(
        "jira_event_accepted",
        event_id=event_id,
        issue_key=parsed.issue_key,
        webhook_event=parsed.webhook_event,
    )
    return {"ok": True}
