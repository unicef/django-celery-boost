"""Broker abstraction used by :mod:`django_celery_boost.models`.

Two concerns are kept apart:

* :class:`QueueBackend` talks to the broker: queue size, queue content,
  purging and discarding queued tasks.
* :class:`KeyValueStore` holds the small amount of state boost needs
  (progress tracking, cooperative-cancellation flag, revoked task markers).

Redis brokers keep using the broker itself for both. Every other transport
(RabbitMQ/AMQP, SQS, ...) cannot list queued messages or remove a single
one, and has no key/value storage, so the generic backend uses the queue
declaration for size/purge and a Django cache for the key/value state.

Settings:

``CELERY_BOOST_BACKEND``
    Dotted path of a :class:`QueueBackend` subclass. Overrides auto detection.
``CELERY_BOOST_TRACKING_CACHE``
    Django cache alias used for the key/value state. Defaults to the broker
    for Redis and to ``"default"`` for any other transport.
``CELERY_BOOST_REVOKED_TTL``
    Seconds a revoked-task marker is kept in the cache store (default: 7 days).
"""

import json
import logging
from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import Any, Generator, Iterable

from django.conf import settings
from django.core.cache import caches
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

DEFAULT_REVOKED_TTL = 86400 * 7
REDIS_DRIVER_TYPES = frozenset({"redis", "sentinel"})
#: transports that are tested. Others use the generic backend on a best effort basis.
SUPPORTED_DRIVER_TYPES = REDIS_DRIVER_TYPES | {"amqp"}
UNVERIFIED_OK_DRIVER_TYPES = frozenset({"memory"})  # in-process transport used by the test suite


class KeyValueStore(ABC):
    """Minimal hash/set storage required by boost."""

    @abstractmethod
    def hash_set(self, key: str, field: str, value: str, ttl: int) -> None: ...

    @abstractmethod
    def hash_get(self, key: str, fields: Iterable[str] = ()) -> dict[str, str] | None:
        """Return the requested fields (all when empty), or None if nothing is stored."""

    @abstractmethod
    def delete(self, key: str) -> None: ...

    @abstractmethod
    def set_add(self, key: str, member: str, ttl: int | None = None) -> None: ...

    @abstractmethod
    def set_count(self, key: str) -> int: ...

    @abstractmethod
    def set_clear(self, key: str) -> None: ...


