"""Document storage: upload, share, download and housekeeping."""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import aiofiles
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.models import Document, Share, User
from app.security import current_user, require_admin

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["documents"])

STORAGE = Path(settings.storage_dir).resolve()
CHUNK = 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ALLOWED_TYPES = {"application/pdf", "image/png", "image/jpeg", "text/plain"}

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(current_user)]


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    content_type: str
    size: int
    created_at: datetime


class DocumentPatch(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class ShareIn(BaseModel):
    email: str = Field(max_length=254)
    days: int = Field(default=7, ge=1, le=90)


class ShareLink(BaseModel):
    token: str
    expires_at: datetime


class Usage(BaseModel):
    documents: int
    used_bytes: int
    quota_bytes: int


async def _owned(session: AsyncSession, user: User, document_id: int) -> Document:
    """The user's own document, or 404. Foreign documents look exactly like missing ones."""
    document = await session.scalar(
        select(Document).where(Document.id == document_id, Document.owner_id == user.id, Document.deleted_at.is_(None))
    )
    if document is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    return document


async def _used_bytes(session: AsyncSession, user_id: int) -> int:
    total = await session.scalar(
        select(func.coalesce(func.sum(Document.size), 0)).where(Document.owner_id == user_id, Document.deleted_at.is_(None))
    )
    return int(total or 0)


@router.get("", response_model=list[DocumentOut])
async def list_documents(
    session: Session,
    user: CurrentUser,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[Document]:
    query = select(Document).where(Document.owner_id == user.id, Document.deleted_at.is_(None))
    if q:
        query = query.where(Document.name.icontains(q, autoescape=True))
    rows = await session.scalars(query.order_by(Document.created_at.desc(), Document.id.desc()).limit(limit).offset(offset))
    return list(rows)


@router.get("/usage", response_model=Usage)
async def usage(session: Session, user: CurrentUser) -> Usage:
    count = await session.scalar(
        select(func.count(Document.id)).where(Document.owner_id == user.id, Document.deleted_at.is_(None))
    )
    return Usage(documents=count or 0, used_bytes=await _used_bytes(session, user.id), quota_bytes=user.quota_bytes)


@router.post("", response_model=DocumentOut, status_code=status.HTTP_201_CREATED)
async def upload(file: UploadFile, session: Session, user: CurrentUser) -> Document:
    if file.content_type not in ALLOWED_TYPES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "file type not allowed")
    if not file.filename:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "file name missing")

    folder = STORAGE / str(user.id)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / file.filename

    digest = hashlib.sha256()
    size = 0
    try:
        async with aiofiles.open(target, "wb") as out:
            while chunk := await file.read(CHUNK):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "file too large")
                digest.update(chunk)
                await out.write(chunk)
        if await _used_bytes(session, user.id) + size > user.quota_bytes:
            raise HTTPException(status.HTTP_507_INSUFFICIENT_STORAGE, "storage quota exceeded")
    except HTTPException:
        target.unlink(missing_ok=True)
        raise

    document = Document(
        owner_id=user.id,
        name=file.filename,
        path=str(target),
        content_type=file.content_type,
        size=size,
        sha256=digest.hexdigest(),
    )
    session.add(document)
    await session.commit()
    await session.refresh(document)
    return document


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(document_id: int, session: Session, user: CurrentUser) -> Document:
    return await _owned(session, user, document_id)


@router.patch("/{document_id}", response_model=DocumentOut)
async def rename_document(document_id: int, patch: DocumentPatch, session: Session, user: CurrentUser) -> Document:
    document = await _owned(session, user, document_id)
    document.name = patch.name.strip() or document.name
    await session.commit()
    await session.refresh(document)
    return document


