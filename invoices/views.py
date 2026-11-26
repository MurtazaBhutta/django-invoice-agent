from django.db import IntegrityError, transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from .models import Escalation, InboundEmail
from .pipeline import ResolutionRejected, dismiss_escalation, resolve_escalation
from .serializers import (
    DismissSerializer,
    EscalationSerializer,
    InboundEmailCreateSerializer,
    InboundEmailSerializer,
    ResolveSerializer,
)
from .tasks import process_inbound_email


class InboundEmailViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """Webhook target for the mail provider, and a read view of each email's decision trail."""

    serializer_class = InboundEmailSerializer

    def get_queryset(self):
        return (
            InboundEmail.objects.filter(tenant=self.request.auth)
            .select_related("invoice__supplier", "invoice__job")
            .prefetch_related("events")
        )

    @extend_schema(request=InboundEmailCreateSerializer, responses={202: InboundEmailSerializer})
    def create(self, request, *args, **kwargs):
        incoming = InboundEmailCreateSerializer(data=request.data)
        incoming.is_valid(raise_exception=True)
        tenant = request.auth

        # Mail providers retry webhooks. The unique constraint turns a repeat into a no-op rather
        # than a second invoice, and the response says which of the two happened.
        try:
            with transaction.atomic():
                email = InboundEmail.objects.create(tenant=tenant, **incoming.validated_data)
            created = True
        except IntegrityError:
            email = InboundEmail.objects.get(
                tenant=tenant, message_id=incoming.validated_data["message_id"]
            )
            created = False

        if created:
            transaction.on_commit(lambda: process_inbound_email.delay(email.pk))
        data = self.get_serializer(self.get_queryset().get(pk=email.pk)).data
        return Response(
            {**data, "created": created},
            status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK,
        )


@extend_schema(
    parameters=[
        OpenApiParameter("status", str, description="open, resolved or dismissed"),
        OpenApiParameter("reason", str, description="an escalation reason code"),
    ]
)
class EscalationViewSet(viewsets.ReadOnlyModelViewSet):
    """The review queue. A reviewer resolves by choosing a job, or dismisses with a note."""

    serializer_class = EscalationSerializer

    def get_queryset(self):
        queryset = Escalation.objects.filter(tenant=self.request.auth).select_related(
            "invoice__email", "invoice__supplier", "invoice__job"
        )
        for field in ("status", "reason"):
            if value := self.request.query_params.get(field):
                queryset = queryset.filter(**{field: value})
        return queryset

    @extend_schema(request=ResolveSerializer, responses={200: EscalationSerializer})
    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        escalation = self.get_object()
        payload = ResolveSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            resolve_escalation(escalation, **payload.validated_data)
        except ResolutionRejected as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(self.get_serializer(self.get_queryset().get(pk=escalation.pk)).data)

    @extend_schema(request=DismissSerializer, responses={200: EscalationSerializer})
    @action(detail=True, methods=["post"])
    def dismiss(self, request, pk=None):
        escalation = self.get_object()
        payload = DismissSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            dismiss_escalation(escalation, **payload.validated_data)
        except ResolutionRejected as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(self.get_serializer(self.get_queryset().get(pk=escalation.pk)).data)
