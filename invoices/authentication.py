"""Per-tenant API keys. Every queryset in the API is filtered by ``request.auth`` (the tenant)."""

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework import authentication, exceptions, permissions

from .models import Tenant


class TenantPrincipal:
    """Stands in for ``request.user``: the caller is a tenant integration, not a person."""

    is_authenticated = True
    is_anonymous = False

    def __init__(self, tenant: Tenant):
        self.tenant = tenant

    def __str__(self) -> str:
        return f"tenant:{self.tenant.slug}"


class TenantApiKeyAuthentication(authentication.BaseAuthentication):
    keyword = "Api-Key"

    def authenticate(self, request):
        header = authentication.get_authorization_header(request).decode()
        if not header.startswith(f"{self.keyword} "):
            return None
        raw_key = header[len(self.keyword) + 1 :].strip()
        tenant = Tenant.objects.filter(api_key_hash=Tenant.hash_key(raw_key)).first()
        if tenant is None:
            raise exceptions.AuthenticationFailed("invalid API key")
        return TenantPrincipal(tenant), tenant

    def authenticate_header(self, request) -> str:
        return self.keyword


class IsTenant(permissions.BasePermission):
    def has_permission(self, request, view) -> bool:
        return isinstance(request.auth, Tenant)


class TenantApiKeyScheme(OpenApiAuthenticationExtension):
    """Documents the scheme in the OpenAPI schema, so Swagger UI offers an Authorize button."""

    target_class = "invoices.authentication.TenantApiKeyAuthentication"
    name = "TenantApiKey"

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "Authorization",
            "description": "Send `Api-Key <your key>`. `manage.py seed_demo` prints a demo key.",
        }
