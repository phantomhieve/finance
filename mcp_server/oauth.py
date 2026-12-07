"""OAuth hardening for the MCP endpoint: only user-bound (login) grants may mint tokens."""
import ipaddress
import json

from django.conf import settings
from django.core.cache import cache
from oauth2_provider.models import get_application_model
from oauth2_provider.oauth2_validators import OAuth2Validator

# Grants that always involve an interactive user login. client_credentials / password /
# device_code would let an anonymously registered client obtain a token with no user.
ALLOWED_GRANT_TYPES = frozenset({'authorization_code', 'refresh_token'})
_DCR_RATE_WINDOW_SECONDS = 3600


class UserBoundGrantValidator(OAuth2Validator):
    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        if grant_type not in ALLOWED_GRANT_TYPES:
            return False
        return super().validate_grant_type(client_id, grant_type, client, request, *args, **kwargs)


_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network('127.0.0.0/8'),
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.168.0.0/16'),
    ipaddress.ip_network('::1/128'),
    ipaddress.ip_network('fc00::/7'),
)


def _is_trusted_proxy_ip(addr: str) -> bool:
    if not addr:
        return False
    try:
        ip = ipaddress.ip_address(addr.strip())
        return any(ip in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def _dcr_client_ip(request) -> str:
    remote_addr = str(request.META.get('REMOTE_ADDR') or '').strip()
    cf_ip = str(request.META.get('HTTP_CF_CONNECTING_IP') or '').strip()
    if cf_ip and (
        getattr(settings, 'TRUST_CF_CONNECTING_IP', False)
        or _is_trusted_proxy_ip(remote_addr)
    ):
        return cf_ip[:64]
    return (remote_addr or 'unknown')[:64]


class AuthorizationCodeOnlyDCRPermission:
    """Open dynamic client registration, limited to authorization_code with abuse caps."""

    def has_permission(self, request) -> bool:
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return True  # let the view return its own invalid_client_metadata error
        grant_types = data.get('grant_types', ['authorization_code']) if isinstance(data, dict) else []
        if not (isinstance(grant_types, list) and set(grant_types) <= ALLOWED_GRANT_TYPES):
            return False

        max_clients = int(getattr(settings, 'MCP_DCR_MAX_CLIENTS', 50))
        if max_clients > 0 and get_application_model().objects.count() >= max_clients:
            return False

        max_per_hour = int(getattr(settings, 'MCP_DCR_MAX_PER_HOUR', 10))
        if max_per_hour > 0:
            rate_key = f"mcp_dcr_rate:{_dcr_client_ip(request)}"
            if cache.add(rate_key, 1, timeout=_DCR_RATE_WINDOW_SECONDS):
                count = 1
            else:
                try:
                    count = cache.incr(rate_key)
                except ValueError:
                    cache.set(rate_key, 1, timeout=_DCR_RATE_WINDOW_SECONDS)
                    count = 1
            if count > max_per_hour:
                return False

        return True
