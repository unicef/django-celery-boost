from __future__ import annotations

import logging
from typing import Any, Sequence

from admin_extra_buttons.decorators import button
from admin_extra_buttons.mixins import ExtraButtonsMixin, confirm_action
from django.contrib import admin, messages
from django.db.models import Model
from django.http import HttpRequest, HttpResponse
from django.http.response import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse

from django_celery_boost.models import CeleryTaskModel
from django_celery_boost.utils import get_flower_address

logger = logging.getLogger(__name__)


class CeleryTaskModelAdmin(ExtraButtonsMixin, admin.ModelAdmin):
    change_form_template = "admin/celery_boost/change_form.html"
    terminate_template = None
    inspect_template = None
    queue_template = None

    def get_readonly_fields(self, request: HttpRequest, obj: Model | None = None) -> Sequence[str]:
        ret = list(super().get_readonly_fields(request, obj))
        ret.append("curr_async_result_id")
        return ret

    def check(self, **kwargs):
        return []

    @button()
    def check_status(self, request: HttpRequest) -> "HttpResponse":  # type: ignore
        obj: CeleryTaskModel
        for obj in self.get_queryset(request):
            if obj.async_result is None:
                obj.curr_async_result_id = None
                obj.save()

    def get_common_context(self, request: HttpRequest, pk: str = None, **kwargs: Any) -> dict[str, Any]:
        kwargs["flower_addr"] = get_flower_address(request)
        return super().get_common_context(request, pk, **kwargs)

    @button(permission=lambda r, o, handler: handler.model_admin.has_queue_permission("inspect", r, o))
    def celery_inspect(self, request: HttpRequest, pk: str) -> HttpResponse:
        ctx = self.get_common_context(request, pk, title="Inspect Task")
        return render(
            request,
            self.inspect_template
            or [
                "%s/%s/%s/inspect.html" % (self.admin_site.name, self.opts.app_label, self.opts.model_name),
                "%s/%s/inspect.html" % (self.admin_site.name, self.opts.app_label),
                "%s/celery_boost/inspect.html" % self.admin_site.name,
            ],
            ctx,
        )

    def has_queue_permission(self, perm, request: HttpRequest, o: CeleryTaskModel | None) -> bool:
        perm = "%s.%s_%s" % (
            self.model._meta.app_label,
            perm,
            self.model._meta.model_name,
        )
        return request.user.has_perm(perm)

    @button(
        label="Queue",
        permission=lambda r, o, handler: handler.model_admin.has_queue_permission("queue", r, o),
    )
    def celery_queue(self, request: "HttpRequest", pk: str) -> "HttpResponse":  # type: ignore
        return self._celery_queue(request, pk)

    @button(
        label="Revoke",
        permission=lambda r, o, handler: handler.model_admin.has_queue_permission("revoke", r, o),
    )
    def celery_revoke(self, request: "HttpRequest", pk: str) -> "HttpResponse":  # type: ignore
        return self._celery_revoke(request, pk)

    @button(
        label="Terminate",
        permission=lambda r, o, handler: handler.model_admin.has_queue_permission("terminate", r, o),
    )
    def celery_terminate(self, request: "HttpRequest", pk: str) -> "HttpResponse":  # type: ignore
        return self._celery_terminate(request, pk)

    @button(
        label="Cancel",
        permission=lambda r, o, handler: handler.model_admin.has_queue_permission("terminate", r, o),
    )
    def celery_cancel(self, request: "HttpRequest", pk: str) -> "HttpResponse":  # type: ignore
        return self._celery_cancel(request, pk)

    def _celery_queue(self, request: "HttpRequest", pk: str) -> "HttpResponse":  # type: ignore
        obj: CeleryTaskModel | None
        obj = self.get_object(request, pk)

        ctx = self.get_common_context(request, pk, title=f"Confirm queue action for {obj}")

        def doit(request: "HttpRequest") -> HttpResponseRedirect:
            if obj.queue() is None:
                self.message_user(request, "Task already queued", level=messages.INFO)
            redirect_url = reverse(
                "%s:%s_%s_change" % (self.admin_site.name, obj._meta.app_label, obj._meta.model_name),
                args=(obj.pk,),
                current_app=self.admin_site.name,
            )
            return HttpResponseRedirect(redirect_url)

        if obj.is_queued():
            self.message_user(request, "Task has already been queued.", messages.WARNING)
            return None
        if obj.is_terminated() and not obj.repeatable:
            self.message_user(request, "Task is already terminated.", messages.WARNING)
            return None

        return confirm_action(
            self,
            request,
            doit,
            message="Do you really want to queue this task?",
            success_message="Queued",
            extra_context=ctx,
            description="",
            template=self.queue_template
            or [
                "%s/%s/%s/queue.html" % (self.admin_site.name, self.opts.app_label, self.opts.model_name),
                "%s/%s/queue.html" % (self.admin_site.name, self.opts.app_label),
                "%s/celery_boost/queue.html" % self.admin_site.name,
            ],
        )

    def _celery_revoke(self, request: "HttpRequest", pk: str) -> "HttpResponse":  # type: ignore
        obj: CeleryTaskModel | None
        obj = self.get_object(request, pk)

        if not obj.curr_async_result_id:
            self.message_user(request, "Task is not scheduled.", messages.WARNING)
            return None
        if obj.is_terminated():
            self.message_user(request, "Task is already terminated.", messages.WARNING)
            return None
        ctx = self.get_common_context(request, pk, title=f"Confirm revoking action for {obj}")

        def doit(request: "HttpRequest") -> HttpResponseRedirect:
            obj.revoke()
            redirect_url = reverse(
                "%s:%s_%s_change" % (self.admin_site.name, obj._meta.app_label, obj._meta.model_name),
                args=(obj.pk,),
                current_app=self.admin_site.name,
            )
            return HttpResponseRedirect(redirect_url)

        return confirm_action(
            self,
            request,
            doit,
            message="Do you really want to revoke this task?",
            success_message="Revoked",
            extra_context=ctx,
            description="",
            template=[
                "%s/%s/%s/queue.html" % (self.admin_site.name, self.opts.app_label, self.opts.model_name),
                "%s/%s/queue.html" % (self.admin_site.name, self.opts.app_label),
                "%s/celery_boost/queue.html" % self.admin_site.name,
            ],
        )

    def _celery_terminate(self, request: HttpRequest, pk: str) -> "HttpResponse":  # type: ignore
        obj: CeleryTaskModel = self.get_object(request, pk)
        if not obj.curr_async_result_id:
            self.message_user(request, "Task is not scheduled.", messages.WARNING)
            return None
        if obj.is_terminated():
            self.message_user(request, "Task is already terminated.", messages.WARNING)
            return None
        ctx = self.get_common_context(request, pk, title=f"Confirm termination request for {obj}")

        def doit(request: "HttpRequest") -> HttpResponseRedirect:
            redirect_url = reverse(
                "%s:%s_%s_change" % (self.admin_site.name, obj._meta.app_label, obj._meta.model_name),
                args=(obj.pk,),
                current_app=self.admin_site.name,
            )
            try:
                result = obj.terminate()
            except Exception as e:  # noqa: BLE001
                # nothing was changed (the task id is kept): it can be retried
                logger.exception(e)
                self.message_user(request, f"Cannot terminate the task, try again: {e}", messages.ERROR)
                return HttpResponseRedirect(redirect_url)
            self.message_user(request, str(result), messages.SUCCESS)

            return HttpResponseRedirect(redirect_url)

        return confirm_action(
            self,
            request,
            doit,
            message="Do you really want to terminate this task?",
            success_message=None,
            extra_context=ctx,
            description="",
            template=self.terminate_template
            or [
                "%s/%s/%s/terminate.html" % (self.admin_site.name, self.opts.app_label, self.opts.model_name),
                "%s/%s/terminate.html" % (self.admin_site.name, self.opts.app_label),
                "%s/celery_boost/terminate.html" % self.admin_site.name,
            ],
        )

    def _celery_cancel(self, request: "HttpRequest", pk: str) -> "HttpResponse":  # type: ignore
        obj: CeleryTaskModel = self.get_object(request, pk)

        if obj.task_status != CeleryTaskModel.STARTED:
            self.message_user(request, "Cancel is only available for running (STARTED) tasks.", messages.WARNING)
            return None

        ctx = self.get_common_context(request, pk, title=f"Confirm cancel request for {obj}")

        def doit(request: "HttpRequest") -> HttpResponseRedirect:
            result = obj.request_cancellation()
            redirect_url = reverse(
                "%s:%s_%s_change" % (self.admin_site.name, obj._meta.app_label, obj._meta.model_name),
                args=(obj.pk,),
                current_app=self.admin_site.name,
            )
            if result:
                self.message_user(request, "Graceful termination requested.", messages.SUCCESS)
            else:
                self.message_user(request, "Could not request graceful termination.", messages.ERROR)
            return HttpResponseRedirect(redirect_url)

        return confirm_action(
            self,
            request,
            doit,
            message="Do you really want to request graceful cancellation of this task?",
            success_message=None,
            extra_context=ctx,
            description="The task will be notified to stop at the next checkpoint.",
            template=self.terminate_template
            or [
                "%s/%s/%s/terminate.html" % (self.admin_site.name, self.opts.app_label, self.opts.model_name),
                "%s/%s/terminate.html" % (self.admin_site.name, self.opts.app_label),
                "%s/celery_boost/terminate.html" % self.admin_site.name,
            ],
        )

    def progress_info(self, obj: CeleryTaskModel) -> str:
        """Display progress info for use in list_display.

        Args:
            obj: The CeleryTaskModel instance

        Returns:
            Progress as 'current/total' or 'Unknown' if not available.
        """
        return obj.progress or "-"

    progress_info.short_description = "Progress"
