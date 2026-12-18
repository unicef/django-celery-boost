"""Worker side hooks."""

import logging
import time
from typing import Any

from celery.signals import task_received
from celery.worker import state as worker_state
from django.apps import apps
from django.conf import settings

from django_celery_boost.backends import get_backend

logger = logging.getLogger(__name__)

DEFAULT_REVOKED_CHECK_TIMEOUT = 10.0
_boost_task_names: frozenset[str] | None = None


def boost_task_names() -> frozenset[str]:
    """Names of the Celery tasks handled by a ``CeleryTaskModel``."""
    global _boost_task_names
    if _boost_task_names is None:
        from django_celery_boost.models import CeleryTaskModel

        names = set()
        for model in apps.get_models():
            if issubclass(model, CeleryTaskModel):
                name = getattr(model, "celery_task_name", None)
                if not isinstance(name, str) or not name:
                    name = getattr(model, "default_celery_task_name", "")
                if name:
                    names.add(name)
        _boost_task_names = frozenset(names)
    return _boost_task_names


def _is_revoked(backend: Any, task_id: str) -> bool | None:
    """Ask the revocation store, retrying while it is unavailable.

    Returns None when it is still unavailable after ``CELERY_BOOST_REVOKED_CHECK_TIMEOUT`` seconds.
    """
    timeout = getattr(settings, "CELERY_BOOST_REVOKED_CHECK_TIMEOUT", DEFAULT_REVOKED_CHECK_TIMEOUT)
    deadline = time.monotonic() + timeout
    delay = 0.2
    while True:
        try:
            return backend.is_revoked(task_id)
        except Exception:  # noqa: BLE001
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.exception("Cannot check whether task %s has been terminated", task_id)
                return None
            logger.warning("Revocation store unavailable, retrying task %s check in %.1fs", task_id, delay)
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 2.0)


@task_received.connect(weak=False, dispatch_uid="django_celery_boost.discard_terminated")
def discard_terminated(sender: Any = None, request: Any = None, **kwargs: Any) -> None:
    """Drop tasks terminated while they were waiting in the queue.

    Brokers that cannot remove a single queued message (RabbitMQ/AMQP) only
    flag the task as terminated (see ``QueueBackend.discard_queued``). The
    flagged id is added to the worker's revoked set before the task is handed
    to the pool, so Celery refuses to execute it. It works for any task class,
    but only tasks handled by a ``CeleryTaskModel`` are checked.

    If the revocation store stays unavailable the task is discarded as well: running a task
    the user asked to cancel is worse than failing one that can be queued again.

    ``request.type`` is the registered task name; ``request.name`` can be replaced by ``shadow_name``.
    """
    try:
        backend = get_backend(sender.app)
        if backend.supports_queue_removal or request.type not in boost_task_names():
            return
        revoked = _is_revoked(backend, request.id)
        if revoked is None:
            logger.error("Task %s discarded: its termination status is unknown", request.id)
        if revoked is not False:
            worker_state.revoked.add(request.id)
    except Exception:  # noqa: BLE001
        logger.exception("Cannot handle received task %s", getattr(request, "id", None))
