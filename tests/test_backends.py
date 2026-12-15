"""Tests for the broker abstraction (Redis / RabbitMQ and other transports)."""

from unittest import mock
from uuid import uuid4

import pytest
from celery import Celery
from celery.worker import state as worker_state
from demo.models import Job
from django.core.cache import caches

from django_celery_boost import backends
from django_celery_boost.backends import CacheStore, KombuBackend, RedisBackend, get_backend
from django_celery_boost.worker import discard_terminated


@pytest.fixture(autouse=True)
def no_broker_env(monkeypatch):
    # CELERY_BROKER_URL in the environment wins over the ``broker`` argument
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)


@pytest.fixture
def memory_app():
    """A Celery app on the in-process ``memory://`` transport (not Redis)."""
    app = Celery("memory", broker="memory://", set_as_current=False)
    app.conf.task_default_queue = "boost_memory"
    return app


@pytest.fixture
def kombu_backend(memory_app):
    caches["default"].clear()
    backend = KombuBackend(memory_app)
    backend.purge("boost_memory")  # memory transport state is process wide
    return backend


def put_message(app: Celery, queue: str, body: dict | None = None) -> None:
    with app.connection_for_write() as conn:
        queue_ = conn.SimpleQueue(queue)
        queue_.put(body or {"a": 1})
        queue_.close()


# -- backend selection ------------------------------------------------------


def test_get_backend_redis():
    app = Celery("r", broker="redis://localhost:6379/0", set_as_current=False)
    backend = get_backend(app)
    assert isinstance(backend, RedisBackend)
    assert backend.supports_queue_listing
    assert backend.supports_queue_removal
    assert isinstance(backend.store, backends.RedisStore)
    assert get_backend(app) is backend


def test_get_backend_other_transport(memory_app):
    backend = get_backend(memory_app)
    assert isinstance(backend, KombuBackend)
    assert not backend.supports_queue_listing
    assert not backend.supports_queue_removal
    assert isinstance(backend.store, CacheStore)
    assert backend.store.alias == "default"


def test_get_backend_amqp_url():
    app = Celery("a", broker="amqp://guest:guest@localhost:5672//", set_as_current=False)
    assert isinstance(get_backend(app), KombuBackend)


def test_get_backend_setting_override(memory_app, settings):
    settings.CELERY_BOOST_BACKEND = "django_celery_boost.backends.RedisBackend"
    assert isinstance(get_backend(memory_app), RedisBackend)


def test_tracking_cache_setting(memory_app, settings):
    settings.CELERY_BOOST_TRACKING_CACHE = "default"
    app = Celery("r", broker="redis://localhost:6379/0", set_as_current=False)
    backend = get_backend(app)
    assert isinstance(backend, RedisBackend)
    assert isinstance(backend.store, CacheStore)


# -- cache store -------------------------------------------------------------


@pytest.fixture
def store():
    caches["default"].clear()
    return CacheStore("default")


def test_cache_store_hash(store):
    key = f"t:{uuid4()}"
    assert store.hash_get(key) is None
    assert store.hash_get(key, ("progress",)) is None

    store.hash_set(key, "progress", "5", 60)
    store.hash_set(key, "total", "10", 60)
    store.hash_set(key, "custom", "x", 60)

    assert store.hash_get(key) == {"progress": "5", "total": "10", "custom": "x"}
    assert store.hash_get(key, ("progress", "missing")) == {"progress": "5"}

    store.delete(key)
    assert store.hash_get(key) is None


def test_cache_store_set(store):
    key = f"t:{uuid4()}"
    assert store.set_count(key) == 0
    store.set_add(key, "a")
    store.set_add(key, "b")
    store.set_add(key, "a")
    assert store.set_count(key) == 2

    store.set_clear(key)
    assert store.set_count(key) == 0


def test_cache_store_set_ignores_expired_members(store):
    key = f"t:{uuid4()}"
    store.set_add(key, "a")
    store.set_add(key, "b")
    store.cache.delete(f"{key}:m:a")
    assert store.set_count(key) == 1


# -- generic (non Redis) backend ----------------------------------------------


def test_kombu_queue_size_and_purge(kombu_backend, memory_app):
    assert kombu_backend.queue_size("boost_memory") == 0  # not declared yet
    kombu_backend.purge("boost_memory")  # no error either

    put_message(memory_app, "boost_memory")
    put_message(memory_app, "boost_memory")
    assert kombu_backend.queue_size("boost_memory") == 2
    assert kombu_backend.queue_entries("boost_memory") == []

    kombu_backend.purge("boost_memory")
    assert kombu_backend.queue_size("boost_memory") == 0


