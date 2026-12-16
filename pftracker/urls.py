from django.contrib import admin
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import path, include
from django.views.generic import RedirectView

admin.site.site_header = 'Vault Administration'


def _public_page(template, page):
    """Login-free pages (home / privacy / terms) for Google OAuth brand verification."""
    import os
    from django.conf import settings as dj_settings
    from django.shortcuts import render

    def view(request):
        site_url = (os.environ.get('VAULT_PUBLIC_URL', '').strip().rstrip('/')
                    or request.build_absolute_uri('/').rstrip('/'))
        contact = (os.environ.get('VAULT_CONTACT_EMAIL', '').strip()
                   or getattr(dj_settings, 'EMAIL_HOST_USER', '') or 'admin@example.com')
        return render(request, template, {
            'page': page, 'site_url': site_url, 'contact_email': contact,
            'updated': '7 October 2026',
        })
    return view


def _blocked(request, *args, **kwargs):
    raise Http404


def _healthz(request):
    return JsonResponse({'status': 'ok', 'service': 'vault'})


def _service_worker(request):
    from django.conf import settings as dj_settings

    sw_path = dj_settings.BASE_DIR / 'static' / 'sw.js'
    if not sw_path.exists():
        raise Http404
    resp = HttpResponse(sw_path.read_bytes(), content_type='application/javascript')
    resp['Cache-Control'] = 'no-cache'
    resp['Service-Worker-Allowed'] = '/'
    return resp

def oauth_discovery(request):
    base = request.build_absolute_uri('/')[:-1]
    return JsonResponse({
        "issuer": base,
        "authorization_endpoint": f"{base}/o/authorize/",
        "token_endpoint": f"{base}/o/token/",
        "registration_endpoint": f"{base}/o/register/",
        "revocation_endpoint": f"{base}/o/revoke_token/",
        "introspection_endpoint": f"{base}/o/introspect/",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post", "none"],
        "scopes_supported": ["read", "write"],
        "service_documentation": f"{base}/",
        "client_name": "Vault Finance",
        "logo_uri": f"{base}/static/icons/icon-512.png",
        "icon_url": f"{base}/static/icons/icon-512.png",
        "icon_uri": f"{base}/static/icons/icon-512.png",
    })

def oauth_protected_resource(request, path=""):
    base = request.build_absolute_uri('/')[:-1]
    return JsonResponse({
        "resource": f"{base}/mcp/sse",
        "authorization_servers": [base],
        "scopes_supported": ["read", "write"],
        "bearer_methods_supported": ["header"],
        "resource_name": "Vault Finance",
        "logo_uri": f"{base}/static/icons/icon-512.png",
        "icon_url": f"{base}/static/icons/icon-512.png",
        "icon_uri": f"{base}/static/icons/icon-512.png",
    })


urlpatterns = [
    path('.well-known/oauth-authorization-server', oauth_discovery),
    path('.well-known/oauth-authorization-server/', oauth_discovery),
    path('.well-known/openid-configuration', oauth_discovery),
    path('.well-known/openid-configuration/', oauth_discovery),
    path('.well-known/oauth-protected-resource', oauth_protected_resource),
    path('.well-known/oauth-protected-resource/', oauth_protected_resource),
    path('.well-known/oauth-protected-resource/<path:path>', oauth_protected_resource),
    path('healthz', _healthz),
    path('healthz/', _healthz),
    path('favicon.ico', RedirectView.as_view(url='/static/icons/icon-192.png', permanent=True)),
    path('apple-touch-icon.png', RedirectView.as_view(url='/static/icons/icon-180.png', permanent=True)),
    path('apple-touch-icon-precomposed.png', RedirectView.as_view(url='/static/icons/icon-180.png', permanent=True)),
    path('sw.js', _service_worker),
    path('about/', _public_page('public/about.html', 'about'), name='about'),
    path('privacy/', _public_page('public/privacy.html', 'privacy'), name='privacy'),
    path('terms/', _public_page('public/terms.html', 'terms'), name='terms'),
    path('vault-manage/', admin.site.urls),
    # Block allauth endpoints we don't use (must come before the allauth include)
    path('accounts/signup/', _blocked),
    path('accounts/login/', _blocked),
    path('accounts/password/', _blocked),
    path('accounts/password/reset/', _blocked),
    path('accounts/password/reset/done/', _blocked),
    path('accounts/password/reset/key/<path:uidb36>/', _blocked),
    path('accounts/password/change/', _blocked),
    path('accounts/password/set/', _blocked),
    path('accounts/email/', _blocked),
    path('accounts/confirm-email/', _blocked),
    path('accounts/confirm-email/<str:key>/', _blocked),
    path('accounts/social/signup/', _blocked),
    path('accounts/social/connections/', _blocked),
    path('accounts/3rdparty/', _blocked),
    path('accounts/3rdparty/<path:rest>', _blocked),
    path('accounts/login/code/', _blocked),
    path('accounts/login/code/<path:rest>', _blocked),
    path('accounts/logout/', _blocked),
    path('accounts/google/login/token/', _blocked),
    path('accounts/reauthenticate/', _blocked),
    path('accounts/2fa/', _blocked),
    path('accounts/', include('allauth.urls')),
    path('o/applications/', _blocked),
    path('o/applications/<path:rest>', _blocked),
    path('o/authorized_tokens/', _blocked),
    path('o/authorized_tokens/<path:rest>', _blocked),
    path('o/register/<str:client_id>/', _blocked),
    path('o/device-authorization/', _blocked),
    path('o/device/', _blocked),
    path('o/device-confirm/<path:rest>', _blocked),
    path('o/device-grant-status/<path:rest>', _blocked),
    path('o/userinfo/', _blocked),
    path('o/logout/', _blocked),
    path('o/', include('oauth2_provider.urls', namespace='oauth2_provider')),
    path('portfolio/', include('portfolio.urls')),
    path('jewellery/', include('jewellery.urls')),
    path('expenses/', include('expenses.urls')),
    path('', include('tracker.urls')),
]
