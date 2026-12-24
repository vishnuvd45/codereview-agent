"""Request dependencies: database session and the signed-in user."""
from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.models import User


def get_db(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """User resolved by the auth middleware, which stores the verified id on the request."""
    user_id = getattr(request.state, "user_id", None)
    user = db.get(User, user_id) if user_id is not None else None
    if user is None or not user.active:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def require_agent(user: User = Depends(get_current_user)) -> User:
    if user.role not in ("agent", "admin"):
        raise HTTPException(status_code=403, detail="Agent role required")
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    return user
