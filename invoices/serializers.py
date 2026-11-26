from rest_framework import serializers

from .models import DecisionEvent, Escalation, InboundEmail, Invoice


class InboundEmailCreateSerializer(serializers.Serializer):
    message_id = serializers.CharField(max_length=255)
    from_address = serializers.EmailField()
    subject = serializers.CharField(max_length=500, allow_blank=True, required=False, default="")
    body = serializers.CharField()


class DecisionEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = DecisionEvent
        fields = ["step", "outcome", "detail", "created_at"]


class InvoiceSerializer(serializers.ModelSerializer):
    supplier = serializers.CharField(source="supplier.name", default=None)
    job = serializers.CharField(source="job.reference", default=None)

    class Meta:
        model = Invoice
        fields = [
            "invoice_number",
            "invoice_date",
            "supplier",
            "job",
            "currency",
            "net_total",
            "vat_total",
            "gross_total",
            "match_strategy",
            "status",
        ]


class InboundEmailSerializer(serializers.ModelSerializer):
    invoice = InvoiceSerializer(read_only=True, default=None)
    events = DecisionEventSerializer(many=True, read_only=True)

    class Meta:
        model = InboundEmail
        fields = [
            "id",
            "message_id",
            "from_address",
            "subject",
            "status",
            "received_at",
            "invoice",
            "events",
        ]


class EscalationSerializer(serializers.ModelSerializer):
    reason_label = serializers.CharField(source="get_reason_display", read_only=True)
    message_id = serializers.CharField(source="invoice.email.message_id", read_only=True)
    invoice = InvoiceSerializer(read_only=True)

    class Meta:
        model = Escalation
        fields = [
            "id",
            "reason",
            "reason_label",
            "detail",
            "candidate_jobs",
            "status",
            "message_id",
            "invoice",
            "resolved_by",
            "resolution_note",
            "created_at",
            "resolved_at",
        ]


class ResolveSerializer(serializers.Serializer):
    job_reference = serializers.CharField(max_length=20)
    reviewer = serializers.CharField(max_length=100)
    note = serializers.CharField(allow_blank=True, required=False, default="")


class DismissSerializer(serializers.Serializer):
    reviewer = serializers.CharField(max_length=100)
    note = serializers.CharField()
