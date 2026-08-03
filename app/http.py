"""Shared httpx client factory.

One pooled AsyncClient per process; every call carries an explicit timeout.
"""

from __future__ import annotations

import httpx

from app.config import Settings

USER_AGENT = "jira-tg-bot/0.1 (+internal)"


def create_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=settings.jira_connect_timeout,
            read=settings.jira_read_timeout,
            write=settings.jira_read_timeout,
            pool=settings.jira_connect_timeout,
        ),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,
    )
