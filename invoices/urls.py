from rest_framework.routers import DefaultRouter

from .views import EscalationViewSet, InboundEmailViewSet

router = DefaultRouter()
router.register("inbound-emails", InboundEmailViewSet, basename="inbound-email")
router.register("escalations", EscalationViewSet, basename="escalation")

urlpatterns = router.urls
