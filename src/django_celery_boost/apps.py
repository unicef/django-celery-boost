from django.apps import AppConfig


class CeleryBoostConfig(AppConfig):
    name = "django_celery_boost"
    verbose_name = "Celery Boost"

    def ready(self) -> None:
        from django_celery_boost import worker  # noqa: F401
