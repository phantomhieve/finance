"""Data migration: seed AI, SaaS, cloud & digital membership BrandKnowledge and Subscription keywords."""
from django.db import migrations

SUBSCRIPTION_BRANDS_SEED = [
    ('GOOGLEGEMINI', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIADVANCED', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIPRO', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIULTRA', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIPLUS', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIAI', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GEMINIPLAN', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAI', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAIPRO', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAIULTRA', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEAIPLUS', 'Google Gemini', 'Subscriptions', 'smart_toy'),
    ('GOOGLEONE', 'Google One', 'Subscriptions', 'cloud'),
    ('GOOGLEWORKSPACE', 'Google Workspace', 'Subscriptions', 'cloud'),
    ('GOOGLECLOUD', 'Google Cloud', 'Subscriptions', 'cloud'),
    ('APPLECOMBILL', 'Apple', 'Subscriptions', 'phone_iphone'),
    ('APPLEONE', 'Apple One', 'Subscriptions', 'phone_iphone'),
    ('ICLOUD', 'Apple iCloud', 'Subscriptions', 'cloud'),
    ('CLAUDE', 'Claude', 'Subscriptions', 'smart_toy'),
    ('ANTHROPIC', 'Claude', 'Subscriptions', 'smart_toy'),
    ('PERPLEXITY', 'Perplexity', 'Subscriptions', 'smart_toy'),
    ('CURSOR', 'Cursor', 'Subscriptions', 'code'),
    ('MIDJOURNEY', 'Midjourney', 'Subscriptions', 'palette'),
    ('GITHUBCOPILOT', 'GitHub', 'Subscriptions', 'terminal'),
    ('GITHUB', 'GitHub', 'Subscriptions', 'terminal'),
    ('JETBRAINS', 'JetBrains', 'Subscriptions', 'code'),
    ('ELEVENLABS', 'ElevenLabs', 'Subscriptions', 'graphic_eq'),
    ('REPLIT', 'Replit', 'Subscriptions', 'code'),
    ('SUPERGROK', 'Grok', 'Subscriptions', 'smart_toy'),
    ('XAI', 'Grok', 'Subscriptions', 'smart_toy'),
    ('PRIMEVIDEO', 'Prime Video', 'Subscriptions', 'video_camera_front'),
    ('MICROSOFT365', 'Microsoft 365', 'Subscriptions', 'laptop_mac'),
    ('OFFICE365', 'Microsoft 365', 'Subscriptions', 'laptop_mac'),
    ('SONYLIV', 'SonyLIV', 'Subscriptions', 'tv'),
    ('ZEE5', 'ZEE5', 'Subscriptions', 'tv'),
    ('AUDIBLE', 'Audible', 'Subscriptions', 'auto_stories'),
    ('ADOBE', 'Adobe', 'Subscriptions', 'brush'),
    ('CANVA', 'Canva', 'Subscriptions', 'palette'),
    ('NOTION', 'Notion', 'Subscriptions', 'description'),
    ('FIGMA', 'Figma', 'Subscriptions', 'design_services'),
    ('LINKEDINPREMIUM', 'LinkedIn Premium', 'Subscriptions', 'work'),
    ('DROPBOX', 'Dropbox', 'Subscriptions', 'cloud'),
    ('ZOOM', 'Zoom', 'Subscriptions', 'videocam'),
    ('SLACK', 'Slack', 'Subscriptions', 'forum'),
    ('CLOUDFLARE', 'Cloudflare', 'Subscriptions', 'cloud'),
    ('DIGITALOCEAN', 'DigitalOcean', 'Subscriptions', 'dns'),
    ('VERCEL', 'Vercel', 'Subscriptions', 'cloud'),
    ('YOUSTABLE', 'YouStable', 'Subscriptions', 'dns'),
    ('STRAVA', 'Strava', 'Subscriptions', 'directions_run'),
    ('DUOLINGO', 'Duolingo', 'Subscriptions', 'school'),
    ('SUBSTACK', 'Substack', 'Subscriptions', 'article'),
    ('GRAMMARLY', 'Grammarly', 'Subscriptions', 'edit_note'),
    ('MEDIUMCOM', 'Medium', 'Subscriptions', 'article'),
    ('PROTONMAIL', 'Proton', 'Subscriptions', 'shield'),
    ('PROTONVPN', 'Proton', 'Subscriptions', 'vpn_lock'),
    ('NORDVPN', 'NordVPN', 'Subscriptions', 'vpn_lock'),
    ('EXPRESSVPN', 'ExpressVPN', 'Subscriptions', 'vpn_lock'),
    ('1PASSWORD', '1Password', 'Subscriptions', 'password'),
    ('TIMESPRIME', 'Times Prime', 'Subscriptions', 'loyalty'),
    ('SWIGGYONE', 'Swiggy One', 'Subscriptions', 'loyalty'),
    ('ZOMATOGOLD', 'Zomato Gold', 'Subscriptions', 'loyalty'),
]

SUBSCRIPTION_KEYWORDS_SEED = [
    ('SUBSCRIPTION', 'Subscriptions', 'subscriptions', 415),
    ('MEMBERSHIP', 'Subscriptions', 'card_membership', 416),
]


def seed_ai_saas_subscriptions(apps, schema_editor):
    BrandKnowledge = apps.get_model('expenses', 'BrandKnowledge')
    KeywordKnowledge = apps.get_model('expenses', 'KeywordKnowledge')

    for mkey, display_name, cat_name, icon in SUBSCRIPTION_BRANDS_SEED:
        BrandKnowledge.objects.update_or_create(
            merchant_key=mkey,
            defaults={
                'display_name': display_name,
                'category_name': cat_name,
                'icon': icon,
                'source': 'SEED',
                'confidence': 1.0,
            },
        )

    for kw, cat_name, icon, sort_order in SUBSCRIPTION_KEYWORDS_SEED:
        KeywordKnowledge.objects.update_or_create(
            keyword=kw,
            defaults={
                'category_name': cat_name,
                'icon': icon,
                'sort_order': sort_order,
            },
        )

    # Ensure PREMIUM keyword sits after SUBSCRIPTION/MEMBERSHIP so digital subscription rules run first.
    KeywordKnowledge.objects.filter(keyword='PREMIUM', sort_order__lt=430).update(sort_order=430)

    try:
        from expenses.knowledge import invalidate_caches
        invalidate_caches()
    except Exception:
        pass


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0015_expenses_overhaul_data'),
    ]

    operations = [
        migrations.RunPython(seed_ai_saas_subscriptions, reverse_code=migrations.RunPython.noop),
    ]
