from __future__ import annotations

import base64
import json
import logging
from typing import TYPE_CHECKING, Any, Callable, Generator

import sentry_sdk
from celery import states, Signature
from celery.app.base import Celery
from concurrency.api import concurrency_disable_increment
from concurrency.fields import AutoIncVersionField
from django.conf import settings
from django.core import checks
from django.db import models
from django.utils import timezone
from django.utils.functional import classproperty
from django.utils.module_loading import import_string
from django.utils.translation import gettext as _

from django_celery_boost.backends import CacheStore, QueueBackend, get_backend
from django_celery_boost.signals import task_queued, task_revoked, task_terminated, task_canceled
from django_celery_boost.task import TaskRunFromSignature

if TYPE_CHECKING:
    import celery.app.control
    from celery.result import AsyncResult

logger = logging.getLogger(__name__)

CELERY_BOOST_TRACKING_TTL = getattr(settings, "CELERY_BOOST_TRACKING_TTL", 86400 * 2)
CELERY_BOOST_TRACKING_KEY_PREFIX = getattr(settings, "CELERY_BOOST_TRACKING_KEY_PREFIX", "celery:task:tracking")


APP_LABEL = "app_label"
MODEL_NAME = "model_name"


class InvalidTaskBase(TypeError):
    def __init__(self, task_handler_name: str):
        super().__init__(
            f"{task_handler_name} must be a TaskRunFromSignature instance. Use base argument with shared_task or app.task decorator."
        )


class CeleryManager:
    pass


