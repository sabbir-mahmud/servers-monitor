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
        account = self.request.account
        family = account is not None and account.kind == Kind.FAMILY
        # What can be picked: only actions that happened here.
        used = scoped(self.request, AuditLog).order_by().values_list("action", flat=True).distinct()
        actions = [(a, labels.label(a) if family else a) for a in used]
        return super().get_context_data(
            family=family,
            action=self.request.GET.get("action", ""),
            actions=sorted(actions, key=lambda item: item[1]),
            **kwargs,
        )
