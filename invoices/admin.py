from django.contrib import admin

from .models import (
    CostLine,
    DecisionEvent,
    Escalation,
    InboundEmail,
    Invoice,
    Job,
    Site,
    Supplier,
    Tenant,
)


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "currency", "auto_post_limit"]
    exclude = ["api_key_hash"]


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ["name", "email_domain", "vat_number", "tenant"]
    list_filter = ["tenant"]
    search_fields = ["name", "email_domain", "vat_number"]


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = ["customer_name", "postcode", "tenant"]
    search_fields = ["customer_name", "postcode"]


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = ["reference", "po_number", "site", "supplier", "status", "cost_total"]
    list_filter = ["status", "tenant"]
    search_fields = ["reference", "po_number"]


class DecisionEventInline(admin.TabularInline):
    model = DecisionEvent
    extra = 0
    readonly_fields = ["step", "outcome", "detail", "created_at"]
    can_delete = False


@admin.register(InboundEmail)
class InboundEmailAdmin(admin.ModelAdmin):
    list_display = ["message_id", "from_address", "subject", "status", "received_at"]
    list_filter = ["status", "tenant"]
    search_fields = ["message_id", "from_address", "subject"]
    inlines = [DecisionEventInline]


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ["invoice_number", "supplier", "job", "gross_total", "status", "match_strategy"]
    list_filter = ["status", "tenant"]
    search_fields = ["invoice_number"]


@admin.register(Escalation)
class EscalationAdmin(admin.ModelAdmin):
    list_display = ["invoice", "reason", "status", "created_at", "resolved_by"]
    list_filter = ["status", "reason", "tenant"]


@admin.register(CostLine)
class CostLineAdmin(admin.ModelAdmin):
    list_display = ["job", "invoice", "amount_net", "posted_by", "created_at"]
