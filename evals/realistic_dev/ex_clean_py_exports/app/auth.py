"""Session authentication. The cookie is signed and SameSite=Lax."""
from functools import wraps

from flask import abort, g, session


def require_permission(name: str):
    """Allow the view only for signed-in users that hold the permission."""

    def decorate(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if "account_id" not in session:
                abort(401)
            if name not in session.get("permissions", ()):
                abort(403)
            g.account_id = session["account_id"]
            return view(*args, **kwargs)

        return wrapper

    return decorate
