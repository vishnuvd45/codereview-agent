"""Settings and database session for the routes."""
from collections.abc import AsyncIterator

from fastapi import Request
from pydantic import SecretStr
from pydantic_settings import BaseSettings
from sqlalchemy.ext.asyncio import AsyncSession


class Settings(BaseSettings):
    # Two secrets are active while a secret is being rotated.
    billing_webhook_secrets: list[SecretStr]


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session
