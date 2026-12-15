"""Worker side hooks."""

from __future__ import annotations

import logging
from typing import Any

from celery.signals import task_received
from celery.worker import state as worker_state

from django_celery_boost.backends import get_backend

logger = logging.getLogger(__name__)


@task_received.connect(weak=False, dispatch_uid="django_celery_boost.discard_terminated")
def discard_terminated(sender: Any = None, request: Any = None, **kwargs: Any) -> None:
    """Drop tasks terminated while they were waiting in the queue.

    Brokers that cannot remove a single queued message (RabbitMQ/AMQP) only
    flag the task as terminated (see ``QueueBackend.discard_queued``). The
    flagged id is added to the worker's revoked set before the task is handed
    to the pool, so Celery refuses to execute it. It works for any task class.
    """
    try:
        backend = get_backend(sender.app)
        if not backend.supports_queue_removal and backend.is_revoked(request.id):
            worker_state.revoked.add(request.id)
    except Exception:  # noqa: BLE001
        logger.exception("Cannot check whether task %s has been terminated", getattr(request, "id", None))
