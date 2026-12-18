import time

from celery import shared_task
from concurrency.exceptions import RecordModifiedError
from django.core.cache import cache

from django_celery_boost.task import TaskRunFromSignature


@shared_task(bind=True)
def process_job(self, pk, version=None):
    from .models import Job

    job = Job.objects.get(pk=pk)

    if version and job.version != version:
        raise RecordModifiedError(f"Unexpected version {version}. It should be {job.version}", target=job)

    if job.op == "upper":
        job.name = job.name.upper()
    elif job.op == "progress":
        for i in range(1, job.value):
            self.update_state(state="PROGRESS", meta={"current": i})
            time.sleep(0.5)
    elif job.op == "loop":
        start = time.time()
        for _ in range(job.value):
            time.sleep(1)
        elapsed = time.time() - start
        return {"loops": job.value, "elapsed": elapsed}

    elif job.op == "track":
        # progress tracking + cooperative cancellation. The record learns its task id
        # only after queue() published the message: wait for it.
        for _ in range(40):
            current = Job.get_current()
            if current:
                job = current
                break
            time.sleep(0.25)
        job.set_total(job.value)
        for i in range(1, job.value + 1):
            if job.is_termination_requested:
                job.cancel()
                return "canceled"
            job.set_progress(i)
            time.sleep(0.5)
        return "done"

    elif job.op == "sleep":
        time.sleep(job.value)

    elif job.op == "raise":
        raise Exception(job.name)
    else:
        raise Exception("Unknown {op}")
    job.save()
    return job.name


@shared_task()
def echo(value="echo"):
    return value


@shared_task()
def cache_store(key, value):
    cache.set(key, value)
    return value


@shared_task()
def raise_task(param):
    raise Exception("Boom!")


@shared_task(base=TaskRunFromSignature)
def value(pk: int, version: int) -> int:
    from .models import ValueJob

    job = ValueJob.objects.get(pk=pk, version=version)
    return job.value


@shared_task(base=TaskRunFromSignature)
def add_to(pk: int, version: int, value: int) -> int:
    from .models import AddToJob

    job = AddToJob.objects.get(pk=pk, version=version)
    return job.value + value


@shared_task(base=TaskRunFromSignature)
def sum_(_: int, __: int, values: list[int]) -> int:
    return sum(values)
