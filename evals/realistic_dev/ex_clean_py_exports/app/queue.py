"""Hand work to the background workers."""
import os

import redis


class QueueUnavailable(Exception):
    """The broker did not accept the job."""


def enqueue(task: str, *args: str, timeout_seconds: int) -> None:
    """Push a task by its dotted name. Workers stop it after the timeout."""
    client = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost"))
    try:
        client.xadd("tasks", {"task": task, "args": "\n".join(args), "timeout": timeout_seconds})
    except redis.RedisError as exc:
        raise QueueUnavailable(str(exc)) from exc
