"""Access to the bucket with uploaded files."""


def size_of(key: str) -> int:
    """Size of the object in bytes."""
    raise NotImplementedError


def download_to(key: str, path: str) -> None:
    """Stream the object to a local file."""
    raise NotImplementedError


def upload_from(path: str, key: str) -> None:
    """Store a local file under the key, replacing an older version."""
    raise NotImplementedError
