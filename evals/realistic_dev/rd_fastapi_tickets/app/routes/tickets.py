"""Support ticket endpoints.

Customers work with the tickets they opened themselves. Agents and admins see
the whole queue, can leave internal notes and move tickets between each other.
"""
import logging
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import storage
from app.deps import get_current_user, get_db, require_admin, require_agent
from app.models import Attachment, Comment, Ticket, User, utcnow

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tickets", tags=["tickets"])

DOWNLOAD_LINK_SECONDS = 300

Priority = Literal["low", "normal", "high", "urgent"]
Status = Literal["open", "pending", "closed"]


class TicketCreate(BaseModel):
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=1, max_length=20_000)
    priority: Priority = "normal"


class TicketOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    requester_id: int
    assignee_id: int | None
    subject: str
    status: str
    priority: str
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None


class TicketPage(BaseModel):
    items: list[TicketOut]
    total: int
    page: int
    per_page: int


class CommentCreate(BaseModel):
    body: str = Field(min_length=1, max_length=20_000)
    internal: bool = False


class CommentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    author_id: int
    body: str
    internal: bool
    created_at: datetime


class AttachmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    size_bytes: int


class DownloadLink(BaseModel):
    filename: str
    url: str
    expires_in: int


class ReassignRequest(BaseModel):
    from_agent_id: int
    to_agent_id: int


def _visible_ticket(db: Session, ticket_id: int, user: User, *, lock: bool = False) -> Ticket:
    """Load a ticket the user may see.

    Someone else's ticket answers 404 as well, so ids cannot be enumerated.
    """
    stmt = select(Ticket).where(Ticket.id == ticket_id)
    if not user.is_staff:
        stmt = stmt.where(Ticket.requester_id == user.id)
    if lock:
        stmt = stmt.with_for_update()
    ticket = db.scalars(stmt).one_or_none()
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket


@router.get("", response_model=TicketPage)
def list_tickets(
    status_filter: Status | None = Query(default=None, alias="status"),
    q: str | None = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=25, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Newest tickets first, limited to the caller's own unless they are staff."""
    conditions = []
    if not user.is_staff:
        conditions.append(Ticket.requester_id == user.id)
    if status_filter:
        conditions.append(Ticket.status == status_filter)
    if q:
        conditions.append(Ticket.subject.icontains(q, autoescape=True))

    total = db.scalar(select(func.count()).select_from(Ticket).where(*conditions))
    rows = db.scalars(
        select(Ticket)
        .where(*conditions)
        .order_by(Ticket.created_at.desc(), Ticket.id.desc())
        .offset(page * per_page)
        .limit(per_page)
    ).all()
    return TicketPage(items=rows, total=total, page=page, per_page=per_page)


@router.post("", response_model=TicketOut, status_code=status.HTTP_201_CREATED)
def create_ticket(
    payload: TicketCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Open a ticket; the description becomes its first comment."""
    ticket = Ticket(requester_id=user.id, subject=payload.subject, priority=payload.priority)
    ticket.comments.append(Comment(author_id=user.id, body=payload.body))
    db.add(ticket)
    db.commit()
    logger.info("ticket %s opened by user %s", ticket.id, user.id)
    return ticket


@router.post("/reassign")
def reassign_tickets(
    payload: ReassignRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Hand every unfinished ticket of one agent to another, e.g. before a leave."""
    target = db.get(User, payload.to_agent_id)
    if target is None or not target.active or not target.is_staff:
        raise HTTPException(status_code=422, detail="Target must be an active agent")
    result = db.execute(
        update(Ticket)
        .where(Ticket.assignee_id == payload.from_agent_id, Ticket.status != "closed")
        .values(assignee_id=target.id)
    )
    db.commit()
    logger.info(
        "admin %s moved %s tickets from %s to %s",
        admin.id, result.rowcount, payload.from_agent_id, target.id,
    )
    return {"moved": result.rowcount}


@router.get("/attachments/{attachment_id}", response_model=DownloadLink)
def download_attachment(
    attachment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return a short-lived link to the stored file."""
    attachment = db.get(Attachment, attachment_id)
    if attachment is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    url = storage.signed_url(
        attachment.storage_key, attachment.filename, expires_in=DOWNLOAD_LINK_SECONDS
    )
    logger.info("user %s fetched attachment %s", user.id, attachment.id)
    return DownloadLink(filename=attachment.filename, url=url, expires_in=DOWNLOAD_LINK_SECONDS)


@router.get("/{ticket_id}", response_model=TicketOut)
def get_ticket(
    ticket_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return _visible_ticket(db, ticket_id, user)


@router.get("/{ticket_id}/comments", response_model=list[CommentOut])
def list_comments(
    ticket_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Conversation in order. Internal notes are shown to staff only."""
    ticket = _visible_ticket(db, ticket_id, user)
    stmt = select(Comment).where(Comment.ticket_id == ticket.id)
    if not user.is_staff:
        stmt = stmt.where(Comment.internal.is_(False))
    return db.scalars(stmt.order_by(Comment.created_at, Comment.id)).all()


@router.post(
    "/{ticket_id}/comments", response_model=CommentOut, status_code=status.HTTP_201_CREATED
)
def add_comment(
    ticket_id: int,
    payload: CommentCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Reply on a ticket. A customer reply puts a pending ticket back in the queue."""
    if payload.internal and not user.is_staff:
        raise HTTPException(status_code=403, detail="Only staff can write internal notes")
    ticket = _visible_ticket(db, ticket_id, user, lock=True)
    if ticket.status == "closed":
        raise HTTPException(status_code=409, detail="Ticket is closed")

    comment = Comment(
        ticket_id=ticket.id, author_id=user.id, body=payload.body, internal=payload.internal
    )
    db.add(comment)
    if user.id == ticket.requester_id and ticket.status == "pending":
        ticket.status = "open"
    ticket.updated_at = utcnow()
    db.commit()
    return comment


@router.get("/{ticket_id}/attachments", response_model=list[AttachmentOut])
def list_attachments(
    ticket_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ticket = _visible_ticket(db, ticket_id, user)
    return ticket.attachments


@router.post("/{ticket_id}/claim", response_model=TicketOut)
def claim_ticket(
    ticket_id: int,
    db: Session = Depends(get_db),
    agent: User = Depends(require_agent),
):
    """Take an unassigned ticket from the queue."""
    ticket = _visible_ticket(db, ticket_id, agent)
    if ticket.status == "closed":
        raise HTTPException(status_code=409, detail="Ticket is closed")
    if ticket.assignee_id is not None:
        raise HTTPException(status_code=409, detail="Ticket is already assigned")
    ticket.assignee_id = agent.id
    db.commit()
    logger.info("ticket %s claimed by agent %s", ticket.id, agent.id)
    return ticket


@router.post("/{ticket_id}/close", response_model=TicketOut)
def close_ticket(
    ticket_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Close a ticket. Customers may close their own; closing twice changes nothing."""
    ticket = _visible_ticket(db, ticket_id, user, lock=True)
    if ticket.status != "closed":
        ticket.status = "closed"
        ticket.closed_at = utcnow()
        db.commit()
        logger.info("ticket %s closed by user %s", ticket.id, user.id)
    return ticket


@router.delete("/{ticket_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_ticket(
    ticket_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_user),
):
    """Permanently remove a ticket with its conversation and files (privacy requests)."""
    ticket = _visible_ticket(db, ticket_id, admin)
    storage_keys = [attachment.storage_key for attachment in ticket.attachments]
    db.delete(ticket)
    db.commit()
    storage.delete_later(storage_keys)
    logger.info("ticket %s deleted by admin %s", ticket_id, admin.id)
