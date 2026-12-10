from unittest import mock

import pytest
from demo.factories import JobFactory, user_grant_permission
from demo.models import Job
from django.urls import reverse
from django.utils.functional import classproperty

from django_celery_boost.models import TrackingNotConfigured


@pytest.fixture
def amqp_broker(settings):
    from django_celery_boost.models import CeleryTaskModel

    app = Job.celery_app
    original = CeleryTaskModel.__dict__["broker_uses_redis"]
    try:
        CeleryTaskModel.broker_uses_redis = classproperty(lambda cls: False)
        settings.CELERY_BOOST_REDIS_URL = None
        yield app
    finally:
        CeleryTaskModel.broker_uses_redis = original


def test_broker_transport_detection(db):
    from django_celery_boost.models import CeleryTaskModel

    class _Conf:
        broker_url = "amqp://guest:guest@localhost:5672//"

    class _App:
        conf = _Conf()

    old_app = CeleryTaskModel._celery_app
    try:
        CeleryTaskModel._celery_app = _App()
        Job._celery_app = _App()
        _Conf.broker_url = None
        assert Job.broker_uses_redis is False
        _Conf.broker_url = "amqp://guest:guest@localhost:5672//"
        assert Job.broker_uses_redis is False
        _Conf.broker_url = "redis://localhost:6379/0"
        assert Job.broker_uses_redis is True
        _Conf.broker_url = "rediss://localhost:6379/0"
        assert Job.broker_uses_redis is True
        _Conf.broker_url = "sentinel://localhost:26379/0"
        assert Job.broker_uses_redis is True
    finally:
        CeleryTaskModel._celery_app = old_app
        Job._celery_app = old_app


def test_queue_inspection_degrades_on_amqp(db, amqp_broker):
    job = JobFactory(curr_async_result_id="test-id")
    assert job.is_queued() is False
    assert job.queue_position == 0
    assert job.get_queue_entries() == []
    assert list(job.celery_queue_entries()) == []
    assert job.queue_entry == {"id": "NotFound"}


def test_queue_size_amqp_passive_declare(db, amqp_broker):
    queue_decl = mock.Mock()
    queue_decl.message_count = 7
    channel = mock.Mock()
    channel.queue_declare.return_value = queue_decl
    conn = mock.MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.default_channel = channel
    with mock.patch.object(amqp_broker.pool, "acquire", return_value=conn):
        assert Job.get_queue_size() == 7
    channel.queue_declare.assert_called_once_with(queue=Job.celery_task_queue, passive=True)


def test_queue_size_amqp_unavailable(db, amqp_broker):
    with mock.patch.object(amqp_broker.pool, "acquire", side_effect=RuntimeError("no broker")):
        assert Job.get_queue_size() == 0


def test_task_status_pending_stays_pending_on_amqp(db, amqp_broker):
    job = JobFactory(curr_async_result_id="pending-id")
    fake_result = mock.Mock()
    fake_result.state = Job.PENDING
    with mock.patch.object(Job, "async_result", fake_result):
        with mock.patch.object(Job, "is_queued", wraps=job.is_queued) as is_queued:
            assert job.task_status == Job.PENDING
            is_queued.assert_not_called()


def test_terminate_pending_on_amqp_revokes_without_redis_ops(db, amqp_broker):
    job = JobFactory(curr_async_result_id="queued-id")
    fake_result = mock.Mock()
    fake_result.revoke = mock.Mock()
    with mock.patch.object(Job, "task_status", new_callable=mock.PropertyMock, return_value=Job.PENDING):
        with mock.patch.object(Job, "async_result", fake_result):
            with mock.patch.object(Job, "_broker_redis_client") as redis_client:
                result = job.terminate()

    assert result == Job.CANCELED
    redis_client.assert_not_called()
    fake_result.revoke.assert_called_once()
    job.refresh_from_db()
    assert job.curr_async_result_id is None
    assert job.local_status == Job.CANCELED


def test_terminate_pending_on_amqp_uses_control_revoke_when_no_async_result(db, amqp_broker):
    job = JobFactory(curr_async_result_id="missing-result-id")
    with mock.patch.object(Job, "task_status", new_callable=mock.PropertyMock, return_value=Job.PENDING):
        with mock.patch.object(Job, "async_result", None):
            with mock.patch.object(amqp_broker.control, "revoke") as control_revoke:
                result = job.terminate()
    assert result == Job.CANCELED
    control_revoke.assert_called_once_with("missing-result-id")


def test_tracking_requires_redis_url_on_amqp(db, amqp_broker, settings):
    settings.CELERY_BOOST_REDIS_URL = None
    job = JobFactory(curr_async_result_id="track-id")
    with pytest.raises(TrackingNotConfigured, match="CELERY_BOOST_REDIS_URL"):
        job.set_progress(1)