def test_kombu_discard_queued(kombu_backend):
    task_id = str(uuid4())
    other = str(uuid4())
    assert not kombu_backend.is_revoked(task_id)
    assert kombu_backend.revoked_count("revoked") == 0

    kombu_backend.discard_queued("boost_memory", "revoked", task_id)

    assert kombu_backend.is_revoked(task_id)
    assert not kombu_backend.is_revoked(other)
    assert kombu_backend.revoked_count("revoked") == 1

    kombu_backend.revoked_clear("revoked")
    assert kombu_backend.revoked_count("revoked") == 0


def test_kombu_discard_queued_survives_broker_errors(kombu_backend):
    task_id = str(uuid4())
    with (
        mock.patch.object(kombu_backend.app.control, "revoke", side_effect=OSError("down")),
        mock.patch.object(type(kombu_backend.app), "backend", new_callable=mock.PropertyMock) as backend,
    ):
        backend.return_value.forget.side_effect = NotImplementedError
        kombu_backend.discard_queued("boost_memory", "revoked", task_id)
    assert kombu_backend.is_revoked(task_id)


# -- worker hook ------------------------------------------------------------


def test_worker_discards_terminated_task(kombu_backend):
    task_id = str(uuid4())
    sender = mock.Mock(app=kombu_backend.app)
    request = mock.Mock(id=task_id)

    with mock.patch("django_celery_boost.worker.get_backend", return_value=kombu_backend):
        discard_terminated(sender=sender, request=request)
        assert task_id not in worker_state.revoked

        kombu_backend.discard_queued("boost_memory", "revoked", task_id)
        discard_terminated(sender=sender, request=request)
    assert task_id in worker_state.revoked
    worker_state.revoked.discard(task_id)


def test_worker_ignores_redis_backend():
    backend = mock.Mock(supports_queue_removal=True)
    request = mock.Mock(id=str(uuid4()))
    with mock.patch("django_celery_boost.worker.get_backend", return_value=backend):
        discard_terminated(sender=mock.Mock(), request=request)
    backend.is_revoked.assert_not_called()
    assert request.id not in worker_state.revoked


def test_worker_hook_never_raises():
    with mock.patch("django_celery_boost.worker.get_backend", side_effect=RuntimeError):
        discard_terminated(sender=mock.Mock(), request=mock.Mock(id="1"))


# -- model integration on a non Redis transport ----------------------------------


def test_model_warns_when_tracking_cache_is_local(memory_app, settings):
    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    with mock.patch.object(Job, "_celery_app", memory_app):
        warnings = Job._check_tracking_store()
        assert [w.id for w in warnings] == ["django_celery_boost.W001"]

        settings.CELERY_BOOST_TRACKING_CACHE = "shared"
        settings.CACHES["shared"] = {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "x"}
        memory_app._boost_backend = None
        assert Job._check_tracking_store() == []


def test_model_on_generic_backend(db, memory_app):
    from demo.factories import JobFactory

    caches["default"].clear()
    KombuBackend(memory_app).purge(Job.celery_task_queue)  # memory transport state is process wide
    with mock.patch.object(Job, "_celery_app", memory_app):
        job = JobFactory()
        job.curr_async_result_id = str(uuid4())
        job.save()

        assert not isinstance(Job.queue_backend, RedisBackend)
        assert Job.get_queue_entries() == []
        assert job.queue_position == 0
        assert job.queue_entry == {"id": "NotFound"}

        job.set_total(10)
        job.set_progress(3)
        assert job.progress == "3/10"
        assert job.tracking_info == {"total": "10", "progress": "3"}
        assert job.request_cancellation()
        assert job.is_termination_requested
        job.clear_tracking_info()
        assert job.tracking_info is None

        put_message(memory_app, Job.celery_task_queue)
        assert Job.get_queue_size() == 1
        assert Job.celery_queue_info() == {"size": 1, "pending": 1, "canceled": 0, "revoked": 0}
        Job.purge()
        assert Job.get_queue_size() == 0


# -- Redis only: parts of the Redis backend not exercised through the models --------


@pytest.mark.redis_only
def test_redis_store_set_operations():
    store = backends.RedisStore(Job.celery_app)
    key = f"t:{uuid4()}"
    assert store.set_count(key) == 0
    store.set_add(key, "a")
    store.set_add(key, "b")
    assert store.set_count(key) == 2
    store.set_clear(key)
    assert store.set_count(key) == 0


