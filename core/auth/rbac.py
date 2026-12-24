"""Who may do what. Every role can do what the roles before it can."""
from __future__ import annotations

ROLES = ("viewer", "developer", "manager", "admin")
TITLE = {"viewer": "Viewer", "developer": "Developer", "manager": "Manager", "admin": "Admin"}
DOES = {"viewer": "sees reviews and the dashboard", "developer": "also starts reviews, dismisses and rates findings", "manager": "also changes the review settings, deletes reviews and makes tickets",
        "admin": "also manages people, repositories and keys, and sees the audit log"}
# permission -> the first role that has it
NEEDS = {"dashboard.view": "viewer", "review.view": "viewer", "review.run": "developer", "finding.dismiss": "developer", "feedback.give": "developer", "settings.edit": "manager", "review.delete": "manager",
         "tickets.create": "manager", "repos.manage": "admin", "users.manage": "admin", "keys.manage": "admin", "audit.view": "admin"}


def may(role: str, permission: str) -> bool:
    """Whether a role has a permission. Unknown roles have none; an unknown permission is a mistake in the program."""
    return role in ROLES and ROLES.index(role) >= ROLES.index(NEEDS[permission])


def permission_for(method: str, path: str) -> str:
    """What a request to the REST API needs. A new endpoint that changes something needs a developer, unless it is listed here."""
    if path.startswith("/api/audit"):
        return "audit.view"
    if method in ("GET", "HEAD", "OPTIONS"):
        return "review.view"
    if method == "DELETE":
        return "review.delete"
    if "/feedback" in path:
        return "feedback.give"
    return "review.run"


def highest(roles: list[str]) -> str:
    """The role with the most rights, "" for none."""
    known = [r for r in roles if r in ROLES]
    return max(known, key=ROLES.index) if known else ""
