import os
import time
from time import sleep
from typing import Callable
from unittest.mock import patch

import pytest
from demo.factories import JobFactory
from demo.models import Job, MultipleJob
from django.core.cache import cache

from django_celery_boost.models import AsyncJobModel
from tests.demoapp.demo.factories import AsyncJobModelFactory

pytest_plugins = ("celery.contrib.pytest",)


def wait_for(predicate: Callable[[], bool], timeout: float = 15.0, interval: float = 0.1) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        sleep(interval)
    pytest.fail("Condition not met within timeout")


def wait_for_status(job: Job, status: str, timeout: float = 15.0, interval: float = 0.1) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if job.task_status == status:
            return
        sleep(interval)
    pytest.fail(f"Task {job.pk} did not reach {status} (last: {job.task_status})")


@pytest.fixture(scope="session")
def celery_config():
    return {
        "broker_url": os.environ["CELERY_BROKER_URL"],
        "result_backend": os.environ.get("CELERY_RESULT_BACKEND", os.environ["CELERY_BROKER_URL"]),
        "task_default_queue": os.environ["CELERY_TASK_DEFAULT_QUEUE"],
        "task_default_queue_type": os.environ.get("CELERY_TASK_DEFAULT_QUEUE_TYPE", "classic"),
        "task_track_started": True,
    }


@pytest.fixture(scope="session")
def celery_worker_parameters():
    return {
        "shutdown_timeout": 60,
    }


@pytest.fixture
def celery_app(celery_app):
    from demo.models import Job

    Job._celery_app = celery_app
    Job.purge()
    return celery_app


def test_tasks_success(transactional_db, celery_app, celery_worker):
    job: Job = JobFactory(name="abc", op="upper")
    job.queue()
    assert job.async_result.get(timeout=10) == "ABC"
    assert job.task_status == Job.SUCCESS
    assert job.task_info["date_done"]


def test_tasks_fail(transactional_db, celery_app, celery_worker):
    job1: Job = JobFactory(name="Error #1", op="raise")
    job1.queue()
    assert isinstance(job1.async_result.get(timeout=10, propagate=False), Exception)
    assert job1.task_status == Job.FAILURE
    assert job1.task_info["traceback"]
    assert job1.task_info["date_done"]
    assert job1.task_info["error"] == job1.name


def test_tasks_progress(transactional_db, celery_app, celery_worker):
    job1: Job = JobFactory(name="Progress", op="progress", value=10)
    job1.queue()
    wait_for_status(job1, Job.PROGRESS, timeout=10)
    assert job1.task_info["result"]["current"] >= 1
    assert job1.async_result.get(timeout=30) is not None
    assert job1.task_status == Job.SUCCESS


def test_tasks_terminate_before_start(transactional_db, celery_app, reset_queue):
    job1: Job = JobFactory(name="Terminate Before", op="loop", value=10)
    job1.queue()
    job1.terminate()
    assert job1.task_status == Job.NOT_SCHEDULED


def test_celery_queue_status_no_app(transactional_db, reset_queue):
    Job.purge()
    assert Job.get_queue_size() == 0
    job1: Job = JobFactory()
    job2: Job = JobFactory()
    job3: Job = JobFactory()
    assert Job.celery_queue_info() == {
        "canceled": 0,
        "pending": 0,
        "revoked": 0,
        "size": 0,
    }

    job1.queue()
    job2.queue()
    job3.queue()
    wait_for(lambda: Job.get_queue_size() == 3)
    assert Job.get_queue_size() == 3
    assert Job.celery_queue_info() == {
        "canceled": 0,
        "pending": 3,
        "revoked": 0,
        "size": 3,
    }


@pytest.mark.redis_only
def test_celery_queue_status_no_workers(transactional_db, celery_app, reset_queue):
    assert Job.get_queue_size() == 0
    job1: Job = JobFactory()
    job2: Job = JobFactory()
    job3: Job = JobFactory()
    assert Job.celery_queue_info() == {
        "canceled": 0,
        "pending": 0,
        "revoked": 0,
        "size": 0,
    }

    job1.queue()
    job2.queue()

    job2.terminate()
    job3.terminate()

    wait_for(lambda: Job.get_queue_size() == 1)
    assert Job.get_queue_size() == 1
    assert Job.celery_queue_info() == {
        "canceled": 0,
        "pending": 1,
        "revoked": 1,
        "size": 1,
    }

    job11 = JobFactory()
    job11.terminate()
    with Job.celery_app.pool.acquire(block=True) as conn:
        conn.default_channel.client.delete(Job.celery_task_queue)
    assert Job.celery_queue_info() == {
        "canceled": 0,
        "pending": 0,
        "revoked": 1,
        "size": 0,
    }


def test_celery_queue_status_workers(transactional_db, celery_app, celery_worker, reset_queue):
    assert Job.get_queue_size() == 0
    job1: Job = JobFactory()
    job2: Job = JobFactory()
    job3: Job = JobFactory()
    assert Job.celery_queue_info() == {
        "canceled": 0,
        "pending": 0,
        "revoked": 0,
        "size": 0,
    }

    job1.queue()
    job2.queue()
    job3.queue()
    wait_for(lambda: Job.get_queue_size() == 0)
    assert Job.get_queue_size() == 0
    assert Job.celery_queue_info() == {
        "canceled": 0,
        "pending": 0,
        "revoked": 0,
        "size": 0,
    }