def _decode(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else value


class RedisStore(KeyValueStore):
    """Stores the state in the Redis instance used as Celery broker."""

    def __init__(self, app: Any):
        self.app = app

    @contextmanager
    def _client(self) -> Generator[Any, None, None]:
        with self.app.pool.acquire(block=True) as conn:
            yield conn.default_channel.client

    def hash_set(self, key: str, field: str, value: str, ttl: int) -> None:
        with self._client() as client:
            client.hset(key, field, value)
            client.expire(key, ttl)

    def hash_get(self, key: str, fields: Iterable[str] = ()) -> dict[str, str] | None:
        fields = tuple(fields)
        with self._client() as client:
            if fields:
                values = client.hmget(key, *fields)
                if not any(values):
                    return None
                data = dict(zip(fields, values))
            else:
                data = client.hgetall(key)
                if not data:
                    return None
        return {_decode(k): _decode(v) for k, v in data.items() if v is not None}

    def delete(self, key: str) -> None:
        with self._client() as client:
            client.delete(key)

    def set_add(self, key: str, member: str, ttl: int | None = None) -> None:
        with self._client() as client:
            client.sadd(key, member)

    def set_count(self, key: str) -> int:
        with self._client() as client:
            return len(client.smembers(key))

    def set_clear(self, key: str) -> None:
        self.delete(key)


class CacheStore(KeyValueStore):
    """Stores the state in a Django cache (must be shared between processes).

    The cache has no hash or set type, so every hash field and set member is
    stored under its own key (concurrent writers never overwrite each other).
    A small index key remembers the names, which is only needed to read back
    "all fields" or to count/clear set members.
    """

    #: hash fields always returned by ``hash_get`` without fields, even if the
    #: (best effort) index lost an update
    KNOWN_FIELDS = ("total", "progress", "terminate_requested")

    def __init__(self, alias: str = "default"):
        self.alias = alias

    @property
    def cache(self):
        return caches[self.alias]

    def _index_add(self, index_key: str, name: str, ttl: int | None) -> None:
        names = self.cache.get(index_key) or []
        if name not in names:
            self.cache.set(index_key, [*names, name], ttl)
            return
        # keep the index alive as long as its members: it must not expire first
        try:
            touched = self.cache.touch(index_key, ttl)
        except NotImplementedError:  # pragma: no cover
            touched = False
        if not touched:
            self.cache.set(index_key, names, ttl)

    def hash_set(self, key: str, field: str, value: str, ttl: int) -> None:
        self.cache.set(f"{key}:f:{field}", value, ttl)
        self._index_add(f"{key}:fields", field, ttl)

    def hash_get(self, key: str, fields: Iterable[str] = ()) -> dict[str, str] | None:
        fields = tuple(fields)
        if not fields:
            indexed = self.cache.get(f"{key}:fields") or []
            fields = tuple(dict.fromkeys([*self.KNOWN_FIELDS, *indexed]))
        found = self.cache.get_many([f"{key}:f:{f}" for f in fields])
        data = {f: found[f"{key}:f:{f}"] for f in fields if f"{key}:f:{f}" in found}
        return {k: _decode(v) for k, v in data.items() if v is not None} or None

    def delete(self, key: str) -> None:
        indexed = self.cache.get(f"{key}:fields") or []
        fields = dict.fromkeys([*self.KNOWN_FIELDS, *indexed])
        self.cache.delete_many([f"{key}:f:{f}" for f in fields] + [f"{key}:fields"])

    def set_add(self, key: str, member: str, ttl: int | None = None) -> None:
        ttl = ttl or DEFAULT_REVOKED_TTL
        self.cache.set(f"{key}:m:{member}", "1", ttl)
        self._index_add(f"{key}:members", member, ttl)

    def _live_members(self, key: str) -> list[str]:
        members = self.cache.get(f"{key}:members") or []
        found = self.cache.get_many([f"{key}:m:{m}" for m in members])
        return [m for m in members if f"{key}:m:{m}" in found]

    def set_count(self, key: str) -> int:
        return len(self._live_members(key))

    def set_clear(self, key: str) -> None:
        members = self.cache.get(f"{key}:members") or []
        self.cache.delete_many([f"{key}:m:{m}" for m in members] + [f"{key}:members"])


class QueueBackend(ABC):
    """Broker specific operations."""

    #: queued messages can be read without consuming them
    supports_queue_listing: bool = False
    #: a single queued message can be removed from the queue
    supports_queue_removal: bool = False

    def __init__(self, app: Any, store: KeyValueStore | None = None):
        self.app = app
        self.store = store or build_store(app, self)

    # -- queue --------------------------------------------------------
    @abstractmethod
    def queue_size(self, queue: str) -> int: ...

    def queue_entries(self, queue: str) -> list[Any]:
        """Raw queued messages (oldest last). Empty if listing is not supported."""
        return []

    @abstractmethod
    def purge(self, queue: str) -> None: ...

    def mark_revoked(self, revoked_key: str, task_id: str) -> None:  # noqa: B027
        """Flag a task so that a worker never runs it, wherever its message is.

        Needed when the message cannot be removed from the broker and may come back
        (RETRY, requeue after a worker crash with ``acks_late``). No-op when the
        broker can remove messages.
        """

    @abstractmethod
    def discard_queued(self, queue: str, revoked_key: str, task_id: str) -> None:
        """Make sure a task that is still waiting in ``queue`` will never run."""

    # -- revoked tasks ------------------------------------------------
    def revoked_count(self, revoked_key: str) -> int:
        return self.store.set_count(revoked_key)

    def revoked_clear(self, revoked_key: str) -> None:
        self.store.set_clear(revoked_key)

    def is_revoked(self, task_id: str) -> bool:
        """Whether ``discard_queued`` flagged this task (used by workers at start)."""
        return False


class RedisBackend(QueueBackend):
    """Redis broker: queues are lists, so they can be listed and edited."""

    supports_queue_listing = True
    supports_queue_removal = True

    @contextmanager
    def _client(self) -> Generator[Any, None, None]:
        with self.app.pool.acquire(block=True) as conn:
            yield conn.default_channel.client

    def queue_size(self, queue: str) -> int:
        with self._client() as client:
            return int(client.llen(queue))

    def queue_entries(self, queue: str) -> list[Any]:
        with self._client() as client:
            return client.lrange(queue, 0, -1)

    def purge(self, queue: str) -> None:
        with self._client() as client:
            client.delete(queue)

    def discard_queued(self, queue: str, revoked_key: str, task_id: str) -> None:
        with self._client() as client:
            client.sadd(revoked_key, task_id)
            for entry in client.lrange(queue, 0, -1):
                try:
                    if json.loads(entry).get("headers").get("id") == task_id:
                        client.lrem(queue, 1, entry)
                        break
                except AttributeError:  # pragma: no cover
                    pass
            client.delete(f"celery-task-meta-{task_id}")

    def revoked_count(self, revoked_key: str) -> int:
        with self._client() as client:
            return len(client.smembers(revoked_key))

    def revoked_clear(self, revoked_key: str) -> None:
        with self._client() as client:
            client.delete(revoked_key)


class KombuBackend(QueueBackend):
    """Any non-Redis transport (RabbitMQ/AMQP in particular).

    A broker only exposes the queue length. Queued messages cannot be listed
    nor removed one by one, so a discarded task is flagged as revoked and
    skipped by the worker as soon as it picks it up (see
    :class:`django_celery_boost.task.TaskRunFromSignature`).
    """

    @contextmanager
    def _channel(self) -> Generator[tuple[Any, Any], None, None]:
        # a dedicated channel: the broker closes the channel on errors such as
        # a passive declare of a queue that does not exist yet.
        with self.app.pool.acquire(block=True) as conn:
            channel = conn.channel()
            try:
                yield conn, channel
            finally:
                try:
                    channel.close()
                except Exception:  # noqa: BLE001  # pragma: no cover
                    logger.debug("Error closing channel", exc_info=True)

    @staticmethod
    def _is_not_found(exc: Exception) -> bool:
        """404 NOT_FOUND is the only channel error meaning "no such queue"."""
        return str(getattr(exc, "reply_code", "")) == "404"

    def queue_size(self, queue: str) -> int:
        with self._channel() as (conn, channel):
            try:
                return int(channel.queue_declare(queue=queue, passive=True).message_count)
            except conn.channel_errors as exc:
                if not self._is_not_found(exc):
                    raise  # e.g. 403 ACCESS_REFUSED, 405 RESOURCE_LOCKED: not an empty queue
                return 0  # queue not declared yet

    def purge(self, queue: str) -> None:
        with self._channel() as (conn, channel):
            try:
                channel.queue_purge(queue)
            except conn.channel_errors as exc:
                if not self._is_not_found(exc):
                    raise  # the messages are still there

    @staticmethod
    def _revoked_marker(task_id: str) -> str:
        from django_celery_boost.models import CELERY_BOOST_TRACKING_KEY_PREFIX

        return f"{CELERY_BOOST_TRACKING_KEY_PREFIX}:revoked:{task_id}"

    def mark_revoked(self, revoked_key: str, task_id: str) -> None:
        ttl = getattr(settings, "CELERY_BOOST_REVOKED_TTL", DEFAULT_REVOKED_TTL)
        self.store.hash_set(self._revoked_marker(task_id), "revoked", "1", ttl)
        self.store.set_add(revoked_key, task_id, ttl)

    def discard_queued(self, queue: str, revoked_key: str, task_id: str) -> None:
        self.mark_revoked(revoked_key, task_id)
        try:
            # Workers that already hold the message drop it. ``terminate`` also stops a task
            # that already started but is still reported PENDING (``task_track_started`` off).
            self.app.control.revoke(task_id, terminate=True, signal="SIGKILL")
        except Exception:  # noqa: BLE001
            logger.exception("Cannot broadcast revoke for %s", task_id)
        try:
            self.app.backend.forget(task_id)
        except Exception:  # noqa: BLE001
            logger.debug("Cannot forget result of %s", task_id, exc_info=True)

    def is_revoked(self, task_id: str) -> bool:
        return bool(self.store.hash_get(self._revoked_marker(task_id), ("revoked",)))


def _driver_type(app: Any) -> str:
    return getattr(app.connection_for_write().transport, "driver_type", "") or ""


def build_store(app: Any, backend: QueueBackend) -> KeyValueStore:
    alias = getattr(settings, "CELERY_BOOST_TRACKING_CACHE", None)
    if alias:
        return CacheStore(alias)
    if isinstance(backend, RedisBackend):
        return RedisStore(app)
    return CacheStore("default")


def get_backend(app: Any) -> QueueBackend:
    """Return (and memoize on the app) the backend matching the app's broker."""
    backend = getattr(app, "_boost_backend", None)
    if backend is None:
        dotted = getattr(settings, "CELERY_BOOST_BACKEND", None)
        if dotted:
            cls = import_string(dotted)
        elif _driver_type(app) in REDIS_DRIVER_TYPES:
            cls = RedisBackend
        else:
            cls = KombuBackend
            driver = _driver_type(app)
            if driver not in SUPPORTED_DRIVER_TYPES | UNVERIFIED_OK_DRIVER_TYPES:
                logger.warning(
                    "django-celery-boost: the '%s' broker transport is not verified (supported: Redis and "
                    "RabbitMQ). The generic backend is used on a best effort basis.",
                    driver,
                )
        backend = cls(app)
        app._boost_backend = backend
    return backend
