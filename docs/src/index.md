---
title: Documentation
---

django-celery-boost is a small Django Abstract Model that provides some useful methods to manage
Models that represents the "context" of a Celery task.


!!! note

    Redis and RabbitMQ (any non-Redis kombu transport) brokers are supported.
    See [Brokers](install.md#brokers) for the features available on each.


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
