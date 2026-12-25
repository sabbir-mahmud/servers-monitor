from django.views.generic import ListView

from apps.core.mixins import StaffViewMixin
from apps.tenants.roles import Kind
from apps.tenants.scoping import scoped

from . import labels
from .models import AuditLog


class AuditLogListView(StaffViewMixin, ListView):
    permission_required = "audit.view_auditlog"
    template_name = "audit/list.html"
    paginate_by = 50

    def get_queryset(self):
        qs = scoped(self.request, AuditLog).select_related("server")
        if action := self.request.GET.get("action"):
            qs = qs.filter(action=action)
        return qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            family=self.request.account is not None and self.request.account.kind == Kind.FAMILY,
            action_label=labels.label(self.request.GET.get("action", "")),
            **kwargs,
        )
