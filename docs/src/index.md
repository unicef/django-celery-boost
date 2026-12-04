---
title: Documentation
---

django-celery-boost is a small Django Abstract Model that provides some useful methods to manage
Models that represents the "context" of a Celery task.


!!! note "Broker support"

    - **Redis** broker: full support (queue inspection/position, queued-task removal, tracking/cancel).
    - **RabbitMQ (AMQP)** broker: supported for task dispatch, revoke/terminate, and result inspection. Queue-position/entry inspection is unavailable (AMQP does not expose Redis-style list scanning), queued `terminate()` revokes the task so the worker discards it on delivery (it is not physically removed from the broker queue), and tracking/cancel requires a Redis store (`CELERY_BOOST_REDIS_URL`) when the broker itself is not Redis.


## Features

- Easy control Django Model records to celery task
- Business View of Celery Task
- Revoke or terminate tasks (soft and hard cancellation)
- Recover tasks stuck in an active state after worker loss
- Optimistic concurrency control between the record and the task
- Retrieve task position in the queue
- Admin integration to inspect task status (running/result/error)


!!! note

    django-celery-boost is part of the UNICEF HOPE project, read more [here](https://unicef.github.io/hope-documentation/).
