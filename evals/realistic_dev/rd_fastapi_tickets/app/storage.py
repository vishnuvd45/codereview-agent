"""Object storage helpers for ticket attachments."""


def signed_url(storage_key: str, filename: str, expires_in: int) -> str:
    """Return a time-limited download link for the object."""
    raise NotImplementedError


def delete_later(storage_keys: list[str]) -> None:
    """Queue the objects for removal; missing keys are ignored by the worker."""
    raise NotImplementedError
