"""Tests for Expenses merchant/platform filtering, category sub-breakdowns, and privacy isolation."""
from __future__ import annotations

import datetime
from decimal import Decimal
from html.parser import HTMLParser
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from tracker.models import AccountGroup, User

from .categories import LearnResult, categories_by_name, ensure_default_categories
from .models import Expense, PaymentSource
from .services import fy_summary, merchant_period_breakdown, month_summary


class _NestedAnchorDetector(HTMLParser):
    """Verify rendered HTML contains zero invalid nested <a> elements."""

    def __init__(self) -> None:
        super().__init__()
        self._a_depth = 0
        self.nested_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == 'a':
            if self._a_depth > 0:
                self.nested_count += 1
            self._a_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == 'a' and self._a_depth > 0:
            self._a_depth -= 1


class MerchantFilterAndBreakdownTests(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name='Merchant Filter Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(
            username='primary_mf',
            email='primary_mf@example.com',
            password='pw',
            user_type='PRIMARY',
            group=self.group,
        )
        self.spouse = User.objects.create_user(
            username='spouse_mf',
            email='spouse_mf@example.com',
            password='pw',
            user_type='ACCOUNT_HOLDER',
            group=self.group,
        )
        ensure_default_categories(self.group)
        self.cats = categories_by_name(self.group)
        self.card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8811', owner=self.user,
        )
        self.client.force_login(self.user)

    def _add(
        self,
        amount: str,
        merchant: str,
        merchant_key: str,
        txn_date: datetime.date,
        category_name: str | None = None,
        **kwargs,
    ) -> Expense:
        return Expense.objects.create(
            group=kwargs.pop('group', self.group),
            amount=Decimal(amount),
            merchant=merchant,
            merchant_key=merchant_key,
            txn_date=txn_date,
            category=self.cats.get(category_name) if category_name else None,
            payment_source=kwargs.pop('payment_source', self.card),
            source=kwargs.pop('source', 'EMAIL'),
            **kwargs,
        )

    def test_month_summary_aggregates_top_merchants_and_per_category_sub_merchants(self):
        # 5 distinct grocery platforms -> top_merchants caps at top 4 by net spend
        self._add('2500.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 2), 'Groceries')
        self._add('1700.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 8), 'Groceries')
        self._add('3100.00', 'Blinkit', 'BLINKIT', datetime.date(2026, 12, 5), 'Groceries')
        self._add('900.00', 'BigBasket', 'BIGBASKET', datetime.date(2026, 12, 9), 'Groceries')
        self._add('600.00', 'DMart', 'DMART', datetime.date(2026, 12, 11), 'Groceries')
        self._add('300.00', 'JioMart', 'JIOMART', datetime.date(2026, 12, 12), 'Groceries')

        # Shopping with partial refund & full refund -> strictly net totals
        self._add('12500.00', 'Amazon', 'AMAZON', datetime.date(2026, 12, 4), 'Shopping')
        self._add(
            '1000.00', 'Amazon', 'AMAZON', datetime.date(2026, 12, 6), 'Shopping',
            refunded_amount=Decimal('400.00'), refund_date=datetime.date(2026, 12, 7),
        )
        self._add('1800.00', 'Meesho', 'MEESHO', datetime.date(2026, 12, 10), 'Shopping')
        self._add(
            '1000.00', 'Meesho', 'MEESHO', datetime.date(2026, 12, 11), 'Shopping',
            refunded_amount=Decimal('1000.00'), refund_date=datetime.date(2026, 12, 13),
        )

        summary = month_summary(self.group, 2026, 12, today=datetime.date(2026, 12, 28))

        # Overall top merchants ordered by net spend descending
        top_keys = [(m['merchant_key'], m['total']) for m in summary['merchants'][:4]]
        self.assertEqual(
            top_keys,
            [
                ('AMAZON', Decimal('13100.00')),
                ('ZEPTO', Decimal('4200.00')),
                ('BLINKIT', Decimal('3100.00')),
                ('MEESHO', Decimal('1800.00')),
            ],
        )
        for m in summary['merchants']:
            self.assertTrue(m['icon'])
            self.assertGreater(m['count'], 0)

        # Groceries top_merchants capped at 4 in descending order
        groc = next(c for c in summary['categories'] if c['name'] == 'Groceries')
        self.assertEqual(groc['total'], Decimal('9100.00'))
        self.assertEqual(
            [(m['merchant_key'], m['total']) for m in groc['top_merchants']],
            [
                ('ZEPTO', Decimal('4200.00')),
                ('BLINKIT', Decimal('3100.00')),
                ('BIGBASKET', Decimal('900.00')),
                ('DMART', Decimal('600.00')),
            ],
        )

        # Shopping top_merchants uses net spend
        shop = next(c for c in summary['categories'] if c['name'] == 'Shopping')
        self.assertEqual(shop['total'], Decimal('14900.00'))
        self.assertEqual(
            [(m['merchant_key'], m['total']) for m in shop['top_merchants']],
            [
                ('AMAZON', Decimal('13100.00')),
                ('MEESHO', Decimal('1800.00')),
            ],
        )

        # Frequent merchant grouped by merchant_key
        self.assertIsNotNone(summary['frequent'])
        self.assertIn(summary['frequent']['merchant_key'], ('AMAZON', 'ZEPTO', 'MEESHO'))

    def test_merchant_filter_cross_category_visibility_and_summary_strip(self):
        # 2 Zepto orders in Groceries + 1 user-moved to Kids + 1 credit refund
        self._add('1800.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 3), 'Groceries')
        self._add('1400.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 10), 'Groceries')
        self._add(
            '850.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 15), 'Kids',
            category_source='USER',
        )
        self._add(
            '250.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 16), 'Refunds',
            direction='CREDIT',
        )
        # Unrelated merchant in same month
        self._add('1200.00', 'Blinkit', 'BLINKIT', datetime.date(2026, 12, 5), 'Groceries')

        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp = self.client.get(reverse('expenses_home') + '?m=2026-12&merchant=zepto')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['f_merchant'], 'ZEPTO')
        self.assertTrue(resp.context['is_filtered'])
        # ALL 4 Zepto transactions appear regardless of category (Groceries + Kids + Refunds)
        self.assertEqual(resp.context['row_count'], 4)

        ms = resp.context['merchant_summary']
        self.assertEqual(ms['merchant_key'], 'ZEPTO')
        self.assertEqual(ms['label'], 'Zepto')
        self.assertEqual(ms['gross_total'], Decimal('4050.00'))
        self.assertEqual(ms['refunded_total'], Decimal('250.00'))
        self.assertEqual(ms['net_total'], Decimal('3800.00'))
        self.assertEqual(ms['order_count'], 3)
        self.assertEqual(ms['total_txn_count'], 4)
        self.assertEqual(
            [(c['name'], c['total'], c['count']) for c in ms['categories']],
            [
                ('Groceries', Decimal('3200.00'), 2),
                ('Kids', Decimal('850.00'), 1),
            ],
        )

        html = resp.content.decode('utf-8')
        self.assertIn('id="expMerchantSummaryStrip"', html)
        self.assertIn('Zepto · December 2026', html)
        self.assertIn('₹3,800', html)
        self.assertIn('across 3 orders', html)
        self.assertIn('Groceries', html)
        self.assertIn('Kids', html)
        # Month navigation and forms preserve active merchant
        self.assertIn('?m=2026-11&merchant=ZEPTO', html)
        self.assertIn('<input type="hidden" name="merchant" value="ZEPTO">', html)

        # Drilling into Kids slice inside active merchant strip narrows rows while preserving full strip breakdown
        kids_id = self.cats['Kids'].pk
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp_kids = self.client.get(reverse('expenses_home') + f'?m=2026-12&merchant=ZEPTO&cat={kids_id}')
        self.assertEqual(resp_kids.status_code, 200)
        self.assertEqual(resp_kids.context['row_count'], 1)
        self.assertEqual(resp_kids.context['filtered_spend_total'], Decimal('850.00'))
        self.assertEqual(resp_kids.context['merchant_summary']['order_count'], 3)
        self.assertEqual(len(resp_kids.context['merchant_summary']['categories']), 2)

    def test_merchant_filter_custom_date_range_and_category_filtered_subtotal(self):
        self._add('900.00', 'Blinkit', 'BLINKIT', datetime.date(2026, 11, 20), 'Groceries')
        self._add('1100.00', 'Blinkit', 'BLINKIT', datetime.date(2026, 12, 5), 'Groceries')
        self._add('700.00', 'Blinkit', 'BLINKIT', datetime.date(2026, 12, 25), 'Groceries')  # outside range
        self._add('500.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 2), 'Groceries')

        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp = self.client.get(reverse('expenses_home') + '?from=2026-11-15&to=2026-12-15&merchant=BLINKIT')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['row_count'], 2)
        self.assertEqual(resp.context['merchant_summary']['net_total'], Decimal('2000.00'))
        self.assertEqual(resp.context['merchant_summary']['order_count'], 2)

        # Non-merchant category filter displays filtered_spend_total
        groc_id = self.cats['Groceries'].pk
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp_cat = self.client.get(reverse('expenses_home') + f'?m=2026-12&cat={groc_id}')
        self.assertEqual(resp_cat.status_code, 200)
        self.assertEqual(resp_cat.context['filtered_spend_total'], Decimal('2300.00'))
        self.assertContains(resp_cat, '₹2,300')

    def test_home_and_year_render_merchant_chips_with_zero_nested_anchors(self):
        self._add('4200.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 4), 'Groceries')
        self._add('3100.00', 'Blinkit', 'BLINKIT', datetime.date(2026, 12, 6), 'Groceries')
        self._add('12500.00', 'Amazon', 'AMAZON', datetime.date(2026, 12, 8), 'Shopping')
        self._add('1800.00', 'Meesho', 'MEESHO', datetime.date(2026, 12, 9), 'Shopping')
        self._add('2400.00', 'AWS', 'AWS', datetime.date(2026, 12, 12), 'Subscriptions')

        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp_home = self.client.get(reverse('expenses_home') + '?m=2026-12')
            resp_year = self.client.get(reverse('expenses_year') + '?fy=2026')

        self.assertEqual(resp_home.status_code, 200)
        self.assertEqual(resp_year.status_code, 200)

        home_html = resp_home.content.decode('utf-8')
        year_html = resp_year.content.decode('utf-8')

        # Platform chips & Category Distribution sub-chips link to ?merchant=<KEY> without &cat=
        self.assertIn('?m=2026-12&merchant=ZEPTO', home_html)
        self.assertIn('?m=2026-12&merchant=BLINKIT', home_html)
        self.assertIn('?m=2026-12&merchant=AMAZON', home_html)
        self.assertIn('?m=2026-12&merchant=MEESHO', home_html)
        self.assertIn('exp-sub-chip', home_html)

        # Year view uses ?merchant= drill-downs & tracks AWS in subscriptions
        self.assertIn('?from=2026-04-01&to=2027-03-31&merchant=AMAZON', year_html)
        self.assertIn('?from=2026-04-01&to=2027-03-31&merchant=ZEPTO', year_html)
        fy = fy_summary(self.group, 2026, today=datetime.date(2026, 12, 28))
        sub_names = {s['name'] for s in fy['subscriptions']['services']}
        self.assertIn('AWS', sub_names)
        groc_fy = next(c for c in fy['categories'] if c['name'] == 'Groceries')
        self.assertEqual([m['merchant_key'] for m in groc_fy['top_merchants']], ['ZEPTO', 'BLINKIT'])

        # Valid HTML5: zero nested <a> tags in either view
        for label, markup in (('home.html', home_html), ('year.html', year_html)):
            parser = _NestedAnchorDetector()
            parser.feed(markup)
            self.assertEqual(parser.nested_count, 0, f'{label} contains invalid nested <a> elements')

    def test_hides_investments_strict_privacy_isolation_and_tenant_scoping(self):
        # Investments rows (must NEVER leak to ACCOUNT_HOLDER)
        self._add('50000.00', 'Zerodha', 'ZERODHA', datetime.date(2026, 12, 3), 'Investments')
        self._add('25000.00', 'Groww', 'GROWW', datetime.date(2026, 12, 5), 'Investments')
        # Mixed merchant: Shopping + Investments under same merchant_key
        self._add('4000.00', 'Amazon', 'AMAZON', datetime.date(2026, 12, 7), 'Shopping')
        self._add('15000.00', 'Amazon', 'AMAZON', datetime.date(2026, 12, 8), 'Investments')
        # Normal retail row
        self._add('2200.00', 'Zepto', 'ZEPTO', datetime.date(2026, 12, 9), 'Groceries')

        # Another household's Zepto order (must never leak cross-tenant)
        other_group = AccountGroup.objects.create(name='Other Household')
        ensure_default_categories(other_group)
        other_groc = categories_by_name(other_group)['Groceries']
        Expense.objects.create(
            group=other_group,
            amount=Decimal('9999.00'),
            merchant='Zepto',
            merchant_key='ZEPTO',
            txn_date=datetime.date(2026, 12, 10),
            category=other_groc,
        )

        # Log in as ACCOUNT_HOLDER (cannot view portfolio / Investments)
        self.client.force_login(self.spouse)

        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp_home = self.client.get(reverse('expenses_home') + '?m=2026-12')
        self.assertEqual(resp_home.status_code, 200)
        home_html = resp_home.content.decode('utf-8')
        self.assertNotIn('Zerodha', home_html)
        self.assertNotIn('ZERODHA', home_html)
        self.assertNotIn('Groww', home_html)
        self.assertNotIn('GROWW', home_html)
        self.assertNotIn('50,000', home_html)
        self.assertNotIn('9,999', home_html)
        merchant_totals = {m['merchant_key']: m['total'] for m in resp_home.context['summary']['merchants']}
        self.assertEqual(merchant_totals.get('AMAZON'), Decimal('4000.00'))
        self.assertEqual(merchant_totals.get('ZEPTO'), Decimal('2200.00'))
        self.assertNotIn('ZERODHA', merchant_totals)
        self.assertNotIn('GROWW', merchant_totals)

        # Direct URL probe ?merchant=ZERODHA must reveal ZERO rows, ₹0, and raw sanitized key only (no BrandKnowledge leak)
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp_probe = self.client.get(reverse('expenses_home') + '?m=2026-12&merchant=zerodha')
        self.assertEqual(resp_probe.status_code, 200)
        self.assertEqual(resp_probe.context['row_count'], 0)
        probe_ms = resp_probe.context['merchant_summary']
        self.assertEqual(probe_ms['net_total'], Decimal('0'))
        self.assertEqual(probe_ms['order_count'], 0)
        self.assertEqual(probe_ms['total_txn_count'], 0)
        self.assertEqual(probe_ms['categories'], [])
        self.assertEqual(probe_ms['label'], 'ZERODHA')
        self.assertNotContains(resp_probe, '50,000')
        self.assertNotContains(resp_probe, 'Investments')

        # Direct probe ?merchant=AMAZON sees ONLY the ₹4,000 Shopping order, NEVER the ₹15,000 Investments order
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp_mixed = self.client.get(reverse('expenses_home') + '?m=2026-12&merchant=AMAZON')
        self.assertEqual(resp_mixed.status_code, 200)
        self.assertEqual(resp_mixed.context['row_count'], 1)
        mixed_ms = resp_mixed.context['merchant_summary']
        self.assertEqual(mixed_ms['net_total'], Decimal('4000.00'))
        self.assertEqual(mixed_ms['order_count'], 1)
        self.assertEqual([c['name'] for c in mixed_ms['categories']], ['Shopping'])
        self.assertNotContains(resp_mixed, '15,000')

        # Year view also hides Investments completely for ACCOUNT_HOLDER
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp_yr = self.client.get(reverse('expenses_year') + '?fy=2026')
        self.assertEqual(resp_yr.status_code, 200)
        yr_html = resp_yr.content.decode('utf-8')
        self.assertNotIn('Zerodha', yr_html)
        self.assertNotIn('Groww', yr_html)
        self.assertNotIn('50,000', yr_html)

    def test_merchant_period_breakdown_empty_and_transfer_only_merchant(self):
        self._add('35000.00', 'CRED', 'CRED', datetime.date(2026, 12, 15), 'Credit Card Payment')
        period_qs = Expense.objects.filter(group=self.group, is_deleted=False, refund_of__isnull=True)

        cred_ms = merchant_period_breakdown(period_qs, 'CRED', period_total=Decimal('10000.00'))
        self.assertEqual(cred_ms['net_total'], Decimal('0'))
        self.assertEqual(cred_ms['order_count'], 0)
        self.assertEqual(cred_ms['total_txn_count'], 1)
        self.assertEqual(cred_ms['categories'], [])

        empty_ms = merchant_period_breakdown(period_qs, '   ')
        self.assertEqual(empty_ms['merchant_key'], '')
        self.assertEqual(empty_ms['total_txn_count'], 0)

    def test_absorbed_refund_not_double_counted_and_fy_sources_members_use_net_spend(self):
        # Absorbed refund (refund_of=debit) must not double-count even if caller passes unfiltered queryset
        debit = self._add(
            '1000.00', 'Meesho', 'MEESHO', datetime.date(2026, 12, 4), 'Shopping',
            refunded_amount=Decimal('400.00'), refund_date=datetime.date(2026, 12, 6),
            member=self.user,
        )
        self._add(
            '400.00', 'Meesho', 'MEESHO', datetime.date(2026, 12, 6), 'Refunds',
            direction='CREDIT', refund_of=debit, member=self.user,
        )
        unfiltered_qs = Expense.objects.filter(group=self.group, is_deleted=False)
        ms = merchant_period_breakdown(unfiltered_qs, 'MEESHO', period_total=Decimal('600.00'))
        self.assertEqual(ms['gross_total'], Decimal('1000.00'))
        self.assertEqual(ms['refunded_total'], Decimal('400.00'))
        self.assertEqual(ms['net_total'], Decimal('600.00'))
        self.assertEqual(ms['order_count'], 1)
        self.assertEqual(ms['total_txn_count'], 1)

        # Fully refunded row on another card & member must be excluded (<= 0) from fy_summary sources & members
        other_card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='ICICI Bank', last4='1122', owner=self.spouse,
        )
        self._add(
            '1500.00', 'Amazon', 'AMAZON', datetime.date(2026, 12, 10), 'Shopping',
            refunded_amount=Decimal('1500.00'), refund_date=datetime.date(2026, 12, 12),
            payment_source=other_card, member=self.spouse,
        )
        fy = fy_summary(self.group, 2026, today=datetime.date(2026, 12, 28))
        self.assertEqual([(s['name'], s['total']) for s in fy['sources']], [(self.card.display_name, Decimal('600.00'))])
        self.assertEqual([(m['id'], m['total']) for m in fy['members']], [(self.user.pk, Decimal('600.00'))])

    def test_quick_category_txn_only_feedback_and_payload_platform_flag(self):
        exp = self._add('650.00', 'Blinkit', 'BLINKIT', datetime.date(2026, 12, 14), 'Groceries')
        kids = self.cats['Kids']

        with mock.patch(
            'expenses.views.ledger.learn_category_detailed',
            return_value=LearnResult(refiled=0, rule_status='txn_only', conflict_categories=[]),
        ):
            resp_ajax = self.client.post(
                reverse('expense_quick_category', args=[exp.pk]),
                {'category': str(kids.pk)},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(resp_ajax.status_code, 200)
            body = resp_ajax.json()
            self.assertTrue(body['ok'])
            self.assertEqual(body['rule_status'], 'txn_only')

            resp_redir = self.client.post(
                reverse('expense_quick_category', args=[exp.pk]),
                {'category': str(kids.pk)},
                follow=True,
            )
            self.assertEqual(resp_redir.status_code, 200)
            self.assertContains(resp_redir, 'This order only — future orders keep default.')

        # Payload includes boolean is_multi_category_platform flag (True for Blinkit, False for non-platform merchant)
        uber = self._add('350.00', 'Uber', 'UBER', datetime.date(2026, 12, 14), 'Travel')
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            home_resp = self.client.get(reverse('expenses_home') + '?m=2026-12')
        blinkit_entry = home_resp.context['payload'][str(exp.pk)]
        uber_entry = home_resp.context['payload'][str(uber.pk)]
        self.assertTrue(blinkit_entry['is_multi_category_platform'])
        self.assertFalse(uber_entry['is_multi_category_platform'])

        # Canonical alias query (?merchant=grofers) folds to BLINKIT and matches Blinkit order
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            alias_resp = self.client.get(reverse('expenses_home') + '?m=2026-12&merchant=grofers')
        self.assertEqual(alias_resp.status_code, 200)
        self.assertEqual(alias_resp.context['f_merchant'], 'BLINKIT')
        self.assertEqual(alias_resp.context['row_count'], 1)
        self.assertEqual(alias_resp.context['merchant_summary']['label'], 'Blinkit')
