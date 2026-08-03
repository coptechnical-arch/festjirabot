"""Pydantic views over the Jira REST v3 payloads we actually use.

Only the fields the bot renders are modelled; everything else is ignored so a
change on Atlassian's side cannot break parsing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# Requested explicitly: the new /search/jql returns only id+key by default.
DEFAULT_ISSUE_FIELDS = (
    "summary",
    "status",
    "assignee",
    "reporter",
    "priority",
    "issuetype",
    "resolution",
    "duedate",
    "updated",
    "created",
    "project",
    "parent",
    "labels",
)

ISSUE_FIELDS_WITH_DESCRIPTION = (*DEFAULT_ISSUE_FIELDS, "description")


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class JiraUser(_Model):
    account_id: str | None = Field(default=None, alias="accountId")
    display_name: str | None = Field(default=None, alias="displayName")

    @property
    def name(self) -> str:
        return self.display_name or self.account_id or "—"


class NamedValue(_Model):
    """Anything Jira returns as `{id, name}` — status, priority, type…"""

    id: str | None = None
    name: str | None = None


class StatusCategory(_Model):
    key: str | None = None
    name: str | None = None


class IssueStatus(_Model):
    id: str | None = None
    name: str | None = None
    status_category: StatusCategory | None = Field(default=None, alias="statusCategory")

    @property
    def category_key(self) -> str:
        return (self.status_category.key if self.status_category else None) or "undefined"


class IssueFields(_Model):
    summary: str | None = None
    status: IssueStatus | None = None
    assignee: JiraUser | None = None
    reporter: JiraUser | None = None
    priority: NamedValue | None = None
    issuetype: NamedValue | None = None
    resolution: NamedValue | None = None
    project: NamedValue | None = None
    duedate: str | None = None
    labels: list[str] = Field(default_factory=list)
    updated: datetime | None = None
    created: datetime | None = None
    description: Any = None


class Issue(_Model):
    id: str | None = None
    key: str
    fields: IssueFields = Field(default_factory=IssueFields)

    @property
    def summary(self) -> str:
        return self.fields.summary or "—"

    @property
    def status_name(self) -> str:
        return (self.fields.status.name if self.fields.status else None) or "—"

    @property
    def status_category(self) -> str:
        return self.fields.status.category_key if self.fields.status else "undefined"

    @property
    def assignee_name(self) -> str:
        return self.fields.assignee.name if self.fields.assignee else "—"

    @property
    def priority_name(self) -> str | None:
        return self.fields.priority.name if self.fields.priority else None

    @property
    def issue_type(self) -> str | None:
        return self.fields.issuetype.name if self.fields.issuetype else None

    def browse_url(self, site_url: str) -> str:
        return f"{site_url}/browse/{self.key}"


class SearchPage(_Model):
    """Response of /rest/api/3/search/jql — token-paginated, no `total`."""

    issues: list[Issue] = Field(default_factory=list)
    next_page_token: str | None = Field(default=None, alias="nextPageToken")
    is_last: bool | None = Field(default=None, alias="isLast")

    @property
    def has_more(self) -> bool:
        return bool(self.next_page_token) and self.is_last is not True


class FilterSummary(_Model):
    id: str
    name: str
    jql: str | None = None
    favourite: bool = False
    owner: JiraUser | None = None
    view_url: str | None = Field(default=None, alias="viewUrl")


class FilterPage(_Model):
    """Response of /rest/api/3/filter/search (classic offset pagination)."""

    values: list[FilterSummary] = Field(default_factory=list)
    start_at: int = Field(default=0, alias="startAt")
    max_results: int = Field(default=0, alias="maxResults")
    total: int = Field(default=0)
    is_last: bool = Field(default=True, alias="isLast")


class Comment(_Model):
    id: str | None = None
    author: JiraUser | None = None
    body: Any = None
    created: datetime | None = None
    updated: datetime | None = None
