"""Linear (GraphQL API)."""
from __future__ import annotations

import re
from typing import Any

from integrations.base import Draft, LinearConfig, TicketError, call, token

API = "https://api.linear.app/graphql"
URL = re.compile(r"^https://linear\.app/[\w-]+/issue/([A-Za-z][A-Za-z0-9]*-\d+)(?:/|$)")
PRIORITY = {"critical": 1, "high": 2, "medium": 3, "low": 4}


class Linear:
    name = "Linear"

    def __init__(self, config: LinearConfig) -> None:
        self.config = config
        self._team = ""
        self._labels: list[str] = []

    def _ask(self, query: str, **variables: Any) -> dict:
        data = call("POST", API, headers={"Authorization": token(self.config.api_key_env)}, json={"query": query, "variables": variables})
        if errors := data.get("errors"):
            raise TicketError(f"Linear: {'; '.join(str(e.get('message', e))[:200] for e in errors[:3])}")
        return data.get("data") or {}

    def _find_team(self) -> str:
        if not self._team:
            found = self._ask("query($n: String!) { teams(filter: {or: [{name: {eqIgnoreCase: $n}}, {key: {eqIgnoreCase: $n}}]}) { nodes { id labels { nodes { id name } } } } }", n=self.config.team)
            nodes = (found.get("teams") or {}).get("nodes") or []
            if not nodes:
                raise TicketError(f"Linear has no team called {self.config.team}")
            self._team = nodes[0]["id"]
            known = {x["name"].lower(): x["id"] for x in (nodes[0].get("labels") or {}).get("nodes", [])}
            self._labels = [known[n.lower()] for n in self.config.labels if n.lower() in known]
        return self._team

    def body(self, d: Draft) -> str:
        def code(text: str) -> str:
            fence = "`" * max(3, 1 + max((len(x) for x in re.findall(r"`+", text)), default=0))
            return f"{fence}\n{text}\n{fence}"
        plain = re.sub(r"([\\\[\]!<@*_`])", r"\\\1", d.message)
        parts = [plain, "**Where:** `" + d.where.replace("`", "'") + "`"]
        if d.code:
            parts.append(code(d.code))
        if d.suggestion:
            parts.append("**Suggested fix:**\n\n" + code(d.suggestion))
        if d.link:
            parts.append(f"**Pull request:** {d.link}")
        return "\n\n".join([*parts, f"Found by CodeReview Agent{', ' + d.source if d.source else ''}."])[:30_000]

    def create(self, draft: Draft) -> str:
        team = self._find_team()
        made = self._ask("mutation($i: IssueCreateInput!) { issueCreate(input: $i) { success issue { url } } }",
                         i={"teamId": team, "title": draft.title, "description": self.body(draft), "priority": PRIORITY.get(draft.severity, 0), "labelIds": self._labels}).get("issueCreate") or {}
        url = (made.get("issue") or {}).get("url") or ""
        if not made.get("success") or not URL.match(url):
            raise TicketError("Linear did not make the ticket")
        return url

    def owns(self, url: str) -> bool:
        return bool(URL.match(url))

    def closed(self, url: str) -> bool:
        key = URL.match(url)
        if key is None:
            raise TicketError("not a Linear ticket")
        issue = self._ask("query($id: String!) { issue(id: $id) { state { type } } }", id=key[1]).get("issue")
        if not issue:
            raise TicketError("Linear does not know this ticket")
        return issue["state"]["type"] in ("completed", "canceled")
