"""Jira, in the cloud or on a server of your own (REST API version 2, which both have)."""
from __future__ import annotations

import os
import re

from integrations.base import Draft, JiraConfig, TicketError, call, token, trusted

KEY = re.compile(r"/browse/([A-Za-z][A-Za-z0-9_]*-\d+)$")


def _code(text: str) -> str:
    """Code in Jira's markup; the end mark in it is broken up, so that the code cannot end its own block."""
    return "{code}\n" + re.sub(r"\{(code|noformat)", "{ \\1", text) + "\n{code}"


def _text(text: str) -> str:
    """Plain text: no macros, links, pictures or mentions."""
    return re.sub(r"([\[\]{}!|*_\\^~])", r"\\\1", text)


class Jira:
    name = "Jira"

    def __init__(self, config: JiraConfig) -> None:
        self.config = config

    def _headers(self) -> dict[str, str]:
        import base64
        secret = token(self.config.api_token_env)
        mail = os.getenv("JIRA_EMAIL", "").strip()     # the cloud wants the account with its token, a server of your own only the token
        return {"Authorization": f"Basic {base64.b64encode(f'{mail}:{secret}'.encode()).decode()}" if mail else f"Bearer {secret}", "Accept": "application/json"}

    @property
    def _base(self) -> str:
        return trusted(self.config.url, "JIRA_URL")

    def body(self, d: Draft) -> str:
        parts = [_text(d.message), f"*Where:* {{{{{_text(d.where)}}}}}"]
        if d.code:
            parts.append(_code(d.code))
        if d.suggestion:
            parts.append("*Suggested fix:*\n" + _code(d.suggestion))
        if d.link:
            parts.append(f"*Pull request:* {d.link}")
        return "\n\n".join([*parts, f"_Found by CodeReview Agent{', ' + _text(d.source) if d.source else ''}._"])[:30_000]

    def create(self, draft: Draft) -> str:
        c = self.config
        data = call("POST", f"{self._base}/rest/api/2/issue", headers=self._headers(),
                    json={"fields": {"project": {"key": c.project}, "issuetype": {"name": c.issue_type}, "summary": draft.title, "description": self.body(draft), "labels": list(c.labels)}})
        if not isinstance(data, dict) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-\d+", str(data.get("key"))):
            raise TicketError("Jira did not say which ticket it made")
        return f"{self._base}/browse/{data['key']}"

    def owns(self, url: str) -> bool:
        return url.startswith(self.config.url.rstrip("/") + "/browse/") and bool(KEY.search(url))

    def closed(self, url: str) -> bool:
        key = KEY.search(url)
        if key is None:
            raise TicketError("not a Jira ticket")
        data = call("GET", f"{self._base}/rest/api/2/issue/{key[1]}?fields=status", headers=self._headers())
        try:
            return data["fields"]["status"]["statusCategory"]["key"] == "done"
        except (KeyError, TypeError) as e:
            raise TicketError("Jira did not say how the ticket stands") from e
