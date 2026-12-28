"""Pure data migration: seed canonical Indian commerce/quick-commerce platform brands, fold historical descriptors, and fix legacy retail CREDIT categories.

Strictly ZERO DDL operations (PostgreSQL 18 safe) and preserves all USER/MATCH categories.
"""
import datetime
from decimal import Decimal
import re

from django.db import migrations

# (merchant_key, display_name, category_name, icon)
PLATFORM_BRANDS_SEED = [
    # Quick-commerce & Groceries
    ('BLINKIT', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('BLINKCOMMERCE', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('BLINKITCOMMERCE', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('GROFERS', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('GROFERSINDIA', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('HANDSONTRADES', 'Blinkit', 'Groceries', 'shopping_basket'),
    ('ZEPTO', 'Zepto', 'Groceries', 'shopping_bag'),
    ('ZEPTONOW', 'Zepto', 'Groceries', 'shopping_bag'),
    ('ZEPTOCAFE', 'Zepto', 'Groceries', 'shopping_bag'),
    ('ZEPTOMARKETPLACE', 'Zepto', 'Groceries', 'shopping_bag'),
    ('KIRANAKART', 'Zepto', 'Groceries', 'shopping_bag'),
    ('GEDDITCONVENIENCE', 'Zepto', 'Groceries', 'shopping_bag'),
    ('SWIGGYINSTAMART', 'Swiggy Instamart', 'Groceries', 'shopping_basket'),
    ('INSTAMART', 'Swiggy Instamart', 'Groceries', 'shopping_basket'),
    ('SCOOTSY', 'Swiggy Instamart', 'Groceries', 'shopping_basket'),
    ('BIGBASKET', 'BigBasket', 'Groceries', 'storefront'),
    ('BBNOW', 'BigBasket', 'Groceries', 'shopping_basket'),
    ('BBDAILY', 'BigBasket', 'Groceries', 'shopping_basket'),
    ('SUPERMARKETGROCERY', 'BigBasket', 'Groceries', 'storefront'),
    ('INNOVATIVERETAIL', 'BigBasket', 'Groceries', 'storefront'),
    ('DMART', 'DMart', 'Groceries', 'storefront'),
    ('DMARTREADY', 'DMart', 'Groceries', 'storefront'),
    ('AVENUESUPERMART', 'DMart', 'Groceries', 'storefront'),
    ('JIOMART', 'JioMart', 'Groceries', 'shopping_cart'),
    ('FLIPKARTMINUTES', 'Flipkart Minutes', 'Groceries', 'shopping_basket'),
    ('COUNTRYDELIGHT', 'Country Delight', 'Groceries', 'egg'),
    ('LICIOUS', 'Licious', 'Groceries', 'shopping_basket'),
    ('DELIGHTFULGOURMET', 'Licious', 'Groceries', 'shopping_basket'),
    ('AMAZONFRESH', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    ('AMZNFRESH', 'Amazon Fresh', 'Groceries', 'shopping_basket'),
    # Amazon Subscriptions & Cloud (distinct from retail Amazon)
    ('AMAZONPRIME', 'Amazon Prime', 'Subscriptions', 'video_camera_front'),
    ('AMAZONPRIMEVIDEO', 'Amazon Prime', 'Subscriptions', 'video_camera_front'),
    ('AMZNPRIME', 'Amazon Prime', 'Subscriptions', 'video_camera_front'),
    ('PRIMEVIDEO', 'Prime Video', 'Subscriptions', 'video_camera_front'),
    ('AWS', 'AWS', 'Subscriptions', 'cloud'),
    ('AMAZONWEBSERVICES', 'AWS', 'Subscriptions', 'cloud'),
    ('AWSEMEA', 'AWS', 'Subscriptions', 'cloud'),
    ('AWSINDIA', 'AWS', 'Subscriptions', 'cloud'),
    ('AWSCLOUD', 'AWS', 'Subscriptions', 'cloud'),
    # E-commerce & Marketplaces
    ('AMAZON', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONPAY', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONIN', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONINDIA', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONSELLER', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONRETAIL', 'Amazon', 'Shopping', 'package_2'),
    ('AMAZONBUSINESS', 'Amazon', 'Shopping', 'package_2'),
    ('AMZN', 'Amazon', 'Shopping', 'package_2'),
    ('AMZNMKTP', 'Amazon', 'Shopping', 'package_2'),
    ('AMZNMKTPL', 'Amazon', 'Shopping', 'package_2'),
    ('AMZNPAY', 'Amazon', 'Shopping', 'package_2'),
    ('ASSPL', 'Amazon', 'Shopping', 'package_2'),
    ('CLOUDTAIL', 'Amazon', 'Shopping', 'package_2'),
    ('APPARIO', 'Amazon', 'Shopping', 'package_2'),
    ('CLICKTECH', 'Amazon', 'Shopping', 'package_2'),
    ('COCOBLU', 'Amazon', 'Shopping', 'package_2'),
    ('RKWORLDINFOCOM', 'Amazon', 'Shopping', 'package_2'),
    ('MEESHO', 'Meesho', 'Shopping', 'shopping_bag'),
    ('FASHNEAR', 'Meesho', 'Shopping', 'shopping_bag'),
    ('FASHNEARTECH', 'Meesho', 'Shopping', 'shopping_bag'),
    ('FLIPKART', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('FKRT', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('EKART', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('EKARTLOGISTICS', 'Flipkart', 'Shopping', 'shopping_cart'),
    ('NYKAA', 'Nykaa', 'Shopping', 'spa'),
    ('FSNECOMMERCE', 'Nykaa', 'Shopping', 'spa'),
    ('FSNRETAIL', 'Nykaa', 'Shopping', 'spa'),
    ('FIRSTCRY', 'FirstCry', 'Kids', 'child_care'),
    ('BRAINBEES', 'FirstCry', 'Kids', 'child_care'),
    # Food / Mobility sibling legal entities
    ('SWIGGY', 'Swiggy', 'Eating Out', 'delivery_dining'),
    ('BUNDL', 'Swiggy', 'Eating Out', 'delivery_dining'),
    ('RAPIDO', 'Rapido', 'Travel', 'two_wheeler'),
    ('ROPPEN', 'Rapido', 'Travel', 'two_wheeler'),
    # Amex / masked credit-card bill payment VPAs
    ('EXCCHDFCBANK', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('EXCC', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('AMEXCC', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('AMEXCCHDFCBANK', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
    ('AEBC', 'Credit Card Bill', 'Credit Card Payment', 'credit_card'),
]

_AMEX_CC_VPA_KEYS = frozenset({
    'EXCCHDFCBANK', 'EXCC', 'AMEXCC', 'AMEXCCHDFCBANK', 'AEBC',
})
_KNOWN_CC_BILL_KEYS = frozenset({
    'CRED', 'CLUBAXISB', 'CREDCLUB', 'CREDPAY', 'DREAMPLUG',
    'CHEQ', 'CHEQDIGITAL', 'CHEQONE',
    'EXCCHDFCBANK', 'EXCC', 'AMEXCC', 'AMEXCCHDFCBANK', 'AMEXBILL', 'AMEXCARD', 'AEBC',
    'CREDITCARDPAYMENT', 'CREDITCARD', 'CCPAYMENT', 'CCPMT', 'BPPY', 'UPICC', 'CCPAY', 'PAYTMCC',
})
_CC_VPA_RE = re.compile(
    r'(?:(?:^|[\s*xX·\-])(?:excc@|amexcc|amex\.|aebc|club@axisb|cred\.club@|cheq@)|amexcc@)',
    re.I,
)
# Strictly linear O(N) refund/cashback/reversal/chargeback/credit-note cue detector.
_REFUND_CREDIT_RE = re.compile(
    r'\b(?:refund(?:s|ed|ing)?|revers(?:al|als|ed)|cash[\s\-]?back|charge[\s\-]?back'
    r'|credit[\s\-]?note|(?:order|item|product|purchase)\s+return)\b',
    re.I,
)
_NON_SPEND_CATEGORIES = frozenset({'Credit Card Payment', 'Transfers', 'Investments', 'Refunds'})

# alias_key -> (canonical_display, canonical_key, default_category_name)
ALIAS_TO_CANONICAL = {
    'BLINKIT': ('Blinkit', 'BLINKIT', 'Groceries'),
    'BLINKCOMMERCE': ('Blinkit', 'BLINKIT', 'Groceries'),
    'BLINKCOMMERCELI': ('Blinkit', 'BLINKIT', 'Groceries'),
    'BLINKITCOMMERCE': ('Blinkit', 'BLINKIT', 'Groceries'),
    'GROFERS': ('Blinkit', 'BLINKIT', 'Groceries'),
    'GROFERSINDIA': ('Blinkit', 'BLINKIT', 'Groceries'),
    'HANDSONTRADES': ('Blinkit', 'BLINKIT', 'Groceries'),
    'ZEPTO': ('Zepto', 'ZEPTO', 'Groceries'),
    'ZEPTONOW': ('Zepto', 'ZEPTO', 'Groceries'),
    'ZEPTOCAFE': ('Zepto', 'ZEPTO', 'Groceries'),
    'ZEPTOMARKETPLACE': ('Zepto', 'ZEPTO', 'Groceries'),
    'KIRANAKART': ('Zepto', 'ZEPTO', 'Groceries'),
    'GEDDITCONVENIENCE': ('Zepto', 'ZEPTO', 'Groceries'),
    'SWIGGYINSTAMART': ('Swiggy Instamart', 'SWIGGYINSTAMART', 'Groceries'),
    'INSTAMART': ('Swiggy Instamart', 'SWIGGYINSTAMART', 'Groceries'),
    'SCOOTSY': ('Swiggy Instamart', 'SWIGGYINSTAMART', 'Groceries'),
    'BIGBASKET': ('BigBasket', 'BIGBASKET', 'Groceries'),
    'BBNOW': ('BigBasket', 'BIGBASKET', 'Groceries'),
    'BBDAILY': ('BigBasket', 'BIGBASKET', 'Groceries'),
    'SUPERMARKETGROCERY': ('BigBasket', 'BIGBASKET', 'Groceries'),
    'INNOVATIVERETAIL': ('BigBasket', 'BIGBASKET', 'Groceries'),
    'DMART': ('DMart', 'DMART', 'Groceries'),
    'DMARTREADY': ('DMart', 'DMART', 'Groceries'),
    'AVENUESUPERMART': ('DMart', 'DMART', 'Groceries'),
    'JIOMART': ('JioMart', 'JIOMART', 'Groceries'),
    'FLIPKARTMINUTES': ('Flipkart Minutes', 'FLIPKARTMINUTES', 'Groceries'),
    'COUNTRYDELIGHT': ('Country Delight', 'COUNTRYDELIGHT', 'Groceries'),
    'LICIOUS': ('Licious', 'LICIOUS', 'Groceries'),
    'DELIGHTFULGOURMET': ('Licious', 'LICIOUS', 'Groceries'),
    'AMAZONFRESH': ('Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
    'AMZNFRESH': ('Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
    'AMAZONPRIME': ('Amazon Prime', 'AMAZONPRIME', 'Subscriptions'),
    'AMAZONPRIMEVIDEO': ('Amazon Prime', 'AMAZONPRIME', 'Subscriptions'),
    'AMZNPRIME': ('Amazon Prime', 'AMAZONPRIME', 'Subscriptions'),
    'PRIMEVIDEO': ('Prime Video', 'PRIMEVIDEO', 'Subscriptions'),
    'AWS': ('AWS', 'AWS', 'Subscriptions'),
    'AMAZONWEBSERVICES': ('AWS', 'AWS', 'Subscriptions'),
    'AWSEMEA': ('AWS', 'AWS', 'Subscriptions'),
    'AWSINDIA': ('AWS', 'AWS', 'Subscriptions'),
    'AWSCLOUD': ('AWS', 'AWS', 'Subscriptions'),
    'AMAZON': ('Amazon', 'AMAZON', 'Shopping'),
    'AMAZONPAY': ('Amazon', 'AMAZON', 'Shopping'),
    'AMAZONIN': ('Amazon', 'AMAZON', 'Shopping'),
    'AMAZONINDIA': ('Amazon', 'AMAZON', 'Shopping'),
    'AMAZONSELLER': ('Amazon', 'AMAZON', 'Shopping'),
    'AMAZONRETAIL': ('Amazon', 'AMAZON', 'Shopping'),
    'AMAZONBUSINESS': ('Amazon', 'AMAZON', 'Shopping'),
    'AMZN': ('Amazon', 'AMAZON', 'Shopping'),
    'AMZNMKTP': ('Amazon', 'AMAZON', 'Shopping'),
    'AMZNMKTPL': ('Amazon', 'AMAZON', 'Shopping'),
    'AMZNPAY': ('Amazon', 'AMAZON', 'Shopping'),
    'ASSPL': ('Amazon', 'AMAZON', 'Shopping'),
    'CLOUDTAIL': ('Amazon', 'AMAZON', 'Shopping'),
    'APPARIO': ('Amazon', 'AMAZON', 'Shopping'),
    'CLICKTECH': ('Amazon', 'AMAZON', 'Shopping'),
    'COCOBLU': ('Amazon', 'AMAZON', 'Shopping'),
    'RKWORLDINFOCOM': ('Amazon', 'AMAZON', 'Shopping'),
    'MEESHO': ('Meesho', 'MEESHO', 'Shopping'),
    'FASHNEAR': ('Meesho', 'MEESHO', 'Shopping'),
    'FASHNEARTECH': ('Meesho', 'MEESHO', 'Shopping'),
    'FLIPKART': ('Flipkart', 'FLIPKART', 'Shopping'),
    'FKRT': ('Flipkart', 'FLIPKART', 'Shopping'),
    'EKART': ('Flipkart', 'FLIPKART', 'Shopping'),
    'EKARTLOGISTICS': ('Flipkart', 'FLIPKART', 'Shopping'),
    'MYNTRA': ('Myntra', 'MYNTRA', 'Shopping'),
    'AJIO': ('Ajio', 'AJIO', 'Shopping'),
    'NYKAA': ('Nykaa', 'NYKAA', 'Shopping'),
    'FSNECOMMERCE': ('Nykaa', 'NYKAA', 'Shopping'),
    'FSNRETAIL': ('Nykaa', 'NYKAA', 'Shopping'),
    'TATACLIQ': ('Tata CLiQ', 'TATACLIQ', 'Shopping'),
    'CROMA': ('Croma', 'CROMA', 'Shopping'),
    'RELIANCEDIGITAL': ('Reliance Digital', 'RELIANCEDIGITAL', 'Shopping'),
    'IKEA': ('IKEA', 'IKEA', 'Shopping'),
    'FIRSTCRY': ('FirstCry', 'FIRSTCRY', 'Kids'),
    'BRAINBEES': ('FirstCry', 'FIRSTCRY', 'Kids'),
    'SWIGGY': ('Swiggy', 'SWIGGY', 'Eating Out'),
    'BUNDL': ('Swiggy', 'SWIGGY', 'Eating Out'),
    'ZOMATO': ('Zomato', 'ZOMATO', 'Eating Out'),
    'ANITECHNOLOGIES': ('Ola', 'OLACABS', 'Travel'),
    'ROPPEN': ('Rapido', 'RAPIDO', 'Travel'),
    'INTERGLOBE': ('IndiGo', 'INDIGO', 'Travel'),
    'URBANCLAP': ('Urban Company', 'URBANCOMPANY', 'Househelp'),
    'CUREFIT': ('cult.fit', 'CULTFIT', 'Subscriptions'),
    'INOX': ('PVR INOX', 'PVR', 'Shopping'),
    'IOCL': ('Indian Oil', 'INDIANOIL', 'Fuel'),
    'BPCL': ('Bharat Petroleum', 'BHARATPETROLEUM', 'Fuel'),
}

MULTI_CATEGORY_PLATFORM_KEYS = frozenset({
    'BLINKIT', 'ZEPTO', 'SWIGGYINSTAMART', 'BIGBASKET', 'DMART', 'JIOMART', 'FLIPKARTMINUTES', 'AMAZONFRESH',
    'AMAZON', 'MEESHO', 'FLIPKART', 'MYNTRA', 'AJIO', 'NYKAA', 'TATACLIQ', 'CROMA', 'RELIANCEDIGITAL', 'IKEA',
})

WHOLE_WORD_TOKENS = frozenset({
    'AMZN', 'ASSPL', 'AWS', 'FKRT', 'BUNDL', 'EKART', 'AJIO', 'IKEA', 'INOX', 'IOCL', 'BPCL',
    'LICIOUS', 'DMART', 'CROMA',
})
_CC_BILL_CUES = (
    'credit card bill',
    'credit card payment',
    'cc bill',
    'cc payment',
    'cc pmt',
    'card bill',
    'card payment',
    'bppy',
    'upicc',
)
TOKENS_BY_LEN = sorted(ALIAS_TO_CANONICAL.keys(), key=len, reverse=True)
_WORD_RE = re.compile(r'[A-Z0-9]+')
_NON_ALNUM_RE = re.compile(r'[^A-Z0-9]')
_NOISE_WORDS_RE = re.compile(
    r'\b(?:upi|pos|ecom|imps|neft|rtgs|p2m|p2a|pvt|private|ltd|limited|llp|india|in|inc|co|corp|the|www|com|payments?)\b',
    re.I,
)


def _match_canonical_platform(merchant_key, merchant='', merchant_raw=''):
    """Return (display_name, canonical_key, default_category_name) or None.

    Checks longest-first tokens across both merchant_key and raw/display text so more specific
    sub-brands (e.g. AMAZONWEBSERVICES / AMAZONFRESH / AMAZONPRIME / SWIGGYINSTAMART) always beat
    shorter parent keys (AMAZON / SWIGGY) on historical rows.
    """
    key_u = _NON_ALNUM_RE.sub('', (merchant_key or '').upper())[:60]
    combined_text = f'{merchant or ""} {merchant_raw or ""}'.strip()
    cleaned = _NOISE_WORDS_RE.sub(' ', combined_text.replace('*', ' ').replace('/', ' '))
    compact = _NON_ALNUM_RE.sub('', cleaned.upper())
    words = set(_WORD_RE.findall(cleaned.upper()))
    if key_u:
        words.add(key_u)

    for token in TOKENS_BY_LEN:
        if len(token) <= 4 or token in WHOLE_WORD_TOKENS:
            hit = token in words or key_u == token
        else:
            hit = (key_u and token in key_u) or (compact and token in compact)
        if hit:
            return ALIAS_TO_CANONICAL[token]
    return ALIAS_TO_CANONICAL.get(key_u)


def fold_canonical_platforms_forward(apps, schema_editor):
    BrandKnowledge = apps.get_model('expenses', 'BrandKnowledge')
    KeywordKnowledge = apps.get_model('expenses', 'KeywordKnowledge')
    MerchantRule = apps.get_model('expenses', 'MerchantRule')
    ExpenseCategory = apps.get_model('expenses', 'ExpenseCategory')
    Expense = apps.get_model('expenses', 'Expense')
    PaymentSource = apps.get_model('expenses', 'PaymentSource')
    CardStatement = apps.get_model('expenses', 'CardStatement')
    ManualSubscription = apps.get_model('expenses', 'ManualSubscription')

    # 1. Seed/update canonical platform & legal-entity BrandKnowledge entries.
    for mkey, display_name, cat_name, icon in PLATFORM_BRANDS_SEED:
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

    # Delete stale AI-discovered BrandKnowledge rows that now fold into a seeded canonical platform
    # (e.g. prod's BLINKCOMMERCELI -> BLINKIT).
    stale_ai_bk_ids = []
    for bk in BrandKnowledge.objects.filter(source='AI'):
        matched = _match_canonical_platform(bk.merchant_key, bk.display_name, '')
        if matched and matched[1] != bk.merchant_key:
            stale_ai_bk_ids.append(bk.pk)
    if stale_ai_bk_ids:
        BrandKnowledge.objects.filter(pk__in=stale_ai_bk_ids).delete()

    # 2. Clean up redundant AI MerchantRules on canonical/alias platforms and collision-safely
    # fold any USER MerchantRules sitting on alias keys onto their canonical key.
    ai_rules_to_delete = []
    user_rules_to_fold = []
    for rule in MerchantRule.objects.all():
        matched = _match_canonical_platform(rule.merchant_key, rule.merchant_label, '')
        if not matched:
            continue
        target_display, target_key, _ = matched
        if rule.source == 'AI':
            if target_key in MULTI_CATEGORY_PLATFORM_KEYS or rule.merchant_key != target_key:
                ai_rules_to_delete.append(rule.pk)
        elif rule.merchant_key != target_key:
            user_rules_to_fold.append((rule.pk, rule.group_id, target_key, target_display))

    if ai_rules_to_delete:
        MerchantRule.objects.filter(pk__in=ai_rules_to_delete).delete()
    MerchantRule.objects.filter(source='AI', merchant_key__in=_AMEX_CC_VPA_KEYS).delete()

    for rule_pk, group_id, target_key, target_display in user_rules_to_fold:
        rule = MerchantRule.objects.filter(pk=rule_pk).first()
        if rule is None:
            continue
        existing = MerchantRule.objects.filter(group_id=group_id, merchant_key=target_key).exclude(pk=rule.pk).first()
        if existing is None:
            rule.merchant_key = target_key
            rule.merchant_label = target_display
            rule.save(update_fields=['merchant_key', 'merchant_label'])
        elif existing.source == 'AI':
            existing.delete()
            rule.merchant_key = target_key
            rule.merchant_label = target_display
            rule.save(update_fields=['merchant_key', 'merchant_label'])
        else:
            existing.hits = (existing.hits or 0) + (rule.hits or 0)
            existing.save(update_fields=['hits'])
            rule.delete()

    # 3. Backfill historical Expense rows cleanly (strictly preserving USER & MATCH categories).
    group_cats = {}
    for cat in ExpenseCategory.objects.all().values('id', 'group_id', 'name', 'kind'):
        group_cats.setdefault(cat['group_id'], {})[cat['name']] = (cat['id'], cat['kind'])

    active_user_rules = set(
        MerchantRule.objects.filter(source='USER', is_conflicted=False).values_list('group_id', 'merchant_key')
    )

    to_update = []
    update_fields = [
        'merchant', 'merchant_key', 'category_id',
        'category_source', 'category_confidence', 'review_reason',
    ]

    for exp in Expense.objects.select_related('category').iterator(chunk_size=500):
        # Skip transfer / CC bill payment rows (including historical uncategorised or legacy
        # Shopping-tagged Amazon Pay CC bill payments) so we never rewrite their identity/category.
        if exp.category_id and exp.category.kind == 'TRANSFER':
            continue
        cc_check_text = f'{exp.merchant or ""} {exp.merchant_raw or ""} {exp.email_subject or ""}'.lower()
        if any(cue in cc_check_text for cue in _CC_BILL_CUES):
            continue

        matched = _match_canonical_platform(exp.merchant_key, exp.merchant, exp.merchant_raw)
        if not matched:
            continue

        target_display, target_key, default_cat_name = matched
        changed = False

        if exp.merchant_key != target_key:
            exp.merchant_key = target_key
            changed = True

        # Normalize ugly auto-imported legal descriptors (e.g. 'Blink Commerce Li' -> 'Blinkit'),
        # while preserving '(Refund)' / '(EMI)' tags and customized manual labels.
        cur_merchant = exp.merchant or ''
        preserve_label = (
            cur_merchant.endswith(' (Refund)')
            or cur_merchant.endswith(' (EMI)')
            or (exp.source == 'MANUAL' and target_display.lower() in cur_merchant.lower())
        )
        if not preserve_label and cur_merchant != target_display and exp.source in ('EMAIL', 'STATEMENT'):
            exp.merchant = target_display
            changed = True

        # STRICT INVARIANT: Never mutate category or category_source for USER or MATCH rows.
        if exp.category_source not in ('USER', 'MATCH'):
            cats_map = group_cats.get(exp.group_id, {})
            if exp.direction == 'DEBIT':
                if (exp.group_id, target_key) not in active_user_rules:
                    target_cat_info = cats_map.get(default_cat_name)
                    if target_cat_info:
                        target_cat_id = target_cat_info[0]
                        should_set_cat = (
                            exp.category_id is None
                            or (exp.category_source == 'AI' and exp.category_id == target_cat_id)
                            or (target_key == 'AWS' and exp.category_id and exp.category.name == 'Shopping')
                        )
                        if should_set_cat and (
                            exp.category_id != target_cat_id
                            or exp.category_source != 'KEYWORD'
                            or exp.review_reason != ''
                        ):
                            exp.category_id = target_cat_id
                            exp.category_source = 'KEYWORD'
                            exp.category_confidence = 0.7
                            exp.review_reason = ''
                            changed = True
            elif exp.direction == 'CREDIT':
                # Fix legacy retail CREDIT rows stuck on a SPEND category (e.g. Meesho / Amazon Pay -> Shopping).
                if exp.category_id and exp.category.kind == 'SPEND':
                    refunds_info = cats_map.get('Refunds')
                    if refunds_info:
                        exp.category_id = refunds_info[0]
                        exp.category_source = 'KEYWORD'
                        exp.category_confidence = 0.7
                        exp.review_reason = ''
                        changed = True

        if changed:
            to_update.append(exp)
            if len(to_update) >= 500:
                Expense.objects.bulk_update(to_update, update_fields)
                to_update.clear()

    if to_update:
        Expense.objects.bulk_update(to_update, update_fields)

    # 4. Repair misclassified auto-created CREDIT_CARD PaymentSource shells colliding with an
    # existing BANK_ACCOUNT source on the same (group, institution, last4) — e.g. HDFC bank UPI
    # debits paying an Amex credit card bill where payee text contained "Credit Card".
    bank_sources_by_sig = {}
    for ps in PaymentSource.objects.filter(kind='BANK_ACCOUNT').exclude(last4=''):
        sig = (ps.group_id, (ps.institution or '').strip().lower(), ps.last4)
        bank_sources_by_sig.setdefault(sig, ps.pk)

    for cc_ps in PaymentSource.objects.filter(kind='CREDIT_CARD', is_auto=True).exclude(last4=''):
        sig = (cc_ps.group_id, (cc_ps.institution or '').strip().lower(), cc_ps.last4)
        bank_pk = bank_sources_by_sig.get(sig)
        if not bank_pk:
            continue
        repoint_ids = []
        for exp in Expense.objects.filter(
            payment_source_id=cc_ps.pk, direction='DEBIT', channel='UPI',
        ).select_related('category'):
            is_xfer = bool(exp.category_id and exp.category.kind == 'TRANSFER')
            mkey_u = (exp.merchant_key or '').strip().upper()
            raw_txt = f'{exp.merchant_raw or ""} {exp.merchant or ""}'
            if is_xfer or mkey_u in _KNOWN_CC_BILL_KEYS or _CC_VPA_RE.search(raw_txt):
                repoint_ids.append(exp.pk)
        if repoint_ids:
            Expense.objects.filter(pk__in=repoint_ids).update(payment_source_id=bank_pk)
        has_refs = (
            Expense.objects.filter(payment_source_id=cc_ps.pk).exists()
            or CardStatement.objects.filter(payment_source_id=cc_ps.pk).exists()
            or ManualSubscription.objects.filter(payment_source_id=cc_ps.pk).exists()
        )
        if not has_refs:
            cc_ps.delete()

    # 5. Normalize historical masked excc@hdfcbank / Amex CC bill UPI debits.
    cc_debit_updates = []
    cc_debit_fields = [
        'merchant', 'merchant_key', 'category_id', 'category_source',
        'category_confidence', 'review_reason', 'is_flagged', 'flag_reasons',
    ]
    for exp in Expense.objects.filter(
        is_deleted=False, direction='DEBIT', source='EMAIL',
    ).select_related('category'):
        mkey_u = (exp.merchant_key or '').strip().upper()
        raw_txt = f'{exp.merchant_raw or ""} {exp.merchant or ""}'
        is_excc = mkey_u in _AMEX_CC_VPA_KEYS or bool(
            re.search(r'(?:^|[\s*xX·\-])excc@[a-z0-9]{2,}\b', raw_txt, re.I)
        )
        if not is_excc:
            continue
        changed = False
        if (exp.merchant or '').lower().startswith('upi · ') or mkey_u in _AMEX_CC_VPA_KEYS:
            if exp.merchant != 'Credit Card Bill':
                exp.merchant = 'Credit Card Bill'
                changed = True
            if exp.merchant_key != 'CREDITCARDPAYMENT':
                exp.merchant_key = 'CREDITCARDPAYMENT'
                changed = True
        cc_info = group_cats.get(exp.group_id, {}).get('Credit Card Payment')
        if cc_info and exp.category_source not in ('USER', 'MATCH'):
            if (
                exp.category_id != cc_info[0]
                or exp.category_source != 'KEYWORD'
                or exp.review_reason != ''
            ):
                exp.category_id = cc_info[0]
                exp.category_source = 'KEYWORD'
                exp.category_confidence = 0.95
                exp.review_reason = ''
                changed = True
            if exp.is_flagged and not exp.flag_reviewed:
                exp.is_flagged = False
                exp.flag_reasons = []
                changed = True
        if changed:
            cc_debit_updates.append(exp)
    if cc_debit_updates:
        Expense.objects.bulk_update(cc_debit_updates, cc_debit_fields)

    # 6. Pair unpaired live CREDIT_CARD bill-payment credits with exact-amount (±₹1) matching
    # bank/UPI CC-bill or TRANSFER debits within ±5 days so duplicate legs collapse cleanly.
    already_paired_ids = set(
        Expense.objects.filter(
            is_deleted=False, paired_expense__isnull=False,
        ).values_list('paired_expense_id', flat=True)
    )
    unpaired_cc_credits = list(
        Expense.objects.filter(
            is_deleted=False,
            direction='CREDIT',
            refund_of__isnull=True,
            paired_expense__isnull=True,
            payment_source__kind='CREDIT_CARD',
            category__name='Credit Card Payment',
        ).select_related('payment_source', 'category')
    )
    if unpaired_cc_credits:
        pair_updates = {}
        pair_fields = [
            'paired_expense_id', 'category_id', 'category_source',
            'category_confidence', 'review_reason', 'is_flagged', 'flag_reasons',
        ]
        used_debits = set(already_paired_ids)
        for cred in unpaired_cc_credits:
            cats_map = group_cats.get(cred.group_id, {})
            cc_info = cats_map.get('Credit Card Payment')
            xfer_info = cats_map.get('Transfers')
            if not cc_info:
                continue
            cc_cat_id = cc_info[0]
            xfer_cat_id = xfer_info[0] if xfer_info else None
            lo_dt = cred.txn_date - datetime.timedelta(days=5)
            hi_dt = cred.txn_date + datetime.timedelta(days=5)
            cand_debits = list(
                Expense.objects.filter(
                    group_id=cred.group_id,
                    is_deleted=False,
                    direction='DEBIT',
                    currency=cred.currency,
                    txn_date__gte=lo_dt,
                    txn_date__lte=hi_dt,
                    amount__gte=cred.amount - Decimal('1.00'),
                    amount__lte=cred.amount + Decimal('1.00'),
                ).select_related('category', 'payment_source')
            )
            best = []
            for deb in cand_debits:
                if deb.pk in used_debits:
                    continue
                if deb.payment_source_id and cred.payment_source_id and deb.payment_source_id == cred.payment_source_id:
                    continue
                is_xfer = bool(deb.category_id and deb.category.kind == 'TRANSFER')
                mkey_u = (deb.merchant_key or '').strip().upper()
                raw_txt = f'{deb.merchant_raw or ""} {deb.merchant or ""}'
                is_strong_cc = mkey_u in _KNOWN_CC_BILL_KEYS or bool(_CC_VPA_RE.search(raw_txt))
                if deb.payment_source_id and deb.payment_source.kind == 'CREDIT_CARD' and not is_xfer:
                    continue
                if not (is_xfer or is_strong_cc):
                    continue
                best.append((
                    0 if is_strong_cc else 1,
                    abs(cred.amount - deb.amount),
                    abs((cred.txn_date - deb.txn_date).days),
                    deb.pk,
                    deb,
                ))
            if not best:
                continue
            best.sort(key=lambda item: item[:4])
            match_deb = best[0][4]
            used_debits.add(match_deb.pk)

            cred.paired_expense_id = match_deb.pk
            cred.category_id = cc_cat_id
            cred.category_source = 'MATCH'
            cred.category_confidence = 1.0
            cred.review_reason = ''
            pair_updates[cred.pk] = cred

            can_upgrade_deb = (
                match_deb.category_source != 'USER'
                or (xfer_cat_id is not None and match_deb.category_id == xfer_cat_id)
            )
            deb_changed = False
            if can_upgrade_deb and (
                match_deb.category_id != cc_cat_id or match_deb.category_source != 'MATCH'
            ):
                match_deb.category_id = cc_cat_id
                match_deb.category_source = 'MATCH'
                match_deb.category_confidence = 1.0
                deb_changed = True
            if match_deb.review_reason:
                match_deb.review_reason = ''
                deb_changed = True
            if match_deb.is_flagged and not match_deb.flag_reviewed:
                match_deb.is_flagged = False
                match_deb.flag_reasons = []
                deb_changed = True
            if deb_changed:
                pair_updates[match_deb.pk] = match_deb

        if pair_updates:
            Expense.objects.bulk_update(list(pair_updates.values()), pair_fields)

    # 7. Repair non-USER BANK_ACCOUNT CREDIT rows currently stuck on Refunds that have no
    # refund_of link, no refund/cashback/reversal/chargeback/credit-note cue, and no known
    # SPEND brand/keyword (e.g. HUF / household-member / P2P / NEFT / IMPS deposits such as
    # Atul Kumar Khetan ₹60,000 on HDFC ••0824) -> Transfers so they never net against spend.
    spend_brand_keys = set(
        BrandKnowledge.objects.exclude(category_name__in=_NON_SPEND_CATEGORIES)
        .values_list('merchant_key', flat=True)
    )
    spend_brand_keys |= {
        k for k, (_, _, cat_name) in ALIAS_TO_CANONICAL.items()
        if cat_name not in _NON_SPEND_CATEGORIES
    }
    spend_keywords = set(
        KeywordKnowledge.objects.exclude(category_name__in=_NON_SPEND_CATEGORIES)
        .values_list('keyword', flat=True)
    )
    bank_credit_updates = []
    bank_credit_fields = [
        'category_id', 'category_source', 'category_confidence', 'review_reason',
    ]
    for exp in Expense.objects.filter(
        is_deleted=False,
        direction='CREDIT',
        payment_source__kind='BANK_ACCOUNT',
        category__name='Refunds',
        refund_of__isnull=True,
    ).exclude(category_source='USER').select_related('category'):
        combined = f'{exp.merchant or ""} {exp.merchant_raw or ""} {exp.email_subject or ""} {exp.notes or ""}'
        if _REFUND_CREDIT_RE.search(combined):
            continue
        mkey_u = _NON_ALNUM_RE.sub('', (exp.merchant_key or '').upper())[:60]
        if mkey_u and mkey_u in spend_brand_keys:
            continue
        matched_plat = _match_canonical_platform(exp.merchant_key, exp.merchant, exp.merchant_raw)
        if matched_plat and matched_plat[2] not in _NON_SPEND_CATEGORIES:
            continue
        text_words = set(_WORD_RE.findall(f'{exp.merchant or ""} {exp.merchant_raw or ""}'.upper()))
        if any(
            (kw in text_words or mkey_u == kw) if len(kw) <= 4 else (kw in mkey_u or kw in text_words)
            for kw in spend_keywords
        ):
            continue
        xfer_info = group_cats.get(exp.group_id, {}).get('Transfers')
        if not xfer_info:
            continue
        exp.category_id = xfer_info[0]
        exp.category_source = 'KEYWORD'
        exp.category_confidence = 0.7
        exp.review_reason = ''
        bank_credit_updates.append(exp)
    if bank_credit_updates:
        Expense.objects.bulk_update(bank_credit_updates, bank_credit_fields)

    try:
        from expenses.knowledge import invalidate_caches
        invalidate_caches()
    except Exception:
        pass


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0016_subscription_ai_saas_knowledge'),
    ]

    operations = [
        migrations.RunPython(fold_canonical_platforms_forward, reverse_code=migrations.RunPython.noop),
    ]
