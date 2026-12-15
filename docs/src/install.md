---
title: Install
---

django-celery-boost is a small Django Abstract Model that provides some useful methods to manage
Models that represents the "context" of a Celery task.


!!! note

    Redis and RabbitMQ brokers are supported. See [Brokers](#brokers).


## Install

    pip install django-celery-boost

## Setup

In your `settings.py`:

    from <app>.config import env

    INSTALLED_APPS = [
        ...
        "admin_extra_buttons",
        "django_celery_boost",
    ]

    CELERY_BROKER_URL=redis://
    CELERY_RESULT_BACKEND = CELERY_BROKER_URL
    CELERY_TASK_IGNORE_RESULT = False
    CELERY_TASK_DEFAULT_QUEUE = "my_tasks_queue"
    CELERY_TASK_REVOKED_QUEUE = "my_revoked_queue"

    CELERY_BOOST_FLOWER = "/flower"  # optional, this is the default

## Brokers

The broker is detected from `CELERY_BROKER_URL`. A Redis broker is used as-is.
Any other transport (RabbitMQ `amqp://...`, including quorum queues) is handled
by a generic backend:

    CELERY_BROKER_URL = "amqp://user:password@rabbitmq:5672//"
    CELERY_RESULT_BACKEND = "redis://redis:6379/0"   # or any other result backend
    CELERY_TASK_IGNORE_RESULT = False

    # Shared cache (Redis, Memcached, database...) used for progress tracking and
    # task revocation. Defaults to the "default" cache.
    CELERY_BOOST_TRACKING_CACHE = "default"

A result backend is still required to read task status.

| Feature | Redis | RabbitMQ / other |
| --- | --- | --- |
| `queue()`, `revoke()`, running-task `terminate()`, status | Yes | Yes |
| `get_queue_size()`, `celery_queue_info()`, `purge()` | Yes | Yes |
| Progress tracking (`set_progress`, `progress`) | Yes (broker) | Yes (cache) |
| Cooperative cancellation (`request_cancellation`) | Yes (broker) | Yes (cache) |
| `terminate()` of a task still waiting in the queue | Message removed from the queue | Task flagged, discarded by the worker when it picks it up |
| Queue position, queue entries, admin "Inspect" queue details | Yes | No (position is always `0`, entries are empty) |
| `QUEUED` vs `MISSING` status | Exact | Approximate: a pending task is `QUEUED` while the queue is not empty |

!!! warning

    On RabbitMQ the tracking data and the revoked-task markers live in a Django
    cache, so it **must be shared** between web and worker processes (not
    `LocMemCache` or `DummyCache`). A system check (`django_celery_boost.W001`)
    warns when it is not. Revoked markers expire after
    `CELERY_BOOST_REVOKED_TTL` seconds (default 7 days); tracking data expires
    after `CELERY_BOOST_TRACKING_TTL`.

Worker hook: `django_celery_boost` must be in `INSTALLED_APPS` in the worker too
(it is when workers load your Django settings), because it connects the
`task_received` signal that discards terminated tasks.

Settings:

| Setting | Purpose |
| --- | --- |
| `CELERY_BOOST_TRACKING_CACHE` | Cache alias used for tracking data. Defaults to the broker on Redis and to `"default"` otherwise. |
| `CELERY_BOOST_REVOKED_TTL` | Seconds a terminated-task marker is kept (cache store only). |
| `CELERY_BOOST_BACKEND` | Dotted path of a `QueueBackend` subclass, to override detection or support another broker. |

## Flower links

When a task has a result id, `django-celery-boost` renders a **Flower** button
pointing to `<address>/task/<id>`. The address is resolved, in order, from:

1. `CELERY_BOOST_FLOWER` (canonical setting)
2. `CELERY_FLOW_ADDRESS` (deprecated alias, will be removed)
3. `/flower` (default)

A relative value is made absolute against the current request, so the link
automatically follows the host and scheme the admin is served from. Set an
absolute value only when Flower is hosted elsewhere:

    CELERY_BOOST_FLOWER = "https://flower.example.org"

To make the link available on **every** admin template (including the change
form), register the bundled context processor:

    TEMPLATES = [
        {
            ...
            "OPTIONS": {
                "context_processors": [
                    ...
                    "django_celery_boost.context_processors.flower",
                ],
            },
        },
    ]

It exposes `{{ flower_addr }}` to templates. The action pages (inspect, queue,
terminate) provide it out of the box.

## Use in your code

In your `tasks.py`

    from celery import current_app

    @current_app.task(bind=True)
    def process_job(self, pk, version=None):
        job = Job.objects.get(pk=pk)
        ...

In your `models.py`


    class Job(CeleryTaskModel, models.Model):
        ...

        celery_task_name = "demo.tasks.process_job"

        # optional in csse
        celery_task_queue = ...
        celery_task_revoked_queue = ...



!!! warning

    Due to how Meta inheritance works in Django, you must use `class Meta(CeleryTaskModel.Meta)`
    in case tou need to customize your concrete class's Meta. Es:


        class Meta(CeleryTaskModel.Meta):
            verbose_name = "Job"



To "run" your task:

    j = Job.objecs.get(pk=1)
    j.queue()

To cancel a task (soft revoke):

    j.revoke()

To stop a queued or running task (hard):

    j.terminate()

## Recover a task stuck after worker loss

If a worker dies while a task is `STARTED`, the result stays `STARTED` and the
task can no longer be queued. Use `revoke()` to detach the stale result, then
queue it again:

    j.revoke()
    j.queue()

`revoke()` broadcasts a soft Celery revoke, clears `curr_async_result_id` and the
local status (returning the task to `Not scheduled`) and forgets the stored
result. It does **not** kill a task that is still running; use `terminate()` for a
hard stop. In the admin these are the **Revoke** and **Terminate** buttons. See
[Concurrency and locks](concurrency.md) for details.