def test_revoke(transactional_db, celery_app, celery_worker, reset_queue):
    job1: Job = JobFactory(name="Terminate Before", op="loop", value=5)

    job1.queue()
    job1.revoke()
    assert job1.task_status == Job.NOT_SCHEDULED
    assert job1.curr_async_result_id is None


def test_async_job_standard(transactional_db, celery_app, celery_worker, reset_queue):
    async_job: MultipleJob = AsyncJobModelFactory(
        type=AsyncJobModel.JobType.STANDARD_TASK,
        config={"key": "key", "value": "value"},
        action="demo.tasks.cache_store",
    )

    assert cache.get("key") is None
    async_job.execute()
    assert cache.get("key") == "value"


@patch("demo.tasks.echo")
def test_async_job_task(mocked_value, transactional_db, celery_app, celery_worker, reset_queue):
    async_job: MultipleJob = AsyncJobModelFactory(type=AsyncJobModel.JobType.JOB_TASK, action="demo.tasks.echo")

    async_job.execute()
    assert mocked_value.call_count == 1


@patch("django_celery_boost.models.sentry_sdk.capture_exception")
def test_async_raise(mock, transactional_db, celery_app, celery_worker, reset_queue):
    async_job: MultipleJob = AsyncJobModelFactory(type=AsyncJobModel.JobType.JOB_TASK, action="demo.tasks.raise_task")

    mock.return_value = 1
    with pytest.raises(Exception):  # noqa
        async_job.execute()
    assert async_job.sentry_id == 1


@pytest.mark.amqp_only
def test_amqp_queue_without_workers(transactional_db, celery_app, reset_queue):
    from django_celery_boost.backends import KombuBackend

    assert isinstance(Job.queue_backend, KombuBackend)
    job1: Job = JobFactory()
    job2: Job = JobFactory()
    job1.queue()
    job2.queue()

    wait_for(lambda: Job.get_queue_size() == 2)
    # a PENDING task may be queued or already running: RabbitMQ cannot tell, so it is not guessed
    assert job1.task_status == Job.PENDING
    assert job1.is_queued()
    # messages cannot be listed on AMQP
    assert Job.get_queue_entries() == []
    assert job1.queue_position == 0
    assert job1.queue_entry == {"id": "NotFound"}
    assert Job.celery_queue_info() == {"size": 2, "pending": 2, "canceled": 0, "revoked": 0}

    job1.set_total(10)
    job1.set_progress(4)
    assert job1.progress == "4/10"
    assert job1.request_cancellation()
    assert job1.is_termination_requested

    Job.purge()
    assert Job.get_queue_size() == 0


@pytest.mark.amqp_only
def test_amqp_terminate_queued_task_is_skipped_by_worker(transactional_db, celery_app, reset_queue):
    from celery.contrib.testing.worker import start_worker

    terminated: Job = JobFactory(name="terminated", op="upper")
    kept: Job = JobFactory(name="kept", op="upper")
    terminated.queue()
    kept.queue()
    wait_for(lambda: Job.get_queue_size() == 2)

    assert terminated.terminate() == Job.CANCELED
    assert terminated.curr_async_result_id is None
    # the message cannot be removed from the queue: it is flagged instead
    assert Job.get_queue_size() == 2
    assert Job.celery_queue_info()["revoked"] == 1

    with start_worker(
        celery_app,
        pool="solo",
        perform_ping_check=False,
        shutdown_timeout=60,
    ):
        assert kept.async_result.get(timeout=15) == "KEPT"
        wait_for(lambda: Job.get_queue_size() == 0)

    terminated.refresh_from_db()
    assert terminated.name == "terminated"


@pytest.mark.amqp_only
def test_amqp_worker_discards_task_when_revocation_store_is_down(transactional_db, celery_app, reset_queue, settings):
    """A terminated task never runs, even if the worker cannot read the revocation markers."""
    from celery.contrib.testing.worker import start_worker

    from django_celery_boost.backends import KombuBackend

    settings.CELERY_BOOST_REVOKED_CHECK_TIMEOUT = 0.1
    terminated: Job = JobFactory(name="terminated", op="upper")
    kept: Job = JobFactory(name="kept", op="upper")
    terminated.queue()
    wait_for(lambda: Job.get_queue_size() == 1)
    terminated_id = terminated.curr_async_result_id
    terminated.terminate()

    real = KombuBackend.is_revoked

    def flaky(self, task_id):
        if task_id == terminated_id:
            raise OSError("cache down")
        return real(self, task_id)

    with patch.object(KombuBackend, "is_revoked", flaky):
        kept.queue()
        with start_worker(celery_app, pool="solo", perform_ping_check=False, shutdown_timeout=60):
            assert kept.async_result.get(timeout=15) == "KEPT"
            wait_for(lambda: Job.get_queue_size() == 0)
    assert celery_app.AsyncResult(terminated_id).state != "SUCCESS"


def test_progress_and_cooperative_cancellation(transactional_db, celery_app, celery_worker, reset_queue):
    """Progress is tracked by the running task and a cancellation request stops it (any broker)."""
    job: Job = JobFactory(name="track", op="track", value=60)
    job.queue()

    wait_for(lambda: (job.get_tracking_info("progress") or {}).get("progress", "0") not in ("0", ""), timeout=30)
    assert job.get_tracking_info("total") == {"total": "60"}
    assert job.progress.endswith("/60")

    assert job.request_cancellation()
    wait_for(lambda: Job.objects.get(pk=job.pk).local_status == Job.CANCELED, timeout=30)
    assert job.async_result.get(timeout=15) == "canceled"
    # cancel() cleans the tracking data
    wait_for(lambda: job.get_tracking_info() is None)