class CeleryTaskModel(models.Model):
    STARTED = states.STARTED  # (task has been started)
    SUCCESS = states.SUCCESS  # (task executed successfully)
    PENDING = states.PENDING  # (waiting for execution or unknown task id)
    FAILURE = states.FAILURE  # (task execution resulted in exception)
    RETRY = states.RETRY  # (task is being retried)
    REVOKED = states.REVOKED  # (task has been revoked)
    RECEIVED = states.RECEIVED  # Task was received by a worker (only used in events).
    REJECTED = states.REJECTED  # #: Task was rejected (only used in events).

    DONE = "DONE"  # task hae successfully processed
    PROGRESS = "PROGRESS"  # task is in progress: NOTE: must be handled by the task
    QUEUED = "QUEUED"  # (task exists in Redis but unknown to Celery)
    CANCELED = "CANCELED"  # (task is canceled BEFORE worker fetch it)
    NOT_SCHEDULED = "Not scheduled"
    MISSING = "MISSING"  # Task seems scheduled (it has a ResultID, but is not present in Celery)
    UNKNOWN = "UNKNOWN"  # Task is UNKNOWN

    ACTIVE_STATUSES = frozenset({states.PENDING, states.RECEIVED, states.STARTED, states.RETRY, QUEUED})
    TERMINATED_STATUSES = frozenset({states.REJECTED, states.REVOKED, states.FAILURE})

    version = AutoIncVersionField()
    description = models.CharField(max_length=255, blank=True, null=True)

    curr_async_result_id = models.CharField(
        max_length=36,
        blank=True,
        null=True,
        editable=False,
        help_text="Current (active) AsyncResult is",
    )
    last_async_result_id = models.CharField(
        max_length=36,
        blank=True,
        null=True,
        editable=False,
        help_text="Latest executed AsyncResult is",
    )
    datetime_created = models.DateTimeField(auto_now_add=True, help_text="Creation date and time")
    datetime_queued = models.DateTimeField("Queued At", blank=True, null=True, help_text="Queueing date and time")
    repeatable = models.BooleanField(default=False, blank=True, help_text="Indicate if the job can be repeated as-is")

    celery_history = models.JSONField(default=dict, blank=True, null=False, editable=False)
    local_status = models.CharField(max_length=100, default="", blank=True, null=True, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="%(app_label)s_%(class)s_jobs",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    group_key = models.CharField(
        max_length=255,
        blank=True,
        editable=False,
        null=True,
        help_text="Tasks with the same group key will not run in parallel",
    )
    default_celery_task_name: str = ""
    "FQN of the task processing this Model's instances"

    celery_task_queue: str = settings.CELERY_TASK_DEFAULT_QUEUE
    """Name of the queue this task connected to.
    Only need to be specified if different from `settings.CELERY_TASK_DEFAULT_QUEUE`"""

    celery_task_revoked_queue: str = settings.CELERY_TASK_REVOKED_QUEUE
    """Name of the queue where revoked tasks are stored.
    Only need to be specified if different from `settings.CELERY_TASK_REVOKED_QUEUE`"""

    _celery_app: Celery | None = None

    class Meta:
        abstract = True
        default_permissions = (
            "add",
            "change",
            "delete",
            "view",
            "queue",
            "terminate",
            "inspect",
            "revoke",
        )

    def __str__(self):
        return self.description or f"Background Job #{self.pk}"

    @classproperty
    def celery_app(cls) -> "celery.app.base.Celery":  # noqa
        if not cls._celery_app:
            from celery import current_app as app

            cls._celery_app = app
        return cls._celery_app

    @classproperty
    def queue_backend(cls) -> QueueBackend:  # noqa
        """Broker specific operations (Redis, RabbitMQ/AMQP, ...)."""
        return get_backend(cls.celery_app)

    @property
    def celery_task_name(self):  # pragma: no cover
        return self.default_celery_task_name

    @classmethod
    def check(cls, **kwargs):
        errors = super().check(**kwargs)
        if not cls.celery_task_name:
            errors.append(
                checks.Warning(
                    "'%s' does not have a Celery task name." % cls._meta,
                    id="django_celery_boost.E001",
                )
            )
        else:
            try:
                import_string(cls.celery_task_name)
            except ImportError:
                errors.append(
                    checks.Error(
                        "'%s': Cannot import Celery task '%s'" % (cls._meta, cls.celery_task_name),
                        id="django_celery_boost.E002",
                    )
                )
            else:
                cls.celery_app.autodiscover_tasks()
                if cls.celery_task_name not in cls.celery_app.tasks:
                    errors.append(
                        checks.Error(
                            "'%s' is using a non registered Celery task. (%s)" % (cls._meta, cls.celery_task_name),
                            id="django_celery_boost.E003",
                        )
                    )

        errors.extend(cls._check_tracking_store())
        return errors

    @classmethod
    def _check_tracking_store(cls) -> list:
        """System checks about how the broker and the tracking store are configured."""
        errors: list = []
        try:
            backend = cls.queue_backend
            if isinstance(backend.store, CacheStore):
                alias = backend.store.alias
                if alias not in settings.CACHES:
                    # without it every tracking/revocation call fails (and workers discard tasks)
                    return [
                        checks.Error(
                            "'%s': CELERY_BOOST_TRACKING_CACHE refers to the unknown cache '%s'." % (cls._meta, alias),
                            hint="Use one of the aliases defined in settings.CACHES: %s."
                            % ", ".join(sorted(settings.CACHES)),
                            id="django_celery_boost.E001",
                        )
                    ]
                config = settings.CACHES[alias]
                engine = config["BACKEND"]
                if engine.endswith(("LocMemCache", "DummyCache")):
                    errors.append(
                        checks.Warning(
                            "'%s': cache '%s' is not shared between processes. "
                            "Progress tracking and task revocation will not work." % (cls._meta, alias),
                            hint="Set CELERY_BOOST_TRACKING_CACHE to a shared cache (Redis, Memcached, database).",
                            id="django_celery_boost.W001",
                        )
                    )
                elif engine.endswith(("DatabaseCache", "FileBasedCache")) and not config.get("OPTIONS", {}).get(
                    "MAX_ENTRIES"
                ):
                    errors.append(
                        checks.Warning(
                            "'%s': cache '%s' evicts entries once it holds %s of them (Django default "
                            "MAX_ENTRIES). Evicted revocation markers let a terminated task run."
                            % (cls._meta, alias, 300),
                            hint="Set OPTIONS['MAX_ENTRIES'] according to the expected number of queued tasks.",
                            id="django_celery_boost.W003",
                        )
                    )
            if not backend.supports_queue_listing and not cls.celery_app.conf.task_track_started:
                errors.append(
                    checks.Warning(
                        "'%s': 'task_track_started' is disabled. On this broker a running task cannot be told "
                        "from a queued one: it is reported PENDING and cooperative cancellation is "
                        "unavailable." % cls._meta,
                        hint="Set CELERY_TASK_TRACK_STARTED = True.",
                        id="django_celery_boost.W002",
                    )
                )
        except Exception:  # noqa: BLE001  # pragma: no cover
            logger.debug("Cannot check tracking store", exc_info=True)
        return errors

    @classmethod
    def get_queue_entries(cls):
        return cls.queue_backend.queue_entries(cls.celery_task_queue)

    @classmethod
    def get_queue_size(cls) -> "int":
        return cls.queue_backend.queue_size(cls.celery_task_queue)

    @property
    def queue_position(self) -> int:
        """Return the position of the current task in the queue.

        Returns:
            int task position in queue

        """
        if self.is_terminated():
            return 0
        tasks = self.get_queue_entries()
        for i, task in enumerate(reversed(tasks), 1):
            j = json.loads(task)
            if j["headers"]["id"] == self.curr_async_result_id:
                return i
        return 0

    @classmethod
    def celery_queue_entries(cls) -> "Generator":
        yield from cls.get_queue_entries()

    @classmethod
    def celery_queue_info(cls) -> "dict[str, int]":
        """Return information about the queue.

        Returns:
            Dictionary with size,pending, canceled, revoked tasks

        """
        backend = cls.queue_backend
        size = backend.queue_size(cls.celery_task_queue)
        return {
            "size": size,
            "pending": size,
            "canceled": 0,
            "revoked": backend.revoked_count(cls.celery_task_revoked_queue),
        }

    @property
    def async_result(self) -> "AsyncResult|None":
        """Return the AsyncResult object of the current instance."""
        if self.curr_async_result_id:
            return self.celery_app.AsyncResult(self.curr_async_result_id)
        return None

    @property
    def queue_entry(self) -> "dict[str, Any]":
        """Return the queue entry of the current instance."""
        if self.async_result:
            for task in self.celery_queue_entries():
                j = json.loads(task)
                if j["headers"]["id"] == self.async_result.id:
                    j["body"] = json.loads(base64.b64decode(j["body"]))
                    return j
        return {"id": "NotFound"}

    @property
    def task_info(self) -> "dict[str, Any]":
        """Return the task meta information of the current instance.

        Returns:
            Dictionary with task information

        """
        ret = {"status": self.task_status, "completed_at": ""}
        if self.async_result:
            info = self.async_result._get_task_meta()
            result, task_status = info["result"], info["status"]
            if task_status == self.SUCCESS:
                started_at = info.get("start_time", 0)
            else:
                started_at = "-"
            date_done = info.get("date_done", None)
            if isinstance(result, Exception):
                error = str(result)
            elif task_status == self.REVOKED:
                error = _("Query execution cancelled.")
            else:
                error = ""

            if task_status == self.SUCCESS and not error:
                query_result_id = result
            else:
                query_result_id = None
            return {
                **info,
                "started_at": started_at,
                "completed_at": date_done,
                "last_update": date_done,
                "status": task_status,
                "error": error,
                "query_result_id": query_result_id,
            }
        return ret

    @property
    def started(self) -> str:
        try:
            return self.task_info["started_at"]
        except KeyError:
            return "="

    @classproperty
    def task_handler(cls: "type[CeleryTaskModel]") -> "Callable[[Any], Any]":  # noqa
        """Return the task assigned to this model."""
        return import_string(cls.celery_task_name)

    def _queued_state(self, state: str | None = None) -> bool | None:
        """Tell whether the task is waiting in the queue.

        Returns:
            True: it is. False: it is not. None: it cannot be told, because the broker cannot
            list its messages (RabbitMQ), or the broker/revocation store failed. The caller must not
            conclude the task is gone: it may still be queued or running.

        Args:
            state: the Celery state when the caller has it already.

        """
        if not self.curr_async_result_id:
            return False
        try:
            backend = self.queue_backend
            if backend.supports_queue_listing:
                for task in backend.queue_entries(self.celery_task_queue):
                    j = json.loads(task)
                    if j["headers"]["id"] == self.curr_async_result_id:
                        return True
                return False
            if backend.is_revoked(self.curr_async_result_id):
                return False
            state = state or (self.async_result.state if self.async_result else None)
            return None if state == self.PENDING else False
        except Exception as e:
            logger.exception(e)
            return None

    def is_queued(self) -> bool:
        """Check if the job is queued.

        On a broker that cannot list its messages (RabbitMQ) this is also True when the task is
        PENDING and nothing proves it left the queue: it may be queued or running.
        """
        return self._queued_state() is not False

    def is_terminated(self) -> bool:
        """Check if the job is queued."""
        return self.task_status and self.task_status in self.TERMINATED_STATUSES

    def log_task_action(self, action, user):
        self.celery_history[str(timezone.now())] = f"{action} by {user}"
        self.save(update_fields=["celery_history"])

    @property
    def verbose_status(self) -> str:
        status = self.task_status
        if self.local_status:
            return f"{status} ({self.local_status})"
        return status

    @property
    def task_status(self) -> str:
        """Return the task status querying Celery API."""
        try:
            if self.curr_async_result_id:
                result = self.async_result.state
                if result == self.PENDING:
                    # None: cannot be told. Stay PENDING rather than claim the task is gone
                    # (duplicate submission) or still queued.
                    queued = self._queued_state(result)
                    if queued is True:
                        result = self.QUEUED
                    elif queued is False:
                        result = self.MISSING
            else:
                result = self.NOT_SCHEDULED
            return result
        except Exception as e:  # noqa
            return str(e)

    def set_queued(self, result: AsyncResult) -> None:
        with concurrency_disable_increment(self):
            self.curr_async_result_id = result.id
            self.datetime_queued = timezone.now()
            self.save(update_fields=["curr_async_result_id", "datetime_queued"])
            task_queued.send(sender=self.__class__, task=self)

    def queue(self, use_version: bool = True) -> str | None:
        """Queue the record processing.

        use_version: if True the task fails if the record is changed after it has been queued.
        """
        if self.task_status not in self.ACTIVE_STATUSES:
            res = self.task_handler.delay(self.pk, self.version if use_version else None)
            self.set_queued(res)
            return self.curr_async_result_id
        return None

    def revoke(self, wait=False, timeout=None) -> str:
        """Revoke the task and detach its AsyncResult.

        Broadcasts a soft Celery revoke (a live worker discards the task if it
        has not started it) and clears the local AsyncResult, status and tracking
        data. ``task_status`` returns ``NOT_SCHEDULED`` afterwards, so the task
        can be queued again. This is also how a task left ``STARTED`` after a
        worker loss is recovered.

        Unlike :meth:`terminate`, it does not kill a task that is already running
        (no ``terminate=True``).

        Returns:
            The resulting task status (``NOT_SCHEDULED``).
        """
        result = self.async_result
        old_id = result.id if result else self.curr_async_result_id
        if result is not None:
            # a message that comes back (RETRY, requeue) must not run, even with no worker online
            self.queue_backend.mark_revoked(self.celery_task_revoked_queue, str(old_id))
            result.revoke(wait=wait, timeout=timeout)
            try:
                result.forget()
            except Exception as e:  # noqa
                logger.exception(e)
        self.clear_tracking_info()
        self.last_async_result_id = old_id
        self.curr_async_result_id = None
        self.local_status = self.REVOKED
        self.datetime_queued = None
        self.save(
            update_fields=[
                "last_async_result_id",
                "curr_async_result_id",
                "local_status",
                "datetime_queued",
            ]
        )
        task_revoked.send(sender=self.__class__, task=self)
        return self.task_status

    def terminate(self, wait=False, timeout=None) -> str:
        """Revoke the task. Does not need Running workers."""
        if self.task_status in ["QUEUED", "PENDING"]:
            self.queue_backend.discard_queued(
                self.celery_task_queue,
                self.celery_task_revoked_queue,
                str(self.curr_async_result_id),
            )
            self.curr_async_result_id = None
            st = self.CANCELED
        elif self.async_result:
            # A task in RETRY, or STARTED with ``acks_late`` after a worker crash, may be waiting in
            # the queue again: flag it so that it does not run when a worker comes back.
            self.queue_backend.mark_revoked(self.celery_task_revoked_queue, str(self.curr_async_result_id))
            self.async_result.revoke(terminate=True, signal="SIGKILL", wait=wait, timeout=timeout)
            self.curr_async_result_id = None
            st = self.REVOKED
        else:
            self.curr_async_result_id = None
            st = self.UNKNOWN

        self.local_status = st
        self.save(update_fields=["local_status", "curr_async_result_id"])
        task_terminated.send(sender=self.__class__, task=self)
        return st

    def _get_tracking_key(self) -> str:
        """Return the key for tracking data."""
        return f"{CELERY_BOOST_TRACKING_KEY_PREFIX}:{self.curr_async_result_id}"

    def set_tracking_info(self, field: str, value: str) -> None:
        """Set a field in the tracking hash.

        Args:
            field: The field name to set
            value: The value to store
        """
        if not self.curr_async_result_id:
            return

        self.queue_backend.store.hash_set(self._get_tracking_key(), field, value, CELERY_BOOST_TRACKING_TTL)

    def set_total(self, value: str | int) -> None:
        """Set the total count for progress tracking."""
        self.set_tracking_info("total", str(value))

    def set_progress(self, value: str | int) -> None:
        """Set the current progress count for progress tracking."""
        self.set_tracking_info("progress", str(value))

    def get_tracking_info(self, *fields: str) -> dict | None:
        """Read tracking data.

        Args:
            *fields: Optional field names to retrieve. If none provided, returns all fields.

        Returns:
            Dictionary with tracking data or None if not found.
        """
        if not self.curr_async_result_id:
            return None

        return self.queue_backend.store.hash_get(self._get_tracking_key(), fields)

    @property
    def tracking_info(self) -> dict | None:
        """Get tracking dict."""
        return self.get_tracking_info()

    @property
    def progress(self) -> str:
        """Get progress as 'current/total' string for display."""
        data = self.get_tracking_info("total", "progress")
        if data:
            progress = data.get("progress", "Unknown")
            total = data.get("total", "Unknown")
            return f"{progress}/{total}"
        return "Unknown"

    def clear_tracking_info(self) -> None:
        """Remove tracking data."""
        if not self.curr_async_result_id:
            return

        self.queue_backend.store.delete(self._get_tracking_key())

    def request_cancellation(self) -> bool:
        """Request cooperative cancellation of a running task.

        Sets a flag in the tracking store that the task can check via `is_termination_requested`.
        The task must cooperatively check this flag and stop execution.

        Returns:
            True if the flag was set, False if no task is running.
        """
        if not self.curr_async_result_id:
            return False

        self.set_tracking_info("terminate_requested", "1")
        return True

    @property
    def is_termination_requested(self) -> bool:
        """Check if cancellation was requested via `request_cancellation()`.

        Returns:
            True if cancellation was requested, False otherwise.
        """
        data = self.get_tracking_info("terminate_requested")
        if data:
            return data.get("terminate_requested") == "1"
        return False

    def signature(self) -> Signature:
        if not isinstance(self.task_handler, TaskRunFromSignature):
            raise InvalidTaskBase(self.celery_task_name)

        return self.task_handler.signature(
            (self.pk, self.version),
            {
                APP_LABEL: self._meta.app_label,
                MODEL_NAME: self._meta.model_name,
            },
        )

    def s(self) -> Signature:
        return self.signature()

    @classmethod
    def discard_all(cls: "type[CeleryTaskModel]") -> None:
        cls.celery_app.control.discard_all()
        cls.objects.update(curr_async_result_id=None)
        cls.purge()

    @classmethod
    def purge(cls: "type[CeleryTaskModel]") -> None:
        cls.celery_app.control.purge()
        backend = cls.queue_backend
        backend.purge(cls.celery_task_queue)
        backend.revoked_clear(cls.celery_task_revoked_queue)

    @classmethod
    def get_current(cls) -> "CeleryTaskModel | None":
        """Get the currently executing job by querying with Celery's task_id."""
        from celery import current_task

        if not current_task or not current_task.request.id:
            return None

        return cls.objects.filter(curr_async_result_id=current_task.request.id).first()

    def cancel(self) -> None:
        """Mark the task as cancelled and clean up tracking data.

        Call this from within the task when stopping due to cancellation request.
        Only works when task status is STARTED. Sends `task_canceled` signal.
        """
        if self.task_status == self.STARTED:
            self.local_status = self.CANCELED
            self.save(update_fields=["local_status"])
            self.clear_tracking_info()
            task_canceled.send(sender=self.__class__, task=self)


class AsyncJobModel(CeleryTaskModel):
    class JobType(models.TextChoices):
        STANDARD_TASK = "STANDARD_TASK", "Standard Task"
        JOB_TASK = "JOB_TASK", "Job Task"

    type = models.CharField(max_length=50, choices=JobType.choices)
    config = models.JSONField(default=dict, blank=True)
    action = models.CharField(max_length=500, blank=True, null=True)
    sentry_id = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        abstract = True
        permissions = (("debug_job", "Can debug background jobs"),)

    def execute(self):
        sid = None
        try:
            func = import_string(self.action)
            if self.type == AsyncJobModel.JobType.STANDARD_TASK:
                return func(**self.config)
            if self.type == AsyncJobModel.JobType.JOB_TASK:
                return func(self)
        except Exception as e:
            sid = sentry_sdk.capture_exception(e)
            raise e
        finally:
            if sid:
                self.sentry_id = sid
                self.save(update_fields=["sentry_id"])
