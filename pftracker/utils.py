"""
Shared utilities used by both tracker and portfolio apps.
"""
from __future__ import annotations

import datetime
import os
import re
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.http import HttpRequest, HttpResponseRedirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

ZERO: Decimal = Decimal('0')
ROUND2: Decimal = Decimal('0.01')
_HOUSEHOLD_CONFIG_CACHE_TTL = 300


def household_config_cache_key(group_id: int) -> str:
    return f"household_config:{group_id}"


def invalidate_household_config_cache(group_id: int | None) -> None:
    if group_id is not None:
        cache.delete(household_config_cache_key(group_id))


def get_household_config(group_or_id: Any) -> Any:
    """Return cached HouseholdConfig for a group or group_id (TTL 300s)."""
    from tracker.models import HouseholdConfig

    group_id = group_or_id if isinstance(group_or_id, int) else getattr(group_or_id, 'pk', None)
    if group_id is None:
        return HouseholdConfig()
    key = household_config_cache_key(group_id)
    cached = cache.get(key)
    if cached is not None:
        return cached
    config = HouseholdConfig.objects.filter(group_id=group_id).first()
    if config is None:
        config, _ = HouseholdConfig.objects.get_or_create(group_id=group_id)
    cache.set(key, config, timeout=_HOUSEHOLD_CONFIG_CACHE_TTL)
    return config


def safe_next_url(request: HttpRequest, fallback: str = 'dashboard') -> str:
    """Return a validated same-host URL from `next` (POST/GET), or a safe fallback URL."""
    target = (request.POST.get('next') or request.GET.get('next', '') or '').strip()
    allowed_hosts = {request.get_host()}
    require_https = request.is_secure()
    if (
        target
        and not any(ch in target for ch in ('\r', '\n', '\x00', '\\'))
        and (
            (target.startswith('/') and not target.startswith('//'))
            or target.startswith(('http://', 'https://'))
        )
        and url_has_allowed_host_and_scheme(
            target, allowed_hosts=allowed_hosts, require_https=require_https
        )
    ):
        return target
    if (
        fallback
        and isinstance(fallback, str)
        and not any(ch in fallback for ch in ('\r', '\n', '\x00', '\\'))
        and fallback.startswith(('http://', 'https://', '/'))
        and not fallback.startswith('//')
        and url_has_allowed_host_and_scheme(
            fallback, allowed_hosts=allowed_hosts, require_https=require_https
        )
    ):
        return fallback
    if fallback and isinstance(fallback, str) and not fallback.startswith(('/', 'http://', 'https://', '//', '\\')):
        try:
            return reverse(fallback)
        except Exception:
            pass
    return reverse('dashboard')


def safe_redirect(request: HttpRequest, fallback: str = 'dashboard') -> HttpResponseRedirect:
    """Redirect to the `next` POST/GET param only if it's a safe, same-host URL."""
    return HttpResponseRedirect(safe_next_url(request, fallback))


def feature_enabled(user: Any, feature_name: str) -> bool:
    """HouseholdConfig toggle for the user's household; True when there is no group or config."""
    group_id = getattr(user, 'group_id', None)
    if group_id is None:
        group = getattr(user, 'group', None)
        group_id = getattr(group, 'pk', None)
    if group_id is None:
        return True
    try:
        config = get_household_config(group_id)
    except ObjectDoesNotExist:
        return True
    return getattr(config, f'feature_{feature_name}', True)


def fy_start_year(today: datetime.date | None = None) -> int:
    """Return the FY start-year for a date (Apr-Mar cycle)."""
    if today is None:
        today = datetime.date.today()
    return today.year if today.month >= 4 else today.year - 1


def fy_label(fy_start: int) -> str:
    """Format a FY label like 'FY 2025-26'."""
    return f"FY {fy_start}-{str(fy_start + 1)[-2:]}"


_FY_LABEL_RE = re.compile(r'^FY\s*(\d{4})-(\d{2})$')


def fy_start_from_label(label: str | None) -> int | None:
    """Inverse of fy_label: 'FY 2025-26' → 2025. Returns None for blank / 'Long Term' / malformed."""
    m = _FY_LABEL_RE.match((label or '').strip())
    if not m:
        return None
    start = int(m.group(1))
    if (start + 1) % 100 != int(m.group(2)):
        return None
    return start


def pct(part: Any, total: Any) -> Decimal:
    """Percentage with 2-decimal precision; returns ZERO when total is falsy or on conversion error."""
    if not total:
        return ZERO
    try:
        p = Decimal(str(part)) if not isinstance(part, Decimal) else part
        t = Decimal(str(total)) if not isinstance(total, Decimal) else total
        return (p / t * Decimal('100')).quantize(ROUND2)
    except Exception:
        return ZERO


def pnl_pct(pnl: Any, invested: Any) -> Decimal:
    """P&L percentage relative to invested amount."""
    return pct(pnl, invested)


def get_google_credentials_path() -> str:
    """Resolve Google service account JSON path from env (GOOGLE_SHEETS_CREDENTIALS)."""
    path = (
        getattr(settings, 'GOOGLE_SHEETS_CREDENTIALS', '')
        or os.environ.get('GOOGLE_SHEETS_CREDENTIALS', '')
        or os.environ.get('GOOGLE_APPLICATION_CREDENTIALS', '')
    )
    if not path:
        raise ValueError(
            'Set GOOGLE_SHEETS_CREDENTIALS (or GOOGLE_APPLICATION_CREDENTIALS) '
            'to the path of your service account JSON file.'
        )
    return str(path)


def is_primary_household(group: Any) -> bool:
    """Return True if *group* is the deployment's primary/default AccountGroup (lowest PK)."""
    group_id = getattr(group, 'pk', None)
    if group_id is None:
        return False
    from tracker.models import AccountGroup
    primary_id = AccountGroup.objects.order_by('pk').values_list('pk', flat=True).first()
    return primary_id is not None and group_id == primary_id


def get_google_credentials(group: Any = None) -> dict[str, Any] | str:
    """Resolve Google service account credentials for a household group.

    Resolution order:
    1. group.config.google_credentials_json (if group has per-household creds; fails closed on error)
    2. Global GOOGLE_SHEETS_CREDENTIALS env var (ONLY for group=None or the primary/default group)

    Returns:
        dict or str: parsed JSON dict if from DB, file path string if from env.
    """
    if group is not None:
        try:
            config = group.config
        except ObjectDoesNotExist:
            config = None
        raw = (getattr(config, 'google_credentials_json', '') or '').strip()
        if raw:
            try:
                if not raw.startswith('{'):
                    from expenses.crypto import decrypt
                    raw = decrypt(raw).strip()
                import json as _json
                parsed = _json.loads(raw)
                if not isinstance(parsed, dict):
                    raise ValueError("Credentials JSON must be an object.")
                return parsed
            except Exception as exc:
                raise ValueError(
                    "Invalid per-household Google service account credentials."
                ) from exc
        if not is_primary_household(group):
            raise ValueError(
                "No Google service account credentials configured for this household."
            )
    return get_google_credentials_path()