@pytest.mark.redis_only
def test_redis_backend_discard_queued_unknown_task(db):
    from demo.factories import JobFactory

    job = JobFactory()
    job.queue()
    other = JobFactory()
    other.queue()
    backend = Job.queue_backend
    assert backend.queue_size(Job.celery_task_queue) == 2

    backend.discard_queued(Job.celery_task_queue, Job.celery_task_revoked_queue, str(uuid4()))

    # nothing removed, the id is only recorded as revoked
    assert backend.queue_size(Job.celery_task_queue) == 2
    assert backend.revoked_count(Job.celery_task_revoked_queue) == 1
    assert backend.is_revoked(job.curr_async_result_id) is False


# -- error handling of the generic backend ----------------------------------------------


class ChannelGone(Exception):
    pass


@pytest.fixture
def missing_queue(kombu_backend):
    """Make every broker call fail like a passive declare of an undeclared queue."""
    channel = mock.Mock()
    channel.queue_declare.side_effect = ChannelGone
    channel.queue_purge.side_effect = ChannelGone
    conn = mock.Mock(channel_errors=(ChannelGone,))
    conn.channel.return_value = channel
    pool = mock.MagicMock()
    pool.acquire.return_value.__enter__.return_value = conn
    with mock.patch.object(type(kombu_backend.app), "pool", new_callable=mock.PropertyMock, return_value=pool):
        yield channel


def test_kombu_missing_queue(kombu_backend, missing_queue):
    assert kombu_backend.queue_size("nope") == 0
    kombu_backend.purge("nope")
    assert missing_queue.close.called


def test_kombu_channel_close_error_is_ignored(kombu_backend, missing_queue):
    missing_queue.close.side_effect = OSError
    assert kombu_backend.queue_size("nope") == 0


def test_base_backend_is_revoked_defaults_to_false(memory_app):
    class Minimal(backends.QueueBackend):
        def queue_size(self, queue):
            return 0

        def purge(self, queue):
            pass

        def discard_queued(self, queue, revoked_key, task_id):
            pass

    backend = Minimal(memory_app)
    assert backend.is_revoked("x") is False
    assert backend.queue_entries("q") == []


# -- models on a generic backend --------------------------------------------------------


@pytest.fixture
def generic_job(db, memory_app):
    from demo.factories import JobFactory

    caches["default"].clear()
    KombuBackend(memory_app).purge(Job.celery_task_queue)  # memory transport state is process wide
    with mock.patch.object(Job, "_celery_app", memory_app):
        job = JobFactory()
        job.curr_async_result_id = str(uuid4())
        job.save()
        yield job


@pytest.mark.parametrize(
    ("state", "revoked", "size", "expected"),
    [
        ("PENDING", False, 1, True),
        ("PENDING", False, 0, False),
        ("PENDING", True, 1, False),
        ("STARTED", False, 1, False),
    ],
)
def test_generic_is_queued(generic_job, memory_app, state, revoked, size, expected):
    if revoked:
        Job.queue_backend.discard_queued(
            Job.celery_task_queue, Job.celery_task_revoked_queue, generic_job.curr_async_result_id
        )
    for _ in range(size):
        put_message(memory_app, Job.celery_task_queue)
    with mock.patch("celery.result.AsyncResult.state", new_callable=mock.PropertyMock, return_value=state):
        assert generic_job.is_queued() is expected
        if state == "PENDING" and not revoked:
            assert generic_job.task_status == (Job.QUEUED if size else Job.MISSING)


def test_generic_is_queued_without_task(generic_job):
    generic_job.curr_async_result_id = None
    assert generic_job.is_queued() is False


def test_generic_terminate_queued_task(generic_job, memory_app):
    task_id = generic_job.curr_async_result_id
    put_message(memory_app, Job.celery_task_queue)
    with mock.patch("celery.result.AsyncResult.state", new_callable=mock.PropertyMock, return_value="PENDING"):
        assert generic_job.terminate() == Job.CANCELED

    assert generic_job.curr_async_result_id is None
    assert Job.queue_backend.is_revoked(task_id)
    # the message stays in the queue, a worker discards it
    assert Job.get_queue_size() == 1
    assert Job.celery_queue_info()["revoked"] == 1

    Job.purge()
    assert Job.celery_queue_info() == {"size": 0, "pending": 0, "canceled": 0, "revoked": 0}