@router.get("/{document_id}/content")
async def download(document_id: int, session: Session, user: CurrentUser) -> FileResponse:
    document = await session.get(Document, document_id)
    if document is None or document.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    path = Path(document.path)
    if not path.is_file():
        logger.error("file of document %d is missing", document.id)
        raise HTTPException(status.HTTP_410_GONE, "the file is no longer available")
    logger.info("user %d downloads document %d", user.id, document.id)
    return FileResponse(path, media_type=document.content_type, filename=document.name)


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(document_id: int, session: Session, user: CurrentUser) -> None:
    document = await _owned(session, user, document_id)
    document.deleted_at = datetime.now(UTC)
    await session.execute(delete(Share).where(Share.document_id == document.id))
    await session.commit()


@router.post("/{document_id}/shares", response_model=ShareLink, status_code=status.HTTP_201_CREATED)
async def share_document(document_id: int, body: ShareIn, session: Session, user: CurrentUser) -> ShareLink:
    document = await _owned(session, user, document_id)
    share = Share(
        document_id=document.id,
        email=body.email.strip().lower(),
        token=secrets.token_urlsafe(32),
        expires_at=datetime.now(UTC) + timedelta(days=body.days),
    )
    session.add(share)
    await session.commit()
    return ShareLink(token=share.token, expires_at=share.expires_at)


@router.get("/shared/{token}/content")
async def download_shared(token: str, session: Session) -> FileResponse:
    """Download with a share link. The link itself is the permission, so no login is needed."""
    row = (
        await session.execute(
            select(Share, Document)
            .join(Document, Document.id == Share.document_id)
            .where(Share.token == token, Share.expires_at > datetime.now(UTC), Document.deleted_at.is_(None))
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "link not found")
    share, document = row
    path = Path(document.path)
    if not path.is_file():
        raise HTTPException(status.HTTP_410_GONE, "the file is no longer available")
    await session.execute(update(Share).where(Share.id == share.id).values(downloads=Share.downloads + 1))
    await session.commit()
    return FileResponse(path, media_type=document.content_type, filename=document.name)


@router.delete("/{document_id}/shares", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_shares(document_id: int, session: Session, user: CurrentUser) -> None:
    document = await _owned(session, user, document_id)
    await session.execute(delete(Share).where(Share.document_id == document.id))
    await session.commit()


admin = APIRouter(prefix="/admin/documents", tags=["admin"])


@admin.get("/usage", dependencies=[Depends(require_admin)])
async def usage_by_user(session: Session) -> list[dict[str, int]]:
    rows = await session.execute(
        select(Document.owner_id, func.count(Document.id), func.coalesce(func.sum(Document.size), 0))
        .where(Document.deleted_at.is_(None))
        .group_by(Document.owner_id)
        .order_by(func.sum(Document.size).desc())
        .limit(100)
    )
    return [{"user_id": owner, "documents": count, "bytes": int(size)} for owner, count, size in rows]


@admin.post("/purge", dependencies=[Depends(require_admin)])
async def purge_deleted(session: Session, days: Annotated[int, Query(ge=1, le=365)] = 30) -> dict[str, int]:
    """Remove the files of documents that were deleted more than `days` days ago."""
    limit = datetime.now(UTC) - timedelta(days=days)
    documents = list(await session.scalars(select(Document).where(Document.deleted_at < limit).limit(500)))
    for document in documents:
        Path(document.path).unlink(missing_ok=True)
        await session.delete(document)
    await session.commit()
    return {"purged": len(documents)}


@admin.post("/{document_id}/transfer")
async def transfer_ownership(document_id: int, new_owner_id: int, session: Session, user: CurrentUser) -> DocumentOut:
    """Give a document to another user, for example when somebody leaves the company."""
    document = await session.get(Document, document_id)
    new_owner = await session.get(User, new_owner_id)
    if document is None or new_owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document or user not found")
    document.owner_id = new_owner.id
    await session.commit()
    await session.refresh(document)
    logger.info("document %d now belongs to user %d (by %d)", document.id, new_owner.id, user.id)
    return DocumentOut.model_validate(document)
