"""Regression tests for variable-tier / multi-amount subscriptions, AI/SaaS categorization, and matrix UI."""
from __future__ import annotations

import datetime
import time
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from portfolio.templatetags.indian_format import inr_compact
from tracker.models import AccountGroup, User

from . import anomaly, parsing
from .ai.prompts import ANOMALY_SYSTEM, CATEGORISE_SYSTEM
from .analytics import _resolve_subscription_service, _strip_tier_suffix, subscription_summary
from .categories import (
    _recurring_hints,
    categories_by_name,
    categorise_expense,
    categorise_expenses_with_ai,
)
from .ingestion import build_expense
from .knowledge import invalidate_caches
from .models import (
    BrandKnowledge,
    Expense,
    KeywordKnowledge,
    ManualSubscription,
    MerchantRule,
)
from .subscriptions import find_link_candidates, match_expense_to_subscription


class SubscriptionTiersTestCase(TestCase):
    def setUp(self):
        patcher = mock.patch('expenses.ai.ai_available', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.group = AccountGroup.objects.create(name='Subs Tier Household')
        self.group.config.feature_expenses = True
        self.group.config.save()

        self.user = User.objects.create_user(
            username='sub_primary',
            password='pw-123456',
            user_type='PRIMARY',
            group=self.group,
            email='sub_primary@example.com',
            first_name='Aarav',
        )
        self.spouse = User.objects.create_user(
            username='sub_spouse',
            password='pw-123456',
            user_type='ACCOUNT_HOLDER',
            group=self.group,
            email='sub_spouse@example.com',
            first_name='Meera',
        )
        invalidate_caches()
        self.cats = categories_by_name(self.group)

    def _create_expense(
        self,
        amount: str | Decimal,
        merchant: str,
        txn_date: datetime.date,
        *,
        merchant_raw: str = '',
        category: str | None = None,
        category_source: str = 'NONE',
        channel: str = 'CARD',
        source: str = 'EMAIL',
        auto_categorise: bool = False,
        manual_subscription: ManualSubscription | None = None,
    ) -> Expense:
        disp, key = parsing.normalize_merchant(merchant)
        exp = Expense(
            group=self.group,
            amount=Decimal(str(amount)),
            direction='DEBIT',
            txn_date=txn_date,
            merchant=disp or merchant,
            merchant_raw=merchant_raw or merchant,
            merchant_key=key,
            category=self.cats.get(category) if category else None,
            category_source=category_source,
            channel=channel,
            source=source,
            manual_subscription=manual_subscription,
            member=self.user,
            created_by=self.user,
        )
        if auto_categorise:
            categorise_expense(exp, self.cats)
        exp.save()
        return exp

    def test_seeded_ai_saas_knowledge_catalog(self):
        for key in ('GOOGLEGEMINI', 'GOOGLEONE', 'GOOGLEAI', 'CLAUDE', 'PERPLEXITY', 'CURSOR', 'APPLEONE', 'ICLOUD', 'SWIGGYONE'):
            obj = BrandKnowledge.objects.filter(merchant_key=key).first()
            self.assertIsNotNone(obj, f'{key} should be seeded in BrandKnowledge')
            self.assertEqual(obj.category_name, 'Subscriptions')
        for kw in ('SUBSCRIPTION', 'MEMBERSHIP'):
            kw_obj = KeywordKnowledge.objects.filter(keyword=kw).first()
            self.assertIsNotNone(kw_obj, f'{kw} should be seeded in KeywordKnowledge')
            self.assertEqual(kw_obj.category_name, 'Subscriptions')

    def test_gemini_and_ai_saas_normalization_and_retail_non_hijacking(self):
        # All Gemini / Google AI plan descriptors fold into one canonical service & Subscriptions category
        for raw in (
            'GOOGLE *Gemini',
            'GOOGLE *Google AI Pro',
            'GOOGLE *Google AI Ultra',
            'Gemini Pro',
            'Gemini Ultra',
            'Gemini Plan',
            'Gemini 1800',
            'Gemini',
            'Gemini Premium',
        ):
            disp, key = parsing.normalize_merchant(raw)
            self.assertEqual((disp, key), ('Google Gemini', 'GOOGLEGEMINI'), raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), 'Subscriptions', raw)

        # Other AI / SaaS / Cloud / Apple / membership descriptors
        expected_subs = [
            ('GOOGLE *Google One', 'Google One'),
            ('GOOGLE WORKSPACE', 'Google Workspace'),
            ('CLAUDE.AI SUBSCRIPTION', 'Claude'),
            ('ANTHROPIC API', 'Claude'),
            ('PERPLEXITY PRO', 'Perplexity'),
            ('CURSOR AI IDE', 'Cursor'),
            ('MIDJOURNEY INC', 'Midjourney'),
            ('GITHUB COPILOT', 'GitHub'),
            ('APPLE.COM/BILL', 'Apple'),
            ('APPLE ONE', 'Apple One'),
            ('ICLOUD STORAGE', 'Apple iCloud'),
            ('MICROSOFT 365', 'Microsoft 365'),
            ('SWIGGY ONE', 'Swiggy One'),
            ('ZOMATO GOLD', 'Zomato Gold'),
        ]
        for raw, expected_name in expected_subs:
            disp, key = parsing.normalize_merchant(raw)
            self.assertEqual(disp, expected_name, raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), 'Subscriptions', raw)

        # Indian retail "Gemini ..." MUST NEVER be hijacked to Google Gemini / Subscriptions
        retail_cases = [
            ('Gemini Hospital', 'Bills & Utilities'),
            ('Gemini Bakery', 'Eating Out'),
            ('Gemini Supermarket', 'Groceries'),
            ('Gemini Electronics', 'Shopping'),
            ('Gemini Travels', 'Travel'),
        ]
        for raw, expected_cat in retail_cases:
            disp, key = parsing.normalize_merchant(raw)
            self.assertNotEqual(key, 'GOOGLEGEMINI', raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), expected_cat, raw)

        # Generic Google / Apple hardware & Amazon/Swiggy retail MUST NOT route to Subscriptions
        for raw in ('Google Store', 'Google Pixel', 'Apple Store', 'Apple India'):
            disp, key = parsing.normalize_merchant(raw)
            self.assertNotEqual(parsing.brand_category(key, f'{disp} {raw}'), 'Subscriptions', raw)

        for raw, expected_cat in (('Amazon Pay', 'Shopping'), ('Swiggy', 'Eating Out'), ('Zomato', 'Eating Out')):
            disp, key = parsing.normalize_merchant(raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), expected_cat, raw)

    def test_premium_keyword_guard_saas_vs_insurance(self):
        # Digital/SaaS "* Premium" must route to Subscriptions (never hijacked to Bills & Utilities)
        for raw in ('Gemini Premium', 'LinkedIn Premium', 'X Premium', 'Telegram Premium', 'Substack Premium'):
            disp, key = parsing.normalize_merchant(raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), 'Subscriptions', raw)

        # Insurance premiums MUST still route to Bills & Utilities
        for raw in ('LIC Insurance Premium', 'HDFC Life Policy Premium', 'Star Health Premium'):
            disp, key = parsing.normalize_merchant(raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), 'Bills & Utilities', raw)

        # Unfamiliar "* Premium" without insurance or digital cues must NOT silently misroute to Bills & Utilities
        disp, key = parsing.normalize_merchant('Acme Unknown Premium')
        self.assertIsNone(parsing.brand_category(key, f'{disp} Acme Unknown Premium'))

    def test_prior_subscription_history_and_conflicted_rule_circuit_breaker(self):
        # 1. Custom SaaS (not in BrandKnowledge) with prior Subscriptions charge auto-categorizes tier jump
        self._create_expense(
            '1800.00', 'Kagi Search', datetime.date(2026, 10, 5),
            category='Subscriptions', category_source='USER',
        )
        nov_kagi = self._create_expense(
            '6000.00', 'Kagi Search', datetime.date(2026, 11, 5),
            auto_categorise=True,
        )
        self.assertIsNotNone(nov_kagi.category)
        self.assertEqual(nov_kagi.category.name, 'Subscriptions')
        self.assertEqual(nov_kagi.category_source, 'RULE')

        # 2. Conflicted MerchantRule MUST act as a hard circuit breaker (never overridden by prior history)
        self._create_expense(
            '1800.00', 'Mixed Cloud Vendor', datetime.date(2026, 10, 8),
            category='Subscriptions', category_source='USER',
        )
        _, mixed_key = parsing.normalize_merchant('Mixed Cloud Vendor')
        MerchantRule.objects.create(
            group=self.group,
            merchant_key=mixed_key,
            merchant_label='Mixed Cloud Vendor',
            category=self.cats['Subscriptions'],
            source='USER',
            is_conflicted=True,
            conflict_categories=['Shopping', 'Subscriptions'],
        )
        nov_mixed = self._create_expense(
            '6000.00', 'Mixed Cloud Vendor', datetime.date(2026, 11, 8),
            auto_categorise=True,
        )
        self.assertIsNone(nov_mixed.category)
        self.assertEqual(nov_mixed.review_reason, 'RULE_CONFLICT')

        # 3. Multi-purpose retail (AMAZON) with a prior Subscriptions charge stays Shopping via BrandKnowledge
        self._create_expense(
            '1499.00', 'Amazon', datetime.date(2026, 10, 10),
            category='Subscriptions', category_source='USER',
        )
        nov_amz = self._create_expense(
            '6000.00', 'Amazon', datetime.date(2026, 11, 10),
            auto_categorise=True,
        )
        self.assertEqual(nov_amz.category.name, 'Shopping')

    def test_recurring_hints_variable_tier_and_prompts(self):
        self.assertIn('Google Gemini', CATEGORISE_SYSTEM)
        self.assertIn('Perplexity', CATEGORISE_SYSTEM)
        self.assertIn('1,800/mo to ₹6,000/mo', CATEGORISE_SYSTEM)
        self.assertIn('plan tier upgrades', ANOMALY_SYSTEM)

        # Prior Subscriptions charge at ₹1,800 -> new ₹6,000 uncategorized charge emits tier-change hint
        self._create_expense(
            '1800.00', 'Suno Studio', datetime.date(2026, 10, 4),
            category='Subscriptions', category_source='USER',
        )
        nov_suno = self._create_expense(
            '6000.00', 'Suno Studio', datetime.date(2026, 11, 4),
        )
        # Busy retail merchant with 4 orders in prior month should NOT emit subscription hint
        for day in (2, 7, 14, 21):
            self._create_expense(
                '650.00', 'Local Mart Express', datetime.date(2026, 10, day),
                category='Groceries', category_source='USER',
            )
        nov_mart = self._create_expense(
            '2100.00', 'Local Mart Express', datetime.date(2026, 11, 5),
        )

        hints = _recurring_hints(self.group, [nov_suno, nov_mart], frozenset({'', 'UNKNOWN'}))
        self.assertIn(nov_suno.pk, hints)
        self.assertIn('1800', hints[nov_suno.pk])
        self.assertIn('6000', hints[nov_suno.pk])
        self.assertIn('plan tier change', hints[nov_suno.pk])
        self.assertNotIn(nov_mart.pk, hints)

        # Verify AI categorization receives the variable-tier recurring_hint
        captured = []

        def fake_cat(items, allowed, examples):
            captured.extend(items)
            return {nov_suno.pk: ('Subscriptions', 0.94)}

        with mock.patch('expenses.categories.ai.ai_available', return_value=True), \
             mock.patch('expenses.categories.ai.categorise', side_effect=fake_cat):
            updated = categorise_expenses_with_ai(self.group, [nov_suno])
        self.assertEqual(updated, 1)
        self.assertEqual(len(captured), 1)
        self.assertIn('plan tier change', captured[0]['recurring_hint'])

    def test_anomaly_does_not_false_flag_subscription_tier_upgrade(self):
        # 5 prior subscription charges (typical ₹500-₹1,800) including Google Gemini ₹1,800 in Oct
        for m_idx, (merch, amt) in enumerate([
            ('Netflix', '649.00'),
            ('Spotify', '199.00'),
            ('YouTube Premium', '149.00'),
            ('Google One', '650.00'),
            ('Google Gemini', '1800.00'),
        ], start=1):
            self._create_expense(
                amt, merch, datetime.date(2026, 10, m_idx),
                category='Subscriptions', category_source='KEYWORD',
            )

        # Nov upgrade: Google Gemini jumps ₹1,800 -> ₹6,000 (>3x category median) -> NOT flagged
        nov_upgrade = self._create_expense(
            '6000.00', 'Google Gemini', datetime.date(2026, 11, 5),
            category='Subscriptions', category_source='KEYWORD',
        )
        self.assertEqual(anomaly.evaluate(nov_upgrade), [])

        # True double-billing the next day MUST still be flagged as a duplicate
        dup_charge = self._create_expense(
            '6000.00', 'Google Gemini', datetime.date(2026, 11, 6),
            category='Subscriptions', category_source='KEYWORD',
        )
        reasons = anomaly.evaluate(dup_charge)
        self.assertTrue(any('double charge' in r for r in reasons), reasons)

    def test_manual_subscription_variable_tier_linking_and_no_double_count(self):
        sub = ManualSubscription.objects.create(
            group=self.group,
            name='Google Gemini',
            amount=Decimal('1800.00'),
            category=self.cats['Subscriptions'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            match_keyword='gemini',
            billing_day=5,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )

        # Month 1 (Oct): ₹1,800 alert matches via Pass 1
        parsed_oct = parsing.ParsedTransaction(
            amount=Decimal('1800.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 10, 5),
            merchant='Google Gemini',
            merchant_raw='GOOGLE *GEMINI',
            merchant_key='GOOGLEGEMINI',
            channel='CARD',
            instrument='CREDIT_CARD',
        )
        exp_oct, created_oct = build_expense(
            self.group, parsed_oct, source='EMAIL', member=self.user,
            message_id='gem-oct', dedupe_key='gm:gem-oct', cats=self.cats,
        )
        self.assertTrue(created_oct)
        self.assertEqual(exp_oct.manual_subscription, sub)

        # Month 2 (Nov): ₹1 mandate test debit MUST NOT hijack the subscription slot
        parsed_test = parsing.ParsedTransaction(
            amount=Decimal('1.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 11, 2),
            merchant='Google Gemini',
            merchant_raw='GOOGLE *GEMINI E-MANDATE',
            merchant_key='GOOGLEGEMINI',
            channel='AUTO_DEBIT',
            instrument='CREDIT_CARD',
        )
        exp_test, _ = build_expense(
            self.group, parsed_test, source='EMAIL', member=self.user,
            message_id='gem-test', dedupe_key='gm:gem-test', cats=self.cats,
        )
        self.assertIsNone(exp_test.manual_subscription)

        # Month 2 (Nov): ₹6,000 plan upgrade auto-links via Pass 2!
        parsed_nov = parsing.ParsedTransaction(
            amount=Decimal('6000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 11, 5),
            merchant='Google Gemini',
            merchant_raw='GOOGLE *GOOGLE AI ULTRA',
            merchant_key='GOOGLEGEMINI',
            channel='CARD',
            instrument='CREDIT_CARD',
        )
        exp_nov, created_nov = build_expense(
            self.group, parsed_nov, source='EMAIL', member=self.user,
            message_id='gem-nov', dedupe_key='gm:gem-nov', cats=self.cats,
        )
        self.assertTrue(created_nov)
        self.assertEqual(exp_nov.manual_subscription, sub)
        self.assertEqual(exp_nov.category, self.cats['Subscriptions'])

        # Remove ₹1 test debit so summary tests clean Oct + Nov + unlogged Dec
        exp_test.delete()

        # Verify summary on Dec 10 (Dec is unlogged scheduled):
        # - No double-count in Nov (total = 1800 + 6000 + 1800 scheduled Dec = 9600, Nov itself = 6000)
        # - Scheduled Dec placeholder MUST NOT clobber latest_amount (remains ₹6,000!)
        subs_data = subscription_summary(self.group, 2026, today=datetime.date(2026, 12, 10))
        gem_svc = next(s for s in subs_data['services'] if s['name'] == 'Google Gemini')
        self.assertTrue(gem_svc['is_manual'])
        self.assertEqual(gem_svc['latest_amount'], Decimal('6000.00'))
        self.assertEqual(gem_svc['previous_amount'], Decimal('1800.00'))
        self.assertEqual(gem_svc['price_delta'], Decimal('4200.00'))
        self.assertEqual(gem_svc['change_direction'], 'up')
        self.assertTrue(gem_svc['has_price_change'])

        by_mo = {(mv['year'], mv['month']): mv for mv in gem_svc['months_data']}
        self.assertEqual(by_mo[(2026, 10)]['amount'], Decimal('1800.00'))
        self.assertEqual(by_mo[(2026, 11)]['amount'], Decimal('6000.00'))
        self.assertEqual(by_mo[(2026, 11)]['changed_from_prev'], 'up')
        self.assertTrue(by_mo[(2026, 12)]['is_scheduled'])
        self.assertEqual(by_mo[(2026, 12)]['changed_from_prev'], '')

        # ManualSubscription object carries actual latest amount metadata
        msub_meta = next(m for m in subs_data['manual_subscriptions'] if m.pk == sub.pk)
        self.assertEqual(msub_meta.latest_linked_amount, Decimal('6000.00'))
        self.assertTrue(msub_meta.has_amount_change)
        self.assertEqual(msub_meta.amount_delta, Decimal('4200.00'))

        # Generic retail ManualSubscription MUST NOT Pass-2 auto-link arbitrary shopping orders
        amz_sub = ManualSubscription.objects.create(
            group=self.group,
            name='Amazon Prime',
            amount=Decimal('1499.00'),
            category=self.cats['Subscriptions'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            match_keyword='amazon',
            billing_day=10,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )
        amz_order = self._create_expense(
            '6500.00', 'Amazon', datetime.date(2026, 11, 12),
            category='Shopping', category_source='KEYWORD',
        )
        self.assertIsNone(match_expense_to_subscription(amz_order, subs=[amz_sub]))

        # find_link_candidates ALWAYS surfaces a tier-changed charge for 1-click UI linking
        unlinked_sub = ManualSubscription.objects.create(
            group=self.group,
            name='Claude',
            amount=Decimal('1800.00'),
            category=self.cats['Subscriptions'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            match_keyword='',
            billing_day=10,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )
        claude_upgrade = self._create_expense(
            '8500.00', 'Claude', datetime.date(2026, 11, 11),
            category='Subscriptions', category_source='KEYWORD',
        )
        cands = find_link_candidates(unlinked_sub, 2026, 11)
        self.assertIn(claude_upgrade, cands)

    def test_auto_detected_variable_tier_upgrade_downgrade_jitter_and_views(self):
        # 1. Google Gemini: Oct ₹1,800 (GOOGLE *Gemini) -> Nov ₹6,000 (GOOGLE *Google AI Ultra)
        e_oct = self._create_expense(
            '1800.00', 'GOOGLE *Gemini', datetime.date(2026, 10, 4), auto_categorise=True,
        )
        e_nov = self._create_expense(
            '6000.00', 'GOOGLE *Google AI Ultra', datetime.date(2026, 11, 4), auto_categorise=True,
        )
        self.assertEqual(e_oct.category.name, 'Subscriptions')
        self.assertEqual(e_nov.category.name, 'Subscriptions')

        # 2. Downgrade: Claude ₹6,000 (Oct) -> ₹1,800 (Nov)
        self._create_expense('6000.00', 'CLAUDE MAX', datetime.date(2026, 10, 6), auto_categorise=True)
        self._create_expense('1800.00', 'CLAUDE PRO', datetime.date(2026, 11, 6), auto_categorise=True)

        # 3. Minor forex/GST jitter: Netflix ₹649 (Oct) -> ₹652 (Nov) -> NOT a price change
        self._create_expense('649.00', 'NETFLIX', datetime.date(2026, 10, 8), auto_categorise=True)
        self._create_expense('652.00', 'NETFLIX', datetime.date(2026, 11, 8), auto_categorise=True)

        # 4. Unknown custom Subscriptions vendor with tier suffixes merges cleanly into ONE row
        self._create_expense(
            '1200.00', 'Runway Pro', datetime.date(2026, 10, 9),
            category='Subscriptions', category_source='USER',
        )
        self._create_expense(
            '3600.00', 'Runway Ultra', datetime.date(2026, 11, 9),
            category='Subscriptions', category_source='USER',
        )

        # 5. Non-subscription retail MUST stay excluded from subscription_summary
        self._create_expense('4500.00', 'Amazon', datetime.date(2026, 11, 10), auto_categorise=True)
        self._create_expense('950.00', 'Swiggy', datetime.date(2026, 11, 11), auto_categorise=True)
        self._create_expense('55000.00', 'Google Store', datetime.date(2026, 11, 12), category='Shopping', category_source='USER')

        subs = subscription_summary(self.group, 2026, today=datetime.date(2026, 11, 20))
        by_name = {s['name']: s for s in subs['services']}

        self.assertNotIn('Amazon', by_name)
        self.assertNotIn('Swiggy', by_name)
        self.assertNotIn('Google Store', by_name)

        # Google Gemini upgrade check
        gem = by_name['Google Gemini']
        self.assertEqual(gem['total'], Decimal('7800.00'))
        self.assertEqual(gem['latest_amount'], Decimal('6000.00'))
        self.assertEqual(gem['previous_amount'], Decimal('1800.00'))
        self.assertEqual(gem['price_delta'], Decimal('4200.00'))
        self.assertEqual(gem['change_direction'], 'up')
        self.assertTrue(gem['has_price_change'])
        self.assertEqual(len(gem['tier_runs']), 2)
        self.assertEqual(gem['tier_runs'][0]['amount'], Decimal('1800.00'))
        self.assertEqual(gem['tier_runs'][1]['amount'], Decimal('6000.00'))

        # Claude downgrade check
        claude = by_name['Claude']
        self.assertEqual(claude['latest_amount'], Decimal('1800.00'))
        self.assertEqual(claude['previous_amount'], Decimal('6000.00'))
        self.assertEqual(claude['price_delta'], Decimal('-4200.00'))
        self.assertEqual(claude['change_direction'], 'down')
        self.assertTrue(claude['has_price_change'])

        # Netflix GST jitter suppressed
        netflix = by_name['Netflix']
        self.assertFalse(netflix['has_price_change'])
        self.assertEqual(netflix['change_direction'], '')

        # Custom SaaS tier-suffix merge check
        self.assertIn('Runway', by_name)
        self.assertEqual(by_name['Runway']['total'], Decimal('4800.00'))
        self.assertEqual(by_name['Runway']['latest_amount'], Decimal('3600.00'))
        self.assertEqual(by_name['Runway']['previous_amount'], Decimal('1200.00'))
        self.assertTrue(by_name['Runway']['has_price_change'])

        self.assertEqual(subs['price_changed_count'], 3)

        # Verify rendered views: /expenses/subscriptions/ AND /expenses/year/
        self.client.force_login(self.user)
        resp_subs = self.client.get(reverse('expenses_subscriptions') + '?fy=2026')
        self.assertEqual(resp_subs.status_code, 200)
        self.assertContains(resp_subs, 'Google Gemini')
        self.assertContains(resp_subs, '₹1,800')
        self.assertContains(resp_subs, '₹6,000')
        self.assertContains(resp_subs, 'Upgraded')
        self.assertContains(resp_subs, 'Lower tier')
        self.assertContains(resp_subs, 'was ₹1,800')
        self.assertContains(resp_subs, '3 plan changes')

        resp_year = self.client.get(reverse('expenses_year') + '?fy=2026')
        self.assertEqual(resp_year.status_code, 200)
        self.assertContains(resp_year, 'Google Gemini')
        self.assertContains(resp_year, '₹1,800')
        self.assertContains(resp_year, '₹6,000')
        self.assertContains(resp_year, 'was ₹1,800')
        self.assertContains(resp_year, '3 plan changes')

    def test_mid_month_prorated_upgrade_sums_month_total(self):
        # Oct: ₹1,800; Nov: ₹1,800 base + ₹4,200 prorated mid-month upgrade = ₹6,000 total
        self._create_expense('1800.00', 'Google Gemini', datetime.date(2026, 10, 5), auto_categorise=True)
        self._create_expense('1800.00', 'Google Gemini', datetime.date(2026, 11, 5), auto_categorise=True)
        self._create_expense('4200.00', 'Google Gemini', datetime.date(2026, 11, 18), auto_categorise=True)

        subs = subscription_summary(self.group, 2026, today=datetime.date(2026, 11, 25))
        gem = next(s for s in subs['services'] if s['name'] == 'Google Gemini')
        self.assertEqual(gem['latest_amount'], Decimal('6000.00'))
        self.assertEqual(gem['previous_amount'], Decimal('1800.00'))
        self.assertEqual(gem['change_direction'], 'up')
        by_mo = {(mv['year'], mv['month']): mv for mv in gem['months_data']}
        self.assertEqual(by_mo[(2026, 11)]['amount'], Decimal('6000.00'))
        self.assertEqual(by_mo[(2026, 11)]['charge_count'], 2)

    def test_inr_compact_preserves_subscription_precision(self):
        self.assertEqual(inr_compact(Decimal('529')), '₹529')
        self.assertEqual(inr_compact(Decimal('1800')), '₹1,800')
        self.assertEqual(inr_compact(Decimal('1950')), '₹1,950')
        self.assertEqual(inr_compact(Decimal('6000')), '₹6,000')
        self.assertEqual(inr_compact(Decimal('12500')), '₹12.5K')
        self.assertEqual(inr_compact(Decimal('20000')), '₹20K')
        self.assertEqual(inr_compact(Decimal('150000')), '₹1.5L')
        self.assertEqual(inr_compact(Decimal('-1800')), '−₹1,800')

    def test_canva_and_slack_whole_word_guards(self):
        # Positive matches: genuine Canva and Slack subscriptions
        for raw, exp_disp, exp_key in (
            ('Canva Pro', 'Canva', 'CANVA'),
            ('CANVA* 04123-4567', 'Canva', 'CANVA'),
            ('Slack Workspace', 'Slack', 'SLACK'),
            ('SLACK.COM', 'Slack', 'SLACK'),
        ):
            disp, key = parsing.normalize_merchant(raw)
            self.assertEqual((disp, key), (exp_disp, exp_key), raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), 'Subscriptions', raw)

        # Negative matches: prefix collisions must NEVER hijack Canvas/Slacks retail
        for raw, expected_cat in (
            ('Canvas Cafe', 'Eating Out'),
            ('Canvas Shoes', None),
            ('Canvas Laugh Club', None),
            ('Slacks Store', 'Shopping'),
        ):
            disp, key = parsing.normalize_merchant(raw)
            self.assertNotIn(key, ('CANVA', 'SLACK'), raw)
            self.assertEqual(parsing.brand_category(key, f'{disp} {raw}'), expected_cat, raw)

        # _resolve_subscription_service must also respect whole-word guard for CANVA & SLACK
        canvas_exp = self._create_expense(
            '450.00', 'Canvas Cafe', datetime.date(2026, 11, 5),
            category='Subscriptions', category_source='USER',
        )
        svc_name, _ = _resolve_subscription_service(canvas_exp)
        self.assertNotEqual(svc_name, 'Canva')

    def test_manual_subscription_gemini_never_hijacks_indian_retail(self):
        sub = ManualSubscription.objects.create(
            group=self.group,
            name='Google Gemini',
            amount=Decimal('1800.00'),
            category=self.cats['Subscriptions'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            match_keyword='gemini',
            billing_day=5,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )

        # End-to-end build_expense() runs match_expense_to_subscription() BEFORE categorise_expense()
        retail_txns = [
            ('Gemini Hospital', Decimal('1800.00'), 'Bills & Utilities', 'hosp-1800'),
            ('Gemini Hospital', Decimal('6000.00'), 'Bills & Utilities', 'hosp-6000'),
            ('Gemini Supermarket', Decimal('2400.00'), 'Groceries', 'mart-2400'),
            ('Gemini Bakery', Decimal('800.00'), 'Eating Out', 'bake-800'),
            ('Gemini Communications', Decimal('1800.00'), None, 'comm-1800'),
        ]
        created_retail = []
        for idx, (raw_merchant, amt, expected_cat, mid) in enumerate(retail_txns, start=1):
            disp, key = parsing.normalize_merchant(raw_merchant)
            parsed = parsing.ParsedTransaction(
                amount=amt,
                direction='DEBIT',
                txn_date=datetime.date(2026, 11, idx),
                merchant=disp,
                merchant_raw=raw_merchant,
                merchant_key=key,
                channel='UPI',
                instrument='BANK_ACCOUNT',
            )
            exp, created = build_expense(
                self.group, parsed, source='EMAIL', member=self.user,
                message_id=mid, dedupe_key=f'gm:{mid}', cats=self.cats,
            )
            self.assertTrue(created)
            self.assertIsNone(exp.manual_subscription, f'{raw_merchant} ({amt}) must not auto-link to Google Gemini')
            if expected_cat is None:
                self.assertIsNone(exp.category, raw_merchant)
            else:
                self.assertIsNotNone(exp.category, raw_merchant)
                self.assertEqual(exp.category.name, expected_cat, raw_merchant)
            created_retail.append(exp)

        # None of these Indian retail expenses should appear as link candidates for Google Gemini
        cands = find_link_candidates(sub, 2026, 11)
        for exp in created_retail:
            self.assertNotIn(exp, cands, f'{exp.merchant} must not be suggested as a link candidate for Google Gemini')

    def test_recurring_hints_manual_subscription_word_boundary_guard(self):
        ManualSubscription.objects.create(
            group=self.group, name='Jio', amount=Decimal('599.00'),
            category=self.cats['Subscriptions'], payment_mode='ONLINE',
            match_keyword='jio', start_date=datetime.date(2026, 10, 1), created_by=self.user,
        )
        ManualSubscription.objects.create(
            group=self.group, name='Google One', amount=Decimal('650.00'),
            category=self.cats['Subscriptions'], payment_mode='ONLINE',
            match_keyword='one', start_date=datetime.date(2026, 10, 1), created_by=self.user,
        )
        ManualSubscription.objects.create(
            group=self.group, name='Google Gemini', amount=Decimal('1800.00'),
            category=self.cats['Subscriptions'], payment_mode='ONLINE',
            match_keyword='gemini', start_date=datetime.date(2026, 10, 1), created_by=self.user,
        )
        ManualSubscription.objects.create(
            group=self.group, name='Suno', amount=Decimal('800.00'),
            category=self.cats['Subscriptions'], payment_mode='ONLINE',
            match_keyword='suno', start_date=datetime.date(2026, 10, 1), created_by=self.user,
        )

        ajio = self._create_expense('1499.00', 'Ajio', datetime.date(2026, 11, 2))
        phonepe = self._create_expense('499.00', 'PhonePe Store', datetime.date(2026, 11, 3))
        vodafone = self._create_expense('599.00', 'Vodafone Store', datetime.date(2026, 11, 4))
        gem_comm = self._create_expense('1800.00', 'Gemini Communications', datetime.date(2026, 11, 5))
        suno = self._create_expense('2400.00', 'Suno Studio', datetime.date(2026, 11, 6))

        hints = _recurring_hints(
            self.group, [ajio, phonepe, vodafone, gem_comm, suno], frozenset({'', 'UNKNOWN'}),
        )
        self.assertNotIn(ajio.pk, hints)
        self.assertNotIn(phonepe.pk, hints)
        self.assertNotIn(vodafone.pk, hints)
        self.assertNotIn(gem_comm.pk, hints)
        self.assertIn(suno.pk, hints)
        self.assertIn("matches household subscription 'Suno'", hints[suno.pk])

    def test_rbac_hides_investments_subscriptions_for_account_holder(self):
        ManualSubscription.objects.create(
            group=self.group,
            name='Secret SIP Plan',
            amount=Decimal('25000.00'),
            category=self.cats['Investments'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )
        self._create_expense('1800.00', 'Google Gemini', datetime.date(2026, 10, 5), auto_categorise=True)

        self.client.force_login(self.spouse)
        resp = self.client.get(reverse('expenses_subscriptions') + '?fy=2026')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Google Gemini')
        self.assertNotContains(resp, 'Secret SIP Plan')

    def test_strip_tier_suffix_linear_time_and_correctness(self):
        # Legitimate tier-suffix stripping (single, chained, two-word add-on/top-up, amounts, separators)
        cases = [
            ('Acme Pro', 'Acme'),
            ('Acme Ultra', 'Acme'),
            ('Acme Pro Monthly ₹1,800.00', 'Acme'),
            ('Acme Plan Renewal 1800', 'Acme'),
            ('Acme Add On', 'Acme'),
            ('Acme Add-On', 'Acme'),
            ('Acme Addon', 'Acme'),
            ('Acme Top Up', 'Acme'),
            ('Acme Top-Up', 'Acme'),
            ('Acme Topup', 'Acme'),
            ('Acme Sub Add On Pro ₹1,800', 'Acme'),
            ('Acme - Pro', 'Acme'),
            ('Acme: Monthly Membership', 'Acme'),
            ('Acme  Cloud  Plus', 'Acme  Cloud'),
            # Guards: keep single-word tier names, too-short base names, and non-tier suffixes intact
            ('Pro', 'Pro'),
            ('Add On', 'Add On'),
            ('A Pro', 'A Pro'),
            ('Acme Studio', 'Acme Studio'),
            ('', ''),
        ]
        for raw, expected in cases:
            self.assertEqual(_strip_tier_suffix(raw), expected, raw)

        # ReDoS timing regression (CodeQL py/redos alert #28 + polynomial backtracking guards)
        adversarial_inputs = [
            ' ' + 'addon' * 5000 + '!',
            ' ' + 'addon ' * 5000 + '!',
            ' ' + 'topup ' * 5000 + '!',
            ' pro' * 5000 + '!',
            'Acme ' + 'addon ' * 5000,
            'Acme ' + 'add on ' * 5000 + '!',
        ]
        for payload in adversarial_inputs:
            t0 = time.perf_counter()
            result = _strip_tier_suffix(payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 50.0, f'_strip_tier_suffix took {elapsed_ms:.1f}ms on {payload[:40]!r}')
            if payload.startswith('Acme ') and not payload.endswith('!'):
                self.assertEqual(result, 'Acme')

    def test_expenses_regexes_linear_on_adversarial_inputs(self):
        from . import categories as exp_categories

        cases = [
            ('parsing._EMAIL_ADDR_RE', parsing._EMAIL_ADDR_RE, 'a.' * 5000 + '!'),
            ('parsing._MASKED_VPA_RE', parsing._MASKED_VPA_RE, 'x' * 5000 + '!'),
            ('parsing._DIRECT_CC_VPA_RE (x)', parsing._DIRECT_CC_VPA_RE, 'x' * 5000 + '!'),
            ('parsing._DIRECT_CC_VPA_RE (-ccpay.)', parsing._DIRECT_CC_VPA_RE, '-ccpay.' * 2000 + '!'),
            ('parsing._MERCHANT_UPI_VPA_RE (x)', parsing._MERCHANT_UPI_VPA_RE, 'x' * 5000 + '!'),
            ('parsing._MERCHANT_UPI_VPA_RE (-rzp)', parsing._MERCHANT_UPI_VPA_RE, '-rzp' * 2000 + '!'),
            ('parsing._TRAILING_REWARD_PTS', parsing._TRAILING_REWARD_PTS, ' ' * 5000 + '!'),
            ('categories._REFUND_CREDIT_RE', exp_categories._REFUND_CREDIT_RE, 'refund ' * 2000 + '!'),
            ('categories._REFUND_WITH_REWARD_RE', exp_categories._REFUND_WITH_REWARD_RE, 'cash-' * 2000 + '!'),
        ]
        for label, pat, payload in cases:
            t0 = time.perf_counter()
            pat.search(payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 50.0, f'{label} took {elapsed_ms:.1f}ms')


class SubscriptionReconcilePartialAndAITests(TestCase):
    """Tests for cash-placeholder settlement, partial payments, edit-modal linking, and AI tracking."""

    def setUp(self):
        patcher = mock.patch('expenses.ai.ai_available', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.group = AccountGroup.objects.create(name='Subs Partial Household')
        self.group.config.feature_expenses = True
        self.group.config.save()

        self.user = User.objects.create_user(
            username='sub_partial_owner',
            password='pw-123456',
            user_type='PRIMARY',
            group=self.group,
            email='sub_partial_owner@example.com',
            first_name='Aarav',
        )
        invalidate_caches()
        self.cats = categories_by_name(self.group)

    def test_online_upi_supersedes_logged_cash_placeholder_with_vpa_prefix(self):
        """Logging ₹750 cash for Car Cleaning then paying ₹750 via UPI · gar4@ibl replaces cash (zero double-count)."""
        from .subscriptions import log_manual_subscription_expense, subscription_month_progress

        car_sub = ManualSubscription.objects.create(
            group=self.group,
            name='Car Cleaning',
            amount=Decimal('750.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            match_keyword='VPA gar4@ibl',
            billing_day=1,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )
        cash_exp, created = log_manual_subscription_expense(car_sub, self.user, 2027, 1)
        self.assertTrue(created)
        self.assertEqual(cash_exp.dedupe_key, f'msub:{car_sub.pk}:2027-01')

        # Real UPI debit arrives (even when raw text omits 'VPA' prefix)
        parsed = parsing.ParsedTransaction(
            amount=Decimal('750.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 1),
            merchant='UPI · gar4@ibl',
            merchant_raw='*********gar4@ibl',
            merchant_key='GAR4IBL',
            channel='UPI',
            instrument='BANK_ACCOUNT',
        )
        upi_exp, created = build_expense(
            self.group, parsed, source='EMAIL', member=self.user,
            message_id='gar4-jan-2027', dedupe_key='gm:gar4-jan-2027',
        )
        self.assertTrue(created)
        self.assertEqual(upi_exp.manual_subscription_id, car_sub.pk)
        self.assertEqual(upi_exp.category, self.cats['Househelp'])
        self.assertEqual(upi_exp.review_reason, '')
        # Manual cash placeholder was automatically removed — only 1 expense exists!
        self.assertFalse(Expense.objects.filter(pk=cash_exp.pk).exists())
        prog = subscription_month_progress(car_sub, 2027, 1)
        self.assertEqual((prog['status'], prog['paid_total'], prog['remaining']), ('ONLINE', Decimal('750.00'), Decimal('0.00')))

    def test_cash_placeholder_without_keyword_surfaces_replacement_and_edit_modal_link(self):
        """Even without a saved keyword, pending + triage suggest replacing manual cash with matching UPI."""
        from .subscriptions import (
            log_manual_subscription_expense,
            pending_subscriptions_for_month,
            suggest_subscriptions_for_expenses,
        )

        car_sub = ManualSubscription.objects.create(
            group=self.group,
            name='Car Cleaning',
            amount=Decimal('750.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            billing_day=1,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )
        cash_exp, _ = log_manual_subscription_expense(car_sub, self.user, 2027, 1)
        upi_exp = Expense.objects.create(
            group=self.group,
            amount=Decimal('750.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 1),
            merchant='UPI · gar4@ibl',
            merchant_raw='VPA *********gar4@ibl',
            merchant_key='GAR4IBL',
            channel='UPI',
            source='EMAIL',
            review_reason='UPI_AMBIGUOUS',
        )

        pending = pending_subscriptions_for_month(self.group, 2027, 1)
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]['has_online_replacement'])
        self.assertIn(upi_exp, pending[0]['candidates'])

        suggestions = suggest_subscriptions_for_expenses(self.group, [upi_exp])
        self.assertIn(upi_exp.pk, suggestions)
        self.assertTrue(suggestions[upi_exp.pk]['replaces_manual'])
        self.assertEqual(suggestions[upi_exp.pk]['sub'].pk, car_sub.pk)

        # User edits the UPI expense in the modal to link it to Car Cleaning + learn keyword
        self.client.force_login(self.user)
        resp = self.client.post(reverse('expense_edit', args=[upi_exp.pk]), {
            'amount': '750.00',
            'direction': 'DEBIT',
            'txn_date': '2027-01-01',
            'merchant': 'UPI · gar4@ibl',
            'category': '',
            'manual_subscription': str(car_sub.pk),
            'learn_sub_keyword': '1',
            'adjust_sub_placeholder': '1',
        })
        self.assertEqual(resp.status_code, 302)
        upi_exp.refresh_from_db()
        car_sub.refresh_from_db()
        self.assertEqual(upi_exp.manual_subscription_id, car_sub.pk)
        self.assertEqual(upi_exp.category, self.cats['Househelp'])
        self.assertEqual(upi_exp.review_reason, '')
        self.assertEqual(car_sub.match_keyword, 'gar4@ibl')
        self.assertFalse(Expense.objects.filter(pk=cash_exp.pk).exists())

    def test_partial_maid_payment_tracking_remaining_log_and_cash_adjustment(self):
        """Partial ₹500 UPI for ₹3,000 Maid tracks progress, adjusts manual cash, and settles remaining ₹2,500."""
        from .subscriptions import (
            link_expense_to_subscription,
            log_manual_subscription_expense,
            pending_subscriptions_for_month,
            subscription_month_progress,
        )

        maid_sub = ManualSubscription.objects.create(
            group=self.group,
            name='Maid',
            amount=Decimal('3000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            billing_day=1,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )
        # 1. Partial ₹500 UPI payment linked to Maid
        partial_upi = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 1),
            merchant='UPI · ps..@ybl',
            merchant_raw='VPA *ps..@ybl',
            merchant_key='PSYBL',
            category=self.cats['Groceries'],
            category_source='USER',
            channel='UPI',
            source='EMAIL',
        )
        self.client.force_login(self.user)
        resp = self.client.post(reverse('expenses_subscription_link', args=[maid_sub.pk]), {
            'expense_id': str(partial_upi.pk),
            'learn_keyword': '1',
        })
        self.assertEqual(resp.status_code, 302)
        partial_upi.refresh_from_db()
        maid_sub.refresh_from_db()
        self.assertEqual(partial_upi.manual_subscription_id, maid_sub.pk)
        self.assertEqual(partial_upi.category, self.cats['Househelp'])
        self.assertEqual(maid_sub.match_keyword, 'ps..@ybl')
        # Partial UPI keeps payment_mode as CASH (doesn't clobber a mostly-cash bill)
        self.assertEqual(maid_sub.payment_mode, 'CASH')

        prog = subscription_month_progress(maid_sub, 2027, 1)
        self.assertEqual(prog['status'], 'PARTIAL')
        self.assertEqual(prog['paid_total'], Decimal('500.00'))
        self.assertEqual(prog['remaining'], Decimal('2500.00'))
        self.assertEqual(prog['progress_pct'], 16)

        # Still appears in pending_subscriptions_for_month with remaining balance
        pending = pending_subscriptions_for_month(self.group, 2027, 1)
        self.assertEqual(len(pending), 1)
        self.assertEqual((pending[0]['status'], pending[0]['remaining']), ('PARTIAL', Decimal('2500.00')))

        # subscription_summary does NOT misclassify in-progress partial month as a plan downgrade
        subs_data = subscription_summary(self.group, 2026, today=datetime.date(2027, 1, 5))
        maid_row = next(s for s in subs_data['manual_subscriptions'] if s.pk == maid_sub.pk)
        self.assertEqual(maid_row.current_month_status, 'PARTIAL')
        self.assertEqual(maid_row.current_month_paid, Decimal('500.00'))
        self.assertEqual(maid_row.current_month_remaining, Decimal('2500.00'))
        self.assertFalse(maid_row.has_amount_change)

        # 2. Clicking "Log Remaining" settles the exact ₹2,500 balance cleanly (total ₹3,000, status MIXED)
        resp_bal = self.client.post(reverse('expenses_subscription_log', args=[maid_sub.pk]), {'m': '2027-01'})
        self.assertEqual(resp_bal.status_code, 302)
        prog_settled = subscription_month_progress(maid_sub, 2027, 1)
        self.assertEqual(prog_settled['status'], 'MIXED')
        self.assertEqual(prog_settled['paid_total'], Decimal('3000.00'))
        self.assertEqual(prog_settled['remaining'], Decimal('0.00'))
        self.assertEqual(prog_settled['payment_count'], 2)

        # 3. Unlink works cleanly without deleting the transaction
        resp_unlink = self.client.post(reverse('expense_unlink_subscription', args=[partial_upi.pk]))
        self.assertEqual(resp_unlink.status_code, 302)
        partial_upi.refresh_from_db()
        self.assertIsNone(partial_upi.manual_subscription_id)

        # 4. In Feb 2027: user logs ₹3,000 manual cash placeholder first, then pays ₹500 partial UPI -> cash adjusts to ₹2,500
        feb_cash, _ = log_manual_subscription_expense(maid_sub, self.user, 2027, 2)
        self.assertEqual(feb_cash.amount, Decimal('3000.00'))
        feb_upi = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 2, 3),
            merchant='UPI · ps..@ybl',
            merchant_raw='VPA *ps..@ybl',
            merchant_key='PSYBL',
            channel='UPI',
            source='EMAIL',
        )
        link_expense_to_subscription(maid_sub, feb_upi, adjust_placeholder=True)
        feb_cash.refresh_from_db()
        self.assertEqual(feb_cash.amount, Decimal('2500.00'))
        prog_feb = subscription_month_progress(maid_sub, 2027, 2)
        self.assertEqual((prog_feb['status'], prog_feb['paid_total']), ('MIXED', Decimal('3000.00')))

        # 5. In Mar 2027: custom partial cash payment via POST amount=500, followed by auto-matched ₹2,500 UPI balance
        resp_custom = self.client.post(reverse('expenses_subscription_log', args=[maid_sub.pk]), {
            'm': '2027-03',
            'amount': '500',
            'txn_date': '2027-03-01',
            'notes': 'Advance cash',
        })
        self.assertEqual(resp_custom.status_code, 302)
        prog_mar_1 = subscription_month_progress(maid_sub, 2027, 3)
        self.assertEqual((prog_mar_1['status'], prog_mar_1['paid_total']), ('PARTIAL', Decimal('500.00')))

        mar_upi_parsed = parsing.ParsedTransaction(
            amount=Decimal('2500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 3, 10),
            merchant='UPI · ps..@ybl',
            merchant_raw='VPA *ps..@ybl',
            merchant_key='PSYBL',
            channel='UPI',
            instrument='BANK_ACCOUNT',
        )
        mar_upi, _ = build_expense(
            self.group, mar_upi_parsed, source='EMAIL', member=self.user,
            message_id='maid-mar-bal', dedupe_key='gm:maid-mar-bal',
        )
        self.assertEqual(mar_upi.manual_subscription_id, maid_sub.pk)
        prog_mar_2 = subscription_month_progress(maid_sub, 2027, 3)
        self.assertEqual((prog_mar_2['status'], prog_mar_2['paid_total']), ('MIXED', Decimal('3000.00')))

    def test_ai_intelligent_partial_subscription_tracking_and_guardrails(self):
        """AI links partial UPI with notes to Maid, adjusts cash placeholder, and never hijacks retail or cross-tenant."""
        from .ai.runner import categorise
        from .ai.schemas import CategoryBatch, CategoryChoice
        from .subscriptions import _VPA_PREFIX_RE, log_manual_subscription_expense

        maid_sub = ManualSubscription.objects.create(
            group=self.group,
            name='Maid',
            amount=Decimal('3000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            billing_day=1,
            start_date=datetime.date(2026, 10, 1),
            created_by=self.user,
        )
        other_group = AccountGroup.objects.create(name='Other AI Household')
        foreign_sub = ManualSubscription.objects.create(
            group=other_group,
            name='Foreign Maid',
            amount=Decimal('3000.00'),
            frequency='MONTHLY',
            billing_day=1,
            start_date=datetime.date(2026, 10, 1),
        )

        # Pre-existing ₹3,000 manual cash placeholder for Jan 2027
        jan_cash, _ = log_manual_subscription_expense(maid_sub, self.user, 2027, 1)

        # Opaque UPI with user note 'paid 500 partially for maid' should be evaluated by AI (not stuck in UPI_AMBIGUOUS)
        noted_upi = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='UPI · ps..@ybl',
            merchant_raw='VPA *ps..@ybl',
            merchant_key='PSYBL',
            notes='paid 500 partially for maid',
            channel='UPI',
            source='EMAIL',
        )
        # Retail Blinkit order + foreign-sub hijack attempt must be ignored by subscription guardrails
        blinkit_exp = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Blinkit',
            merchant_raw='BLINK COMMERCE',
            merchant_key='BLINKIT',
            channel='UPI',
            source='EMAIL',
        )
        foreign_attempt = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Local Service',
            merchant_raw='LOCAL SERVICE',
            merchant_key='LOCALSERVICE',
            channel='CARD',
            source='EMAIL',
        )

        hints = _recurring_hints(self.group, [noted_upi], frozenset({'', 'UNKNOWN'}))
        self.assertIn(noted_upi.pk, hints)
        self.assertIn(f'#{maid_sub.pk}', hints[noted_upi.pk])

        fake_batch = CategoryBatch(results=[
            CategoryChoice(
                id=noted_upi.pk, category='Househelp', confidence=0.92,
                needs_review=False, subscription_id=maid_sub.pk, is_partial_payment=True,
            ),
            CategoryChoice(
                id=blinkit_exp.pk, category='Groceries', confidence=0.95,
                needs_review=False, subscription_id=maid_sub.pk, is_partial_payment=True,
            ),
            CategoryChoice(
                id=foreign_attempt.pk, category='Househelp', confidence=0.90,
                needs_review=False, subscription_id=foreign_sub.pk, is_partial_payment=True,
            ),
        ])

        with (
            mock.patch('expenses.ai.ai_available', return_value=True),
            mock.patch('expenses.ai.runner.ai_available', return_value=True),
            mock.patch('expenses.ai.runner._generate', return_value=fake_batch),
            mock.patch('expenses.ai.categorise', side_effect=categorise),
        ):
            updated = categorise_expenses_with_ai(self.group, [noted_upi, blinkit_exp, foreign_attempt])

        self.assertEqual(updated, 3)
        noted_upi.refresh_from_db()
        blinkit_exp.refresh_from_db()
        foreign_attempt.refresh_from_db()
        jan_cash.refresh_from_db()

        self.assertEqual(noted_upi.manual_subscription_id, maid_sub.pk)
        self.assertEqual(noted_upi.category, self.cats['Househelp'])
        self.assertEqual(jan_cash.amount, Decimal('2500.00'))
        self.assertIsNone(blinkit_exp.manual_subscription_id)
        self.assertIsNone(foreign_attempt.manual_subscription_id)

        # Verify _VPA_PREFIX_RE is strictly linear O(N)
        t0 = time.perf_counter()
        _VPA_PREFIX_RE.sub('', 'vpa' + ' ' * 10000 + 'user@ybl')
        self.assertLess((time.perf_counter() - t0) * 1000, 50.0)