def test_tracking_uses_configured_redis_url_on_amqp(db, amqp_broker, settings):
    settings.CELERY_BOOST_REDIS_URL = "redis://tracking:6379/9"
    job = JobFactory(curr_async_result_id="track-id")

    fake_client = mock.Mock()
    fake_client.hgetall.return_value = {b"progress": b"1", b"total": b"2"}
    fake_channel = mock.Mock()
    fake_channel.client = fake_client
    fake_conn = mock.MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    fake_conn.default_channel = fake_channel

    with mock.patch("kombu.Connection", return_value=fake_conn) as conn_cls:
        job.set_progress(1)
        info = job.get_tracking_info()

    conn_cls.assert_called_with("redis://tracking:6379/9")
    assert fake_client.hset.called
    assert info == {"progress": "1", "total": "2"}


def test_broker_redis_client_requires_client(db):
    conn = mock.MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.default_channel.client = None
    with mock.patch.object(Job.celery_app.pool, "acquire", return_value=conn):
        with pytest.raises(RuntimeError, match="Redis broker client"):
            with Job._broker_redis_client():
                pass


def test_tracking_client_requires_client(db, amqp_broker, settings):
    settings.CELERY_BOOST_REDIS_URL = "redis://tracking:6379/9"
    fake_channel = mock.Mock()
    fake_channel.client = None
    fake_conn = mock.MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    fake_conn.default_channel = fake_channel

    with mock.patch("kombu.Connection", return_value=fake_conn):
        with pytest.raises(TrackingNotConfigured, match="must point to a Redis transport"):
            with Job._tracking_client():
                pass


def test_purge_amqp_uses_queue_purge(db, amqp_broker):
    channel = mock.Mock()
    conn = mock.MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.default_channel = channel
    with mock.patch.object(amqp_broker.control, "purge") as control_purge:
        with mock.patch.object(amqp_broker.pool, "acquire", return_value=conn):
            Job.purge()
    control_purge.assert_called_once()
    channel.queue_purge.assert_called_once_with(Job.celery_task_queue)


def test_purge_amqp_ignores_errors(db, amqp_broker):
    with mock.patch.object(amqp_broker.control, "purge", side_effect=RuntimeError("no control")):
        with mock.patch.object(amqp_broker.pool, "acquire", side_effect=RuntimeError("no broker")):
            Job.purge()


def test_queue_size_amqp_without_message_count(db, amqp_broker):
    queue_decl = mock.Mock()
    queue_decl.message_count = None
    channel = mock.Mock()
    channel.queue_declare.return_value = queue_decl
    conn = mock.MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.default_channel = channel
    with mock.patch.object(amqp_broker.pool, "acquire", return_value=conn):
        assert Job.get_queue_size() == 0


def test_queue_info_amqp(db, amqp_broker):
    with mock.patch.object(Job, "get_queue_size", return_value=4):
        assert Job.celery_queue_info() == {
            "size": 4,
            "pending": 4,
            "canceled": 0,
            "revoked": 0,
        }


def test_queue_position_terminated(db):
    job = JobFactory(curr_async_result_id="terminated-id")
    with mock.patch.object(Job, "task_status", new_callable=mock.PropertyMock, return_value=Job.FAILURE):
        assert job.queue_position == 0


def test_queue_position_without_result_id(db):
    job = JobFactory(curr_async_result_id=None)
    assert job.queue_position == 0


def test_terminate_pending_on_amqp_without_result_or_id(db, amqp_broker):
    job = JobFactory(curr_async_result_id=None)
    with mock.patch.object(Job, "task_status", new_callable=mock.PropertyMock, return_value=Job.PENDING):
        with mock.patch.object(Job, "async_result", None):
            with mock.patch.object(amqp_broker.control, "revoke") as control_revoke:
                assert job.terminate() == Job.CANCELED
    control_revoke.assert_not_called()


def test_revoke_amqp_without_tracking_store(db, amqp_broker, settings):
    settings.CELERY_BOOST_REDIS_URL = None
    job = JobFactory(curr_async_result_id="revoke-id")
    fake_result = mock.Mock()
    fake_result.id = "revoke-id"
    with mock.patch.object(Job, "async_result", fake_result):
        assert job.revoke() == Job.NOT_SCHEDULED

    fake_result.revoke.assert_called_once()
    fake_result.forget.assert_called_once()
    job.refresh_from_db()
    assert job.curr_async_result_id is None
    assert job.local_status == Job.REVOKED


def test_cancel_admin_amqp_without_tracking_store(django_app, std_user, db, amqp_broker):
    job = JobFactory()
    job.queue()
    url = reverse("admin:demo_job_celery_cancel", args=[job.pk])

    with user_grant_permission(std_user, ["demo.terminate_job", "demo.change_job"]):
        with mock.patch.object(Job, "task_status", Job.STARTED):
            res = django_app.get(url, user=std_user)
            res = res.forms[1].submit().follow()

    msgs = res.context["messages"]
    assert [m.message for m in msgs] == ["Graceful cancellation requires CELERY_BOOST_REDIS_URL."]
