"""Comprehensive tests for Cash Park backend: schema, backfill, FIFO/targeted splits, PR #107, guards, and security."""
from __future__ import annotations

import datetime
import importlib
from decimal import Decimal
from unittest import mock

from django.apps import apps as django_apps
from django.contrib import admin as django_admin
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from tracker.models import AccountGroup, User

from . import anomaly, subscriptions as subs_svc, sync
from .analytics import fy_summary, month_summary, range_summary
from .cash_park import (
    MAX_AMOUNT,
    CashParkError,
    _q2,
    allocate_new_expenses_from_cash_park,
    annotate_feed_cash_park,
    cash_park_summary,
    close_cash_park_remainder,
    get_or_create_cash_payment_source,
    link_existing_expense_to_cash_park,
    linkable_cash_expenses,
    open_cash_park_lots,
    park_withdrawal,
    trim_cash_park_allocations_to,
    unlink_cash_park_allocation,
    unpark_withdrawal,
)
from .categories import categories_by_name
from .emails import build_summary_context
from .ingestion import build_expense
from .models import (
    CashParkAllocation,
    CategoryTemplate,
    Expense,
    GmailAccount,
    ManualSubscription,
    PaymentSource,
)
from .parsing import ParsedTransaction, parse_time


class CashParkBaseTestCase(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name='Cash Park Household')
        self.user = User.objects.create_user(
            username='cp_primary',
            email='primary@example.com',
            password='pw',
            user_type='PRIMARY',
            group=self.group,
        )
        self.holder = User.objects.create_user(
            username='cp_holder',
            email='holder@example.com',
            password='pw',
            user_type='ACCOUNT_HOLDER',
            group=self.group,
        )
        self.other_group = AccountGroup.objects.create(name='Other Household')
        self.other_user = User.objects.create_user(
            username='cp_other',
            email='other@example.com',
            password='pw',
            user_type='PRIMARY',
            group=self.other_group,
        )
        self.cats = categories_by_name(self.group)
        self.other_cats = categories_by_name(self.other_group)
        self.debit_card = PaymentSource.objects.create(
            group=self.group,
            kind='DEBIT_CARD',
            institution='HDFC Bank',
            last4='3588',
            owner=self.user,
        )
        self.gmail = GmailAccount.objects.create(
            group=self.group,
            user=self.user,
            email='alerts@example.com',
            is_active=True,
        )
        self.client = Client()
        self.client.force_login(self.user)

    def _make_atm_lot(
        self,
        amount: Decimal = Decimal('15000.00'),
        txn_date: datetime.date = datetime.date(2027, 1, 2),
        txn_time: datetime.time | None = datetime.time(19, 3, 34),
        merchant: str = 'Ramnagariya',
        source: str = 'EMAIL',
        group: AccountGroup | None = None,
    ) -> Expense:
        grp = group or self.group
        cats = self.cats if grp == self.group else self.other_cats
        return Expense.objects.create(
            group=grp,
            amount=amount,
            currency='INR',
            direction='DEBIT',
            txn_date=txn_date,
            txn_time=txn_time,
            merchant=merchant,
            merchant_key=merchant.upper().replace(' ', ''),
            category=cats['Transfers'],
            category_source='MATCH',
            category_confidence=1.0,
            payment_source=self.debit_card if grp == self.group else None,
            channel='ATM',
            source=source,
            is_cash_park=True,
            member=self.user if grp == self.group else self.other_user,
        )


class CashParkAutoParkAndFIFOTests(CashParkBaseTestCase):
    """Twin ₹15k ATM auto-park, ₹18k multi-lot FIFO span, single-count spend, and blank ATM merchant."""

    HDFC_SENDER = 'HDFC Bank InstaAlerts <alerts@hdfcbank.bank.in>'
    HDFC_SUBJECT = 'View: Account update for your HDFC Bank A/c'
    HDFC_BODY_1 = (
        'Dear Customer,\n'
        'Thank you for using your HDFC Bank Debit Card ending 3588 for ATM withdrawal for '
        'Rs 15000.00 at RAMNAGARIYA on 2027-01-02:19:03:34.\n'
        'Available balance: Rs 63475.33.'
    )
    HDFC_BODY_2 = (
        'Dear Customer,\n'
        'Thank you for using your HDFC Bank Debit Card ending 3588 for ATM withdrawal for '
        'Rs 15000.00 at RAMNAGARIYA on 2027-01-02:19:04:48.\n'
        'Available balance: Rs 48475.33.'
    )

    def test_twin_atm_auto_park_and_18k_multi_lot_fifo_span(self):
        t1 = timezone.make_aware(datetime.datetime(2027, 1, 2, 19, 3, 41))
        t2 = timezone.make_aware(datetime.datetime(2027, 1, 2, 19, 4, 55))

        kind1, w1 = sync.ingest_email(
            self.gmail, 'cp-atm-1', self.HDFC_SENDER, self.HDFC_SUBJECT, self.HDFC_BODY_1, t1,
        )
        kind2, w2 = sync.ingest_email(
            self.gmail, 'cp-atm-2', self.HDFC_SENDER, self.HDFC_SUBJECT, self.HDFC_BODY_2, t2,
        )
        self.assertEqual((kind1, kind2), ('TXN', 'TXN'))
        for w in (w1, w2):
            self.assertTrue(w.is_cash_park)
            self.assertFalse(w.is_spend)
            self.assertEqual(w.category, self.cats['Transfers'])
            self.assertEqual(w.category_source, 'MATCH')
            self.assertEqual(anomaly.evaluate(w), [])

        with mock.patch('expenses.anomaly.ai.ai_available', return_value=False):
            self.assertEqual(anomaly.ai_detect_anomalies_for_expenses([w1, w2], group=self.group), {})

        # Before allocation: ₹0 spend, ₹0 transfers, ₹30k available in Cash Park
        ms0 = month_summary(self.group, 2027, 1, today=datetime.date(2027, 1, 15))
        self.assertEqual(ms0['total'], Decimal('0'))
        self.assertEqual(ms0['transfers'], Decimal('0'))
        cp0 = ms0['cash_park']
        self.assertEqual(cp0['available_balance'], Decimal('30000.00'))
        self.assertEqual(cp0['period_withdrawn'], Decimal('30000.00'))
        self.assertEqual(cp0['period_allocated'], Decimal('0.00'))
        self.assertEqual(cp0['open_lot_count'], 2)
        self.assertEqual(cp0['allocated_pct'], 0)
        self.assertTrue(cp0['has_activity'])

        # Allocate ₹18,000 spanning both ₹15k lots FIFO -> 1 clean Expense + 2 CashParkAllocation rows
        res = allocate_new_expenses_from_cash_park(
            self.group,
            [{
                'merchant': 'Cook & Staff',
                'amount': Decimal('18000.00'),
                'category': self.cats['Househelp'],
                'txn_date': datetime.date(2027, 1, 5),
                'notes': 'Monthly cash salary',
            }],
            user=self.user,
        )
        self.assertEqual(len(res['expenses']), 1)
        self.assertEqual(res['allocated_total'], Decimal('18000.00'))
        self.assertEqual(res['available_balance'], Decimal('12000.00'))

        exp = res['expenses'][0]
        self.assertEqual(exp.amount, Decimal('18000.00'))
        self.assertEqual(exp.channel, 'CASH')
        self.assertIsNotNone(exp.payment_source)
        self.assertEqual(exp.payment_source.kind, 'CASH')
        self.assertEqual(exp.payment_source.display_name, 'Cash Wallet')
        self.assertTrue(exp.is_spend)

        allocs = list(CashParkAllocation.objects.filter(expense=exp).order_by('withdrawal__txn_time', 'id'))
        self.assertEqual(len(allocs), 2)
        self.assertEqual((allocs[0].withdrawal_id, allocs[0].amount), (w1.pk, Decimal('15000.00')))
        self.assertEqual((allocs[1].withdrawal_id, allocs[1].amount), (w2.pk, Decimal('3000.00')))

        # Single-count spend across month_summary, range_summary, and fy_summary
        ms1 = month_summary(self.group, 2027, 1, today=datetime.date(2027, 1, 15))
        self.assertEqual(ms1['total'], Decimal('18000.00'))
        self.assertEqual(ms1['transfers'], Decimal('0'))
        self.assertEqual(ms1['count'], 1)
        cp1 = ms1['cash_park']
        self.assertEqual(cp1['available_balance'], Decimal('12000.00'))
        self.assertEqual(cp1['period_withdrawn'], Decimal('30000.00'))
        self.assertEqual(cp1['period_allocated'], Decimal('18000.00'))
        self.assertEqual(cp1['period_spent_from_cash_park'], Decimal('18000.00'))
        self.assertEqual(cp1['period_remaining'], Decimal('12000.00'))
        self.assertEqual(cp1['open_lot_count'], 1)
        self.assertEqual(cp1['open_lots'][0]['id'], w2.pk)
        self.assertEqual(cp1['open_lots'][0]['remaining'], Decimal('12000.00'))
        self.assertEqual(cp1['open_lots'][0]['pct'], 20)
        self.assertEqual(cp1['allocated_pct'], 60)

        rs1 = range_summary(
            self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 15), today=datetime.date(2027, 1, 15),
        )
        self.assertEqual(rs1['total'], Decimal('18000.00'))
        self.assertEqual(rs1['cash_park']['available_balance'], Decimal('12000.00'))

        fy1 = fy_summary(self.group, 2026, today=datetime.date(2027, 1, 15))
        self.assertEqual(fy1['total'], Decimal('18000.00'))
        self.assertEqual(fy1['cash_park']['available_balance'], Decimal('12000.00'))

    def test_blank_atm_merchant_defaults_to_atm_cash_withdrawal(self):
        parsed = ParsedTransaction(
            amount=Decimal('5000.00'),
            currency='INR',
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 4),
            txn_time=None,
            merchant='',
            merchant_raw='SBI ATM JAIPUR',
            merchant_key='',
            instrument='BANK_ACCOUNT',
            institution='SBI',
            last4='6789',
            channel='ATM',
            reference='',
        )
        exp, created = build_expense(self.group, parsed, source='EMAIL', member=self.user)
        self.assertTrue(created)
        self.assertEqual(exp.merchant, 'ATM Cash Withdrawal')
        self.assertTrue(exp.is_cash_park)
        self.assertEqual(exp.category, self.cats['Transfers'])
        self.assertEqual(exp.category_source, 'MATCH')

    def test_preferred_lot_overflow_vs_strict_lot(self):
        w1 = self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(10, 0, 0))
        w2 = self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(11, 0, 0))

        # strict_lot=True on w2 rejects ₹18k (exceeds w2's ₹15k)
        with self.assertRaises(CashParkError):
            allocate_new_expenses_from_cash_park(
                self.group,
                [{'merchant': 'Large Cash', 'amount': Decimal('18000.00'), 'category': self.cats['Shopping']}],
                preferred_withdrawal_id=w2.pk,
                strict_lot=True,
                user=self.user,
            )
        self.assertEqual(CashParkAllocation.objects.count(), 0)

        # strict_lot=False prefers w2 first (₹15k), then overflows ₹3k to w1
        res = allocate_new_expenses_from_cash_park(
            self.group,
            [{'merchant': 'Large Cash', 'amount': Decimal('18000.00'), 'category': self.cats['Shopping']}],
            preferred_withdrawal_id=w2.pk,
            strict_lot=False,
            user=self.user,
        )
        by_wdl = {a.withdrawal_id: a.amount for a in res['allocations']}
        self.assertEqual(by_wdl, {w2.pk: Decimal('15000.00'), w1.pk: Decimal('3000.00')})

    def test_check_constraint_and_unique_pair_enforced_at_db(self):
        w1 = self._make_atm_lot(Decimal('10000.00'))
        exp = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 3), merchant='Veg Market',
            category=self.cats['Groceries'], source='MANUAL', channel='CASH',
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            CashParkAllocation.objects.create(
                group=self.group, withdrawal=w1, expense=exp, amount=Decimal('0.00'),
            )
        CashParkAllocation.objects.create(
            group=self.group, withdrawal=w1, expense=exp, amount=Decimal('1000.00'),
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            CashParkAllocation.objects.create(
                group=self.group, withdrawal=w1, expense=exp, amount=Decimal('500.00'),
            )


class CashParkMultiSplitAndEndpointsTests(CashParkBaseTestCase):
    """Multi-row atomic split POST (JSON & form), single fallback aliases, add-lot, close/reopen, unlink, toggle."""

    def test_multi_row_atomic_split_cook_and_groceries_json_and_rollback(self):
        self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(19, 3, 34))
        self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(19, 4, 48))

        cook = ManualSubscription.objects.create(
            group=self.group,
            name='Cook',
            amount=Decimal('15000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            billing_day=5,
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )

        # Atomic rollback when combined splits exceed pool (₹20k + ₹15k > ₹30k)
        resp_bad = self.client.post(
            reverse('expenses_cash_park_allocate'),
            {
                'split_merchant': ['Cook', 'Groceries'],
                'split_amount': ['20000', '15000'],
                'split_category_id': [str(self.cats['Househelp'].pk), str(self.cats['Groceries'].pk)],
                'split_date': ['2027-01-05', '2027-01-06'],
                'split_notes': ['', ''],
                'split_manual_sub_id': ['', ''],
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_bad.status_code, 400)
        self.assertFalse(resp_bad.json()['ok'])
        self.assertEqual(CashParkAllocation.objects.count(), 0)
        self.assertEqual(Expense.objects.filter(group=self.group, is_cash_park=False).count(), 0)

        # Valid atomic multi-row split: ₹15,000 Cook (linked to ManualSubscription) + ₹2,500 Groceries
        resp = self.client.post(
            reverse('expenses_cash_park_allocate'),
            {
                'withdrawal_id': 'auto',
                'split_merchant': ['Cook', 'Local Market'],
                'split_amount': ['15000', '2500'],
                'split_category_id': [str(self.cats['Househelp'].pk), str(self.cats['Groceries'].pk)],
                'split_date': ['2027-01-05', '2027-01-06'],
                'split_notes': ['Jan salary', 'Vegetables'],
                'split_manual_sub_id': [str(cook.pk), ''],
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['allocated_total'], '17500.00')
        self.assertEqual(data['available_balance'], '12500.00')
        self.assertEqual(len(data['created_ids']), 2)

        cook_exp = Expense.objects.get(pk=data['created_ids'][0])
        self.assertEqual(cook_exp.manual_subscription_id, cook.pk)
        self.assertEqual(cook_exp.dedupe_key, f'msub:{cook.pk}:2027-01')
        self.assertEqual(cook_exp.channel, 'CASH')
        self.assertEqual(cook_exp.payment_source.display_name, 'Cash Wallet')

        groc_exp = Expense.objects.get(pk=data['created_ids'][1])
        self.assertEqual(groc_exp.amount, Decimal('2500.00'))
        self.assertEqual(groc_exp.category, self.cats['Groceries'])

        # Single-item fallback aliases work when split_amount is omitted
        resp_single = self.client.post(
            reverse('expenses_cash_park_allocate'),
            {
                'merchant': 'Auto Rickshaw',
                'amount': '500',
                'category_id': str(self.cats['Travel'].pk),
                'txn_date': '2027-01-07',
                'notes': 'Station',
                'next': '/expenses/?m=2027-01',
            },
        )
        self.assertRedirects(resp_single, '/expenses/?m=2027-01', fetch_redirect_response=False)
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('12000.00'),
        )

    def test_add_lot_close_reopen_toggle_and_unlink_endpoints(self):
        # Add manual lot via endpoint
        resp_add = self.client.post(
            reverse('expenses_cash_park_add_lot'),
            {
                'amount': '10000',
                'txn_date': '2027-01-03',
                'merchant': 'Cash Drawer',
                'notes': 'Emergency cash',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_add.status_code, 200)
        lot_id = resp_add.json()['id']
        lot = Expense.objects.get(pk=lot_id)
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.category, self.cats['Transfers'])
        self.assertEqual(resp_add.json()['available_balance'], '10000.00')

        # Allocate ₹4,000
        alloc_res = allocate_new_expenses_from_cash_park(
            self.group,
            [{'merchant': 'Milkman', 'amount': Decimal('4000.00'), 'category': self.cats['Groceries'], 'txn_date': datetime.date(2027, 1, 4)}],
            user=self.user,
        )
        alloc_obj = alloc_res['allocations'][0]
        spend_exp = alloc_res['expenses'][0]

        # Unpark MUST fail with HTTP 400 while allocated > 0
        resp_unpark_fail = self.client.post(
            reverse('expenses_cash_park_toggle', args=[lot.pk]),
            {'action': 'unpark'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_unpark_fail.status_code, 400)
        self.assertFalse(resp_unpark_fail.json()['ok'])
        lot.refresh_from_db()
        self.assertTrue(lot.is_cash_park)

        # Partial close ₹2,000 (CDM redeposit)
        resp_close_part = self.client.post(
            reverse('expenses_cash_park_close', args=[lot.pk]),
            {'action': 'close', 'amount': '2000'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_close_part.status_code, 200)
        self.assertEqual(resp_close_part.json()['closed_amount'], '2000.00')
        self.assertEqual(resp_close_part.json()['available_balance'], '4000.00')

        # Reject closing more than remaining (₹5,000 > ₹4,000)
        resp_close_over = self.client.post(
            reverse('expenses_cash_park_close', args=[lot.pk]),
            {'action': 'close', 'amount': '5000'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_close_over.status_code, 400)

        # Full close remaining (blank amount -> closes remaining ₹4,000, total closed ₹6,000)
        resp_close_all = self.client.post(
            reverse('expenses_cash_park_close', args=[lot.pk]),
            {'action': 'close'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_close_all.status_code, 200)
        self.assertEqual(resp_close_all.json()['closed_amount'], '6000.00')
        self.assertEqual(resp_close_all.json()['available_balance'], '0.00')
        self.assertEqual(open_cash_park_lots(self.group), [])

        # Reopen sets closed_amount=0 -> ₹6,000 available again
        resp_reopen = self.client.post(
            reverse('expenses_cash_park_close', args=[lot.pk]),
            {'action': 'reopen'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_reopen.status_code, 200)
        self.assertEqual(resp_reopen.json()['closed_amount'], '0.00')
        self.assertEqual(resp_reopen.json()['available_balance'], '6000.00')

        # Unlink allocation: removes link ONLY; spend_exp remains intact; balance back to ₹10,000
        resp_unlink = self.client.post(
            reverse('expenses_cash_park_unlink', args=[alloc_obj.pk]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_unlink.status_code, 200)
        self.assertEqual(resp_unlink.json()['available_balance'], '10000.00')
        self.assertTrue(Expense.objects.filter(pk=spend_exp.pk, is_deleted=False).exists())

        # Now unpark succeeds cleanly (allocated == 0)
        resp_unpark_ok = self.client.post(
            reverse('expenses_cash_park_toggle', args=[lot.pk]),
            {'action': 'unpark'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_unpark_ok.status_code, 200)
        lot.refresh_from_db()
        self.assertFalse(lot.is_cash_park)
        self.assertIsNone(lot.category)

        # Re-park via toggle
        resp_park = self.client.post(
            reverse('expenses_cash_park_toggle', args=[lot.pk]),
            {'action': 'park'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_park.status_code, 200)
        lot.refresh_from_db()
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.category, self.cats['Transfers'])


class CashParkPR107SubscriptionTests(CashParkBaseTestCase):
    """PR #107 pre-existing placeholder link vs new sub log, online UPI superseding/trimming, and ATM exclusion."""

    def test_preexisting_placeholder_link_no_duplicate_and_online_superseding_trims_cash_park(self):
        cook = ManualSubscription.objects.create(
            group=self.group,
            name='Cook',
            amount=Decimal('15000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            auto_log=True,
            billing_day=1,
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )
        maid = ManualSubscription.objects.create(
            group=self.group,
            name='Maid',
            amount=Decimal('3000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            match_keyword='sita@okaxis',
            auto_log=True,
            billing_day=1,
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )
        # Jan 1: auto-log creates placeholders for Cook (₹15k) and Maid (₹3k)
        logged = subs_svc.auto_log_due_subscriptions(self.group, today=datetime.date(2027, 1, 1))
        self.assertEqual(logged, 2)
        cook_ph = Expense.objects.get(group=self.group, dedupe_key=f'msub:{cook.pk}:2027-01')
        maid_ph = Expense.objects.get(group=self.group, dedupe_key=f'msub:{maid.pk}:2027-01')

        # Jan 2: ATM ₹20k arrives and auto-parks
        atm = self._make_atm_lot(Decimal('20000.00'), txn_date=datetime.date(2027, 1, 2))

        # Tab 2 linkable cash expenses lists both placeholders
        linkable = linkable_cash_expenses(
            self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31),
        )
        linkable_ids = {item['id'] for item in linkable}
        self.assertIn(cook_ph.pk, linkable_ids)
        self.assertIn(maid_ph.pk, linkable_ids)

        # Link Cook placeholder via HTTP endpoint (zero duplicate!)
        resp_link = self.client.post(
            reverse('expenses_cash_park_link'),
            {'expense_id': str(cook_ph.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_link.status_code, 200)
        self.assertEqual(resp_link.json()['linked_amount'], '15000.00')
        self.assertEqual(resp_link.json()['available_balance'], '5000.00')
        self.assertEqual(Expense.objects.filter(group=self.group, manual_subscription=cook).count(), 1)

        # Link Maid placeholder (₹3,000) from remaining ₹5,000 -> ₹2,000 left in Cash Park
        link_existing_expense_to_cash_park(self.group, maid_ph, user=self.user)
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('2000.00'),
        )

        # Partial UPI payment ₹500 to sita@okaxis arrives -> shrinks Maid placeholder ₹3,000 -> ₹2,500
        # AND trims Cash Park allocation by ₹500 LIFO (Cash Park increases ₹2,000 -> ₹2,500!)
        upi_partial = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 10),
            merchant='sita@okaxis',
            merchant_key='SITAOKAXIS',
            channel='UPI',
            source='EMAIL',
        )
        subs_svc.link_expense_to_subscription(maid, upi_partial)
        maid_ph.refresh_from_db()
        self.assertEqual(maid_ph.amount, Decimal('2500.00'))
        self.assertEqual(
            CashParkAllocation.objects.get(withdrawal=atm, expense=maid_ph).amount,
            Decimal('2500.00'),
        )
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('2500.00'),
        )

        # Remaining UPI payment ₹2,500 arrives -> deletes Maid placeholder -> CASCADE returns ₹2,500 to Cash Park (total ₹5,000)!
        upi_rest = Expense.objects.create(
            group=self.group,
            amount=Decimal('2500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 15),
            merchant='sita@okaxis',
            merchant_key='SITAOKAXIS',
            channel='UPI',
            source='EMAIL',
        )
        subs_svc.link_expense_to_subscription(maid, upi_rest)
        self.assertFalse(Expense.objects.filter(pk=maid_ph.pk).exists())
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('5000.00'),
        )

    def test_atm_and_cash_park_excluded_from_subscription_matching_and_candidates(self):
        # Subscription whose keyword & exact amount match the ATM lot
        sub = ManualSubscription.objects.create(
            group=self.group,
            name='Ramnagariya',
            amount=Decimal('15000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            match_keyword='Ramnagariya',
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )
        atm = self._make_atm_lot(Decimal('15000.00'), txn_date=datetime.date(2027, 1, 2), merchant='Ramnagariya')
        # Also test non-parked ATM channel row
        unparked_atm = Expense.objects.create(
            group=self.group,
            amount=Decimal('15000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 3),
            merchant='Ramnagariya',
            merchant_key='RAMNAGARIYA',
            channel='ATM',
            source='EMAIL',
            is_cash_park=False,
        )

        self.assertIsNone(subs_svc.match_expense_to_subscription(atm, subs=[sub]))
        self.assertIsNone(subs_svc.match_expense_to_subscription(unparked_atm, subs=[sub]))
        self.assertEqual(subs_svc.find_link_candidates(sub, 2027, 1), [])
        self.assertEqual(subs_svc.suggest_subscriptions_for_expenses(self.group, [atm, unparked_atm]), {})
        pending = subs_svc.pending_subscriptions_for_month(self.group, 2027, 1)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['candidates'], [])

        # Also check subscription_summary excludes ATM / Cash Park from unlinked_month_expenses
        fy = fy_summary(self.group, 2026, today=datetime.date(2027, 1, 10))
        unlinked_ids = {e.pk for e in fy['subscriptions']['unlinked_month_expenses']}
        self.assertNotIn(atm.pk, unlinked_ids)
        self.assertNotIn(unparked_atm.pk, unlinked_ids)

    def test_deduct_cash_park_on_expense_add_and_subscription_log(self):
        self._make_atm_lot(Decimal('10000.00'), txn_date=datetime.date(2027, 1, 2))
        maid = ManualSubscription.objects.create(
            group=self.group,
            name='Maid',
            amount=Decimal('3000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )

        # expense_add WITHOUT deduct_cash_park leaves Cash Park at ₹10,000
        self.client.post(
            reverse('expense_add'),
            {
                'amount': '1000',
                'direction': 'DEBIT',
                'txn_date': '2027-01-03',
                'merchant': 'Bakery',
                'category': str(self.cats['Eating Out'].pk),
            },
        )
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('10000.00'),
        )

        # expense_add WITH deduct_cash_park=1 deducts ₹2,500 FIFO -> ₹7,500 left
        self.client.post(
            reverse('expense_add'),
            {
                'amount': '2500',
                'direction': 'DEBIT',
                'txn_date': '2027-01-04',
                'merchant': 'Fresh Fruits',
                'category': str(self.cats['Groceries'].pk),
                'deduct_cash_park': '1',
            },
        )
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('7500.00'),
        )

        # subscription_log WITH deduct_cash_park=1 logs Maid ₹3,000 and deducts FIFO -> ₹4,500 left
        self.client.post(
            reverse('expenses_subscription_log', args=[maid.pk]),
            {
                'm': '2027-01',
                'txn_date': '2027-01-05',
                'deduct_cash_park': '1',
            },
        )
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('4500.00'),
        )
        maid_exp = Expense.objects.get(group=self.group, manual_subscription=maid)
        self.assertEqual(maid_exp.channel, 'CASH')
        self.assertEqual(CashParkAllocation.objects.filter(expense=maid_exp).count(), 1)


class CashParkCarryoverEditDeleteTests(CashParkBaseTestCase):
    """Cross-month carryover, LIFO edit trims, parent edit guards, and soft/hard delete cleanup."""

    def test_cross_month_carryover_never_mutates_closed_january(self):
        w_jan = self._make_atm_lot(Decimal('30000.00'), txn_date=datetime.date(2027, 1, 28))

        # Feb 2: spend ₹15,000 from Jan 28 carryover lot
        allocate_new_expenses_from_cash_park(
            self.group,
            [{
                'merchant': 'Cook Feb',
                'amount': Decimal('15000.00'),
                'category': self.cats['Househelp'],
                'txn_date': datetime.date(2027, 2, 2),
            }],
            user=self.user,
        )

        jan_summary = month_summary(self.group, 2027, 1, today=datetime.date(2027, 2, 10))
        feb_summary = month_summary(self.group, 2027, 2, today=datetime.date(2027, 2, 10))

        self.assertEqual(jan_summary['total'], Decimal('0'))
        self.assertEqual(feb_summary['total'], Decimal('15000.00'))

        feb_cp = feb_summary['cash_park']
        self.assertEqual(feb_cp['available_balance'], Decimal('15000.00'))
        self.assertEqual(feb_cp['period_withdrawn'], Decimal('0.00'))
        self.assertEqual(feb_cp['period_spent_from_cash_park'], Decimal('15000.00'))
        self.assertEqual(feb_cp['open_lot_count'], 1)
        self.assertEqual(feb_cp['open_lots'][0]['id'], w_jan.pk)
        self.assertTrue(feb_cp['open_lots'][0]['is_carryover'])

    def test_edit_guards_lifo_trim_and_soft_delete_cleanup(self):
        w1 = self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(10, 0, 0))
        w2 = self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(11, 0, 0))

        res = allocate_new_expenses_from_cash_park(
            self.group,
            [{
                'merchant': 'Contractor',
                'amount': Decimal('18000.00'),
                'category': self.cats['Bills & Utilities'],
                'txn_date': datetime.date(2027, 1, 5),
            }],
            user=self.user,
        )
        child = res['expenses'][0]

        # 1. Parent edit below allocated (w1 has ₹15k allocated -> trying to edit amount to ₹10k MUST be rejected)
        self.client.post(
            reverse('expense_edit', args=[w1.pk]),
            {
                'amount': '10000',
                'direction': 'DEBIT',
                'txn_date': '2027-01-02',
                'merchant': 'Ramnagariya',
                'category': str(self.cats['Transfers'].pk),
            },
        )
        w1.refresh_from_db()
        self.assertEqual(w1.amount, Decimal('15000.00'))

        # 2. Child edit amount down ₹18k -> ₹16k trims W2 LIFO (W2 alloc ₹3k -> ₹1k, W1 stays ₹15k)
        self.client.post(
            reverse('expense_edit', args=[child.pk]),
            {
                'amount': '16000',
                'direction': 'DEBIT',
                'txn_date': '2027-01-05',
                'merchant': 'Contractor',
                'category': str(self.cats['Bills & Utilities'].pk),
            },
        )
        self.assertEqual(CashParkAllocation.objects.get(withdrawal=w1, expense=child).amount, Decimal('15000.00'))
        self.assertEqual(CashParkAllocation.objects.get(withdrawal=w2, expense=child).amount, Decimal('1000.00'))

        # 3. Quick-categorising child to TRANSFER trims ALL allocations to ₹0
        resp_qc = self.client.post(
            reverse('expense_quick_category', args=[child.pk]),
            {'category': str(self.cats['Transfers'].pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_qc.status_code, 200)
        self.assertEqual(CashParkAllocation.objects.filter(expense=child).count(), 0)
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('30000.00'),
        )

        # 4. Soft-deleting parent EMAIL ATM lot removes links ONLY — keeps real logged spend intact!
        res2 = allocate_new_expenses_from_cash_park(
            self.group,
            [{'merchant': 'Driver', 'amount': Decimal('8000.00'), 'category': self.cats['Househelp'], 'txn_date': datetime.date(2027, 1, 6)}],
            user=self.user,
        )
        driver_exp = res2['expenses'][0]
        self.assertEqual(CashParkAllocation.objects.filter(withdrawal=w1, expense=driver_exp).count(), 1)

        self.client.post(reverse('expense_delete', args=[w1.pk]))
        w1.refresh_from_db()
        self.assertTrue(w1.is_deleted)
        self.assertEqual(CashParkAllocation.objects.filter(withdrawal=w1).count(), 0)
        driver_exp.refresh_from_db()
        self.assertFalse(driver_exp.is_deleted)
        self.assertEqual(driver_exp.amount, Decimal('8000.00'))

        # 5. Soft-deleting an EMAIL child spend via bulk delete restores balance to W2!
        email_child = Expense.objects.create(
            group=self.group, amount=Decimal('2000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 7), merchant='Petty Cash',
            category=self.cats['Groceries'], channel='CASH', source='EMAIL',
        )
        link_existing_expense_to_cash_park(self.group, email_child, user=self.user)
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('13000.00'),
        )
        self.client.post(
            reverse('expense_bulk_action'),
            {'action': 'delete', 'ids': [str(email_child.pk)]},
        )
        email_child.refresh_from_db()
        self.assertTrue(email_child.is_deleted)
        self.assertEqual(CashParkAllocation.objects.filter(expense=email_child).count(), 0)
        self.assertEqual(
            cash_park_summary(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['available_balance'],
            Decimal('15000.00'),
        )


class CashParkSecurityMailOnlyAndBackfillTests(CashParkBaseTestCase):
    """ACCOUNT_HOLDER isolation, tenant isolation, mail_only Exists non-duplication, migration backfill, and query bounds."""

    def test_account_holder_cannot_allocate_to_investments_and_cross_tenant_blocked(self):
        lot = self._make_atm_lot(Decimal('20000.00'))
        inv_cat = self.cats['Investments']
        inv_exp = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 4), merchant='SIP Manual',
            category=inv_cat, source='MANUAL', channel='CASH',
        )
        inv_sub = ManualSubscription.objects.create(
            group=self.group, name='Hidden SIP', amount=Decimal('5000.00'),
            category=inv_cat, frequency='MONTHLY', payment_mode='CASH',
            start_date=datetime.date(2027, 1, 1), is_active=True,
        )

        # Even PRIMARY cannot allocate to Investments (kind='TRANSFER') or Transfers
        with self.assertRaises(CashParkError):
            allocate_new_expenses_from_cash_park(
                self.group,
                [{'merchant': 'SIP', 'amount': Decimal('5000.00'), 'category': inv_cat}],
                user=self.user,
            )
        with self.assertRaises(CashParkError):
            link_existing_expense_to_cash_park(self.group, inv_exp, user=self.user)

        # ACCOUNT_HOLDER cannot allocate to Investments category or subscription, nor link inv_exp
        holder_client = Client()
        holder_client.force_login(self.holder)

        resp_inv_cat = holder_client.post(
            reverse('expenses_cash_park_allocate'),
            {
                'split_merchant': ['SIP'],
                'split_amount': ['5000'],
                'split_category_id': [str(inv_cat.pk)],
                'split_date': ['2027-01-05'],
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_inv_cat.status_code, 400)

        resp_inv_sub = holder_client.post(
            reverse('expenses_cash_park_allocate'),
            {
                'split_merchant': ['Hidden SIP'],
                'split_amount': ['5000'],
                'split_manual_sub_id': [str(inv_sub.pk)],
                'split_date': ['2027-01-05'],
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_inv_sub.status_code, 400)

        resp_inv_link = holder_client.post(
            reverse('expenses_cash_park_link'),
            {'expense_id': str(inv_exp.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_inv_link.status_code, 404)

        # Cross-tenant isolation: other_user cannot touch Group A's lot or allocation
        alloc_res = allocate_new_expenses_from_cash_park(
            self.group,
            [{'merchant': 'Grocer', 'amount': Decimal('1000.00'), 'category': self.cats['Groceries'], 'txn_date': datetime.date(2027, 1, 5)}],
            user=self.user,
        )
        alloc_id = alloc_res['allocations'][0].pk
        other_client = Client()
        other_client.force_login(self.other_user)
        self.assertEqual(
            other_client.post(reverse('expenses_cash_park_unlink', args=[alloc_id]), HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code,
            404,
        )
        self.assertEqual(
            other_client.post(reverse('expenses_cash_park_toggle', args=[lot.pk]), {'action': 'unpark'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code,
            404,
        )
        self.assertEqual(
            other_client.post(reverse('expenses_cash_park_close', args=[lot.pk]), {'action': 'close'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code,
            404,
        )

        # Open redirect guard on next param
        resp_redir = self.client.post(
            reverse('expenses_cash_park_add_lot'),
            {'amount': '500', 'merchant': 'Petty', 'next': 'https://evil.example/steal'},
        )
        self.assertRedirects(resp_redir, reverse('expenses_home'), fetch_redirect_response=False)

        # Fail-closed group=None helpers
        self.assertEqual(open_cash_park_lots(None), [])
        self.assertEqual(linkable_cash_expenses(None, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31)), [])
        self.assertFalse(cash_park_summary(None, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31))['has_activity'])
        self.assertIsNone(get_or_create_cash_payment_source(None))

    def test_mail_only_exists_includes_multi_lot_email_backed_spend_without_duplication(self):
        # 2× ₹15k EMAIL ATM lots + 1 manual ₹5k lot
        self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(10, 0, 0), source='EMAIL')
        self._make_atm_lot(Decimal('15000.00'), txn_time=datetime.time(11, 0, 0), source='EMAIL')
        manual_lot = self._make_atm_lot(Decimal('5000.00'), txn_time=datetime.time(12, 0, 0), source='MANUAL')

        # ₹18,000 manual spend spanning BOTH EMAIL lots (2 CashParkAllocation rows!)
        allocate_new_expenses_from_cash_park(
            self.group,
            [{'merchant': 'Cook', 'amount': Decimal('18000.00'), 'category': self.cats['Househelp'], 'txn_date': datetime.date(2027, 1, 5)}],
            user=self.user,
        )
        # ₹1,000 manual spend funded strictly from the MANUAL lot (not email-backed!)
        allocate_new_expenses_from_cash_park(
            self.group,
            [{'merchant': 'Snacks', 'amount': Decimal('1000.00'), 'category': self.cats['Eating Out'], 'txn_date': datetime.date(2027, 1, 6)}],
            preferred_withdrawal_id=manual_lot.pk,
            strict_lot=True,
            user=self.user,
        )
        # ₹500 completely unlinked manual spend
        Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 7), merchant='Tips',
            category=self.cats['Eating Out'], source='MANUAL', channel='CASH',
        )

        # Full summary counts all three (18000 + 1000 + 500 = 19500)
        full = month_summary(self.group, 2027, 1, mail_only=False, today=datetime.date(2027, 1, 20))
        self.assertEqual(full['total'], Decimal('19500.00'))
        self.assertEqual(full['count'], 3)

        # mail_only=True includes the ₹18,000 email-backed multi-lot spend ONCE (NOT 36,000!) and excludes manual-only spends
        mail = month_summary(self.group, 2027, 1, mail_only=True, today=datetime.date(2027, 1, 20))
        self.assertEqual(mail['total'], Decimal('18000.00'))
        self.assertEqual(mail['count'], 1)

        ctx = build_summary_context(self.group, 2027, 1, with_ai=False)
        self.assertEqual(ctx['summary']['total'], Decimal('18000.00'))

    def test_backfill_migration_selectivity_idempotency_and_reverse(self):
        mig = importlib.import_module('expenses.migrations.0020_cash_park_backfill')

        # 1. Eligible: uncategorised live INR ATM DEBIT
        atm_uncat = Expense.objects.create(
            group=self.group, amount=Decimal('10000.00'), direction='DEBIT', currency='INR',
            txn_date=datetime.date(2027, 1, 2), merchant='ATM 1', channel='ATM', source='EMAIL',
            category=None, category_source='NONE', is_cash_park=False,
        )
        # 2. Eligible: unpaired Transfers live INR ATM DEBIT
        atm_xfer = Expense.objects.create(
            group=self.group, amount=Decimal('8000.00'), direction='DEBIT', currency='INR',
            txn_date=datetime.date(2027, 1, 3), merchant='ATM 2', channel='ATM', source='EMAIL',
            category=self.cats['Transfers'], category_source='MATCH', is_cash_park=False,
        )
        # 3. Protected: user already categorized as SPEND (Househelp) -> MUST NEVER BE TOUCHED
        atm_spend = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT', currency='INR',
            txn_date=datetime.date(2027, 1, 4), merchant='ATM 3', channel='ATM', source='EMAIL',
            category=self.cats['Househelp'], category_source='USER', is_cash_park=False,
        )
        # 4. Protected: paired Transfers ATM DEBIT (targeted by a CREDIT leg) -> MUST NOT BE PROMOTED
        atm_paired = Expense.objects.create(
            group=self.group, amount=Decimal('6000.00'), direction='DEBIT', currency='INR',
            txn_date=datetime.date(2027, 1, 5), merchant='ATM 4', channel='ATM', source='EMAIL',
            category=self.cats['Transfers'], category_source='MATCH', is_cash_park=False,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('6000.00'), direction='CREDIT', currency='INR',
            txn_date=datetime.date(2027, 1, 5), merchant='Self Credit', channel='NETBANKING', source='EMAIL',
            category=self.cats['Transfers'], paired_expense=atm_paired,
        )
        # 5. Protected: foreign currency USD ATM DEBIT
        atm_usd = Expense.objects.create(
            group=self.group, amount=Decimal('200.00'), direction='DEBIT', currency='USD',
            txn_date=datetime.date(2027, 1, 6), merchant='Foreign ATM', channel='ATM', source='EMAIL',
            category=None, is_cash_park=False,
        )

        # Forward run #1
        mig.backfill_cash_park_forward(django_apps, connection.schema_editor())
        # Forward run #2 (idempotency check)
        mig.backfill_cash_park_forward(django_apps, connection.schema_editor())

        for obj in (atm_uncat, atm_xfer, atm_spend, atm_paired, atm_usd):
            obj.refresh_from_db()

        self.assertTrue(atm_uncat.is_cash_park)
        self.assertEqual(atm_uncat.category, self.cats['Transfers'])
        self.assertEqual(atm_uncat.category_source, 'MATCH')

        self.assertTrue(atm_xfer.is_cash_park)
        self.assertEqual(atm_xfer.category, self.cats['Transfers'])

        self.assertFalse(atm_spend.is_cash_park)
        self.assertEqual(atm_spend.category, self.cats['Househelp'])
        self.assertFalse(atm_paired.is_cash_park)
        self.assertFalse(atm_usd.is_cash_park)

        # Reverse run cleanly resets promoted ATM rows
        mig.backfill_cash_park_reverse(django_apps, connection.schema_editor())
        atm_uncat.refresh_from_db()
        atm_xfer.refresh_from_db()
        self.assertFalse(atm_uncat.is_cash_park)
        self.assertFalse(atm_xfer.is_cash_park)

    def test_annotate_feed_cash_park_query_count_and_home_year_context_contract(self):
        lots = [
            self._make_atm_lot(
                Decimal('5000.00'),
                txn_date=datetime.date(2027, 1, 2 + i),
                txn_time=datetime.time(10, i, 0),
                merchant=f'ATM {i}',
            )
            for i in range(6)
        ]
        # Allocate 8 spends across the lots
        allocate_new_expenses_from_cash_park(
            self.group,
            [
                {
                    'merchant': f'Cash Spend {i}',
                    'amount': Decimal('1500.00'),
                    'category': self.cats['Groceries'],
                    'txn_date': datetime.date(2027, 1, 10 + i),
                }
                for i in range(8)
            ],
            user=self.user,
        )
        # Also add 6 regular unlinked spends
        for i in range(6):
            Expense.objects.create(
                group=self.group, amount=Decimal('300.00'), direction='DEBIT',
                txn_date=datetime.date(2027, 1, 20), merchant=f'Card {i}',
                category=self.cats['Eating Out'], source='EMAIL', channel='CARD',
            )

        rows = list(
            Expense.objects.filter(group=self.group, is_deleted=False)
            .select_related('category', 'payment_source')
            .order_by('-txn_date', '-id')
        )
        self.assertEqual(len(rows), 20)

        # Batched O(1) queries: exactly 2 queries regardless of row count!
        with self.assertNumQueries(2):
            annotate_feed_cash_park(rows, self.group)

        by_id = {e.pk: e for e in rows}
        first_lot = by_id[lots[0].pk]
        self.assertEqual(first_lot.cp_allocated, Decimal('5000.00'))
        self.assertEqual(first_lot.cp_closed, Decimal('0.00'))
        self.assertEqual(first_lot.cp_remaining, Decimal('0.00'))
        self.assertEqual(first_lot.cp_pct, 100)
        self.assertTrue(len(first_lot.cp_allocations) >= 1)

        funded_spend = next(e for e in rows if e.merchant == 'Cash Spend 0')
        self.assertEqual(funded_spend.cp_funded_amount, Decimal('1500.00'))
        self.assertTrue(funded_spend.cp_is_funded)
        self.assertEqual(len(funded_spend.cp_funded_sources), 1)
        self.assertIn('Funded from', funded_spend.cp_funded_tooltip)

        # Verify home.html context contract + ?cash_park=1 filter + year.html cash_park context
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2027, 1, 25)):
            resp_home = self.client.get(reverse('expenses_home') + '?m=2027-01')
            self.assertEqual(resp_home.status_code, 200)
            for key in (
                'cash_park',
                'cash_park_only',
                'cash_park_linkable_expenses',
                'cash_park_pending_subs',
                'spend_categories',
            ):
                self.assertIn(key, resp_home.context)
            self.assertFalse(resp_home.context['cash_park_only'])
            self.assertEqual(resp_home.context['cash_park']['available_balance'], Decimal('18000.00'))
            self.assertTrue(all(c.kind == 'SPEND' for c in resp_home.context['spend_categories']))

            resp_cp = self.client.get(reverse('expenses_home') + '?m=2027-01&cash_park=1')
            self.assertEqual(resp_cp.status_code, 200)
            self.assertTrue(resp_cp.context['cash_park_only'])
            # 6 lots + 8 funded spends = 14 rows (6 unlinked Card rows excluded!)
            self.assertEqual(resp_cp.context['row_count'], 14)

            resp_year = self.client.get(reverse('expenses_year') + '?fy=2026')
            self.assertEqual(resp_year.status_code, 200)
            self.assertIn('cash_park', resp_year.context)
            self.assertEqual(resp_year.context['cash_park']['available_balance'], Decimal('18000.00'))

        # Verify P0-2 / invariant checks: 13 CategoryTemplate rows, dead helper removed, admin registrations
        self.assertEqual(CategoryTemplate.objects.count(), 13)
        self.assertFalse(hasattr(subs_svc, '_is_manual_placeholder'))
        self.assertIn(ManualSubscription, django_admin.site._registry)
        self.assertIn(CashParkAllocation, django_admin.site._registry)
        self.assertIn('is_cash_park', django_admin.site._registry[Expense].list_filter)

    def test_service_edge_cases_partial_relink_same_lot_park_unpark_close_trim_and_preloaded_subs(self):
        lot = self._make_atm_lot(Decimal('10000.00'), txn_date=datetime.date(2027, 1, 2))
        exp = Expense.objects.create(
            group=self.group, amount=Decimal('6000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 3), merchant='Carpenter',
            category=self.cats['Househelp'], source='MANUAL', channel='CASH',
        )

        # Partial link ₹2,000, then link another ₹4,000 from the SAME lot (must increment existing pair, no UniqueConstraint crash!)
        r1 = link_existing_expense_to_cash_park(self.group, exp, amount=Decimal('2000.00'), user=self.user)
        self.assertEqual(r1['linked_amount'], Decimal('2000.00'))
        r2 = link_existing_expense_to_cash_park(self.group, exp, amount=Decimal('4000.00'), user=self.user)
        self.assertEqual(r2['linked_amount'], Decimal('4000.00'))
        self.assertEqual(CashParkAllocation.objects.filter(withdrawal=lot, expense=exp).count(), 1)
        self.assertEqual(CashParkAllocation.objects.get(withdrawal=lot, expense=exp).amount, Decimal('6000.00'))

        # Parking a Cash Park-funded child spend MUST be rejected
        with self.assertRaises(CashParkError):
            park_withdrawal(exp)

        # Trim direct call: shrink cap from ₹6,000 to ₹4,500 -> returns ₹1,500
        returned = trim_cash_park_allocations_to(exp, Decimal('4500.00'))
        self.assertEqual(returned, Decimal('1500.00'))
        self.assertEqual(CashParkAllocation.objects.get(withdrawal=lot, expense=exp).amount, Decimal('4500.00'))

        # Close remaining ₹5,500, then reopen
        close_cash_park_remainder(self.group, lot)
        self.assertEqual(lot.cash_park_closed_amount, Decimal('5500.00'))
        close_cash_park_remainder(self.group, lot, reopen=True)
        self.assertEqual(lot.cash_park_closed_amount, Decimal('0.00'))

        # Direct unpark fails while allocated > 0, succeeds after direct unlink
        with self.assertRaises(CashParkError):
            unpark_withdrawal(lot)
        alloc = CashParkAllocation.objects.get(withdrawal=lot, expense=exp)
        unlink_info = unlink_cash_park_allocation(self.group, alloc.pk)
        self.assertEqual(unlink_info['amount'], Decimal('4500.00'))
        unpark_withdrawal(lot)
        self.assertFalse(lot.is_cash_park)
        park_withdrawal(lot)
        self.assertTrue(lot.is_cash_park)

        # P0-2 preloaded args on pending_subscriptions_for_month & suggest_subscriptions_for_expenses use 0 extra queries
        maid = ManualSubscription.objects.create(
            group=self.group, name='Maid', amount=Decimal('3000.00'),
            category=self.cats['Househelp'], frequency='MONTHLY', payment_mode='CASH',
            start_date=datetime.date(2027, 1, 1), is_active=True,
        )
        upi_cand = Expense.objects.create(
            group=self.group, amount=Decimal('3000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 5), merchant='sita@ybl',
            channel='UPI', source='EMAIL', review_reason='UPI_AMBIGUOUS',
        )
        preloaded_subs = list(ManualSubscription.objects.filter(group=self.group, is_active=True).select_related('category', 'payment_source'))
        with self.assertNumQueries(0):
            pending = subs_svc.pending_subscriptions_for_month(
                self.group, 2027, 1,
                active_subs=preloaded_subs,
                linked_rows=[],
                month_debits=[upi_cand],
            )
            sugg = subs_svc.suggest_subscriptions_for_expenses(
                self.group, [upi_cand],
                active_subs=preloaded_subs,
                linked_rows=[],
            )
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['sub'].pk, maid.pk)
        self.assertEqual(len(pending[0]['candidates']), 1)
        self.assertEqual(sugg[upi_cand.pk]['sub'].pk, maid.pk)


class CashParkVerifierRegressionTests(CashParkBaseTestCase):
    """Targeted regression tests for verifier-5 findings (amount ceiling, lot invariants, subs parity, placeholder gating, cash wallet default)."""

    def test_amount_ceiling_enforced_across_cash_park_endpoints_service_and_subscription_log(self):
        lot = self._make_atm_lot(Decimal('10000.00'), txn_date=datetime.date(2027, 1, 2))
        cash_exp = Expense.objects.create(
            group=self.group, amount=Decimal('2000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 3), merchant='Vegetable Stall',
            category=self.cats['Groceries'], source='MANUAL', channel='CASH',
        )
        cook = ManualSubscription.objects.create(
            group=self.group, name='Cook', amount=Decimal('15000.00'),
            category=self.cats['Househelp'], frequency='MONTHLY', payment_mode='CASH',
            start_date=datetime.date(2027, 1, 1), is_active=True,
        )

        # Direct _q2 boundary: exact MAX_AMOUNT allowed; over-ceiling, rounding-over-ceiling, and huge exponents rejected
        self.assertEqual(_q2(MAX_AMOUNT), Decimal('9999999999.99'))
        for bad in ('999999999999', '9999999999.999', '1e100', 'NaN', 'Infinity'):
            with self.assertRaises(CashParkError):
                _q2(bad)

        # POST /expenses/cash-park/add-lot/ with overflow amounts -> HTTP 400 & zero DB writes
        before_count = Expense.objects.filter(group=self.group).count()
        for bad_amt in ('999999999999', '9999999999.999', '1e100'):
            resp = self.client.post(
                reverse('expenses_cash_park_add_lot'),
                {'amount': bad_amt, 'merchant': 'Overflow Lot', 'txn_date': '2027-01-04'},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(resp.status_code, 400)
            self.assertFalse(resp.json()['ok'])
        self.assertEqual(Expense.objects.filter(group=self.group).count(), before_count)

        # POST /expenses/cash-park/allocate/ with overflow amount -> HTTP 400
        resp_alloc = self.client.post(
            reverse('expenses_cash_park_allocate'),
            {
                'split_merchant': ['Overflow Spend'],
                'split_amount': ['999999999999'],
                'split_category_id': [str(self.cats['Groceries'].pk)],
                'split_date': ['2027-01-04'],
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_alloc.status_code, 400)
        self.assertFalse(resp_alloc.json()['ok'])

        # POST /expenses/cash-park/link/ with overflow amount -> HTTP 400
        resp_link = self.client.post(
            reverse('expenses_cash_park_link'),
            {'expense_id': str(cash_exp.pk), 'amount': '999999999999'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_link.status_code, 400)
        self.assertFalse(resp_link.json()['ok'])

        # POST /expenses/cash-park/<pk>/close/ with overflow amount -> HTTP 400
        resp_close = self.client.post(
            reverse('expenses_cash_park_close', args=[lot.pk]),
            {'action': 'close', 'amount': '999999999999'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_close.status_code, 400)
        self.assertFalse(resp_close.json()['ok'])
        lot.refresh_from_db()
        self.assertEqual(lot.cash_park_closed_amount, Decimal('0.00'))

        # POST /expenses/subscriptions/<pk>/log/ with overflow/huge amount -> rejected & no row created
        for bad_amt in ('999999999999', '9999999999.999', '1e100', 'NaN'):
            resp_sub = self.client.post(
                reverse('expenses_subscription_log', args=[cook.pk]),
                {'m': '2027-01', 'amount': bad_amt},
            )
            self.assertEqual(resp_sub.status_code, 302)
        self.assertEqual(Expense.objects.filter(group=self.group, manual_subscription=cook).count(), 0)

        # DB is clean and GET /expenses/ renders cleanly without Decimal readback crash
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2027, 1, 15)):
            resp_home = self.client.get(reverse('expenses_home') + '?m=2027-01')
            self.assertEqual(resp_home.status_code, 200)
            self.assertEqual(resp_home.context['cash_park']['available_balance'], Decimal('10000.00'))

    def test_cash_park_lot_invariants_locked_across_edit_quick_category_triage_and_bulk(self):
        # Unallocated lot (allocated=0, closed=0) — every mutation path must still preserve invariants
        lot = self._make_atm_lot(Decimal('15000.00'), txn_date=datetime.date(2027, 1, 2))
        regular = Expense.objects.create(
            group=self.group, amount=Decimal('450.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 3), merchant='Corner Store',
            category=None, source='MANUAL', channel='CASH',
        )

        # 1. expense_quick_category rejects Cash Park lot with HTTP 400
        resp_qc = self.client.post(
            reverse('expense_quick_category', args=[lot.pk]),
            {'category': str(self.cats['Househelp'].pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_qc.status_code, 400)
        self.assertIn('Unpark', resp_qc.json()['error'])
        lot.refresh_from_db()
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.category, self.cats['Transfers'])

        # 2. expense_triage rejects Cash Park lot with HTTP 400
        resp_tr = self.client.post(
            reverse('expense_triage', args=[lot.pk]),
            {'decision': 'expense', 'category': str(self.cats['Groceries'].pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_tr.status_code, 400)
        self.assertIn('Unpark', resp_tr.json()['error'])
        lot.refresh_from_db()
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.category, self.cats['Transfers'])

        # 3. expense_edit rejects direction='CREDIT' even when allocated=0, closed=0
        self.client.post(
            reverse('expense_edit', args=[lot.pk]),
            {
                'amount': '15000',
                'direction': 'CREDIT',
                'txn_date': '2027-01-02',
                'merchant': 'Ramnagariya',
                'category': str(self.cats['Transfers'].pk),
            },
        )
        lot.refresh_from_db()
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.direction, 'DEBIT')
        self.assertEqual(lot.category, self.cats['Transfers'])

        # 4. expense_edit rejects changing category to Groceries OR clearing category
        for bad_cat in (str(self.cats['Groceries'].pk), ''):
            self.client.post(
                reverse('expense_edit', args=[lot.pk]),
                {
                    'amount': '15000',
                    'direction': 'DEBIT',
                    'txn_date': '2027-01-02',
                    'merchant': 'Ramnagariya',
                    'category': bad_cat,
                },
            )
            lot.refresh_from_db()
            self.assertTrue(lot.is_cash_park)
            self.assertEqual(lot.direction, 'DEBIT')
            self.assertEqual(lot.category, self.cats['Transfers'])

        # 5. Valid edit on Cash Park lot (updating notes/merchant while keeping DEBIT + Transfers) succeeds
        self.client.post(
            reverse('expense_edit', args=[lot.pk]),
            {
                'amount': '15000',
                'direction': 'DEBIT',
                'txn_date': '2027-01-02',
                'merchant': 'HDFC ATM Main',
                'notes': 'Evening withdrawal',
                'category': str(self.cats['Transfers'].pk),
            },
        )
        lot.refresh_from_db()
        self.assertEqual(lot.merchant, 'HDFC ATM Main')
        self.assertEqual(lot.notes, 'Evening withdrawal')
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.category, self.cats['Transfers'])

        # 6. expense_bulk_action(categorise) on ONLY Cash Park lot leaves it untouched
        self.client.post(
            reverse('expense_bulk_action'),
            {'action': 'categorise', 'ids': [str(lot.pk)], 'category': str(self.cats['Groceries'].pk)},
        )
        lot.refresh_from_db()
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.direction, 'DEBIT')
        self.assertEqual(lot.category, self.cats['Transfers'])

        # 7. expense_bulk_action(categorise) on MIXED selection updates non-Cash-Park row and skips lot
        self.client.post(
            reverse('expense_bulk_action'),
            {
                'action': 'categorise',
                'ids': [str(lot.pk), str(regular.pk)],
                'category': str(self.cats['Groceries'].pk),
            },
        )
        lot.refresh_from_db()
        regular.refresh_from_db()
        self.assertTrue(lot.is_cash_park)
        self.assertEqual(lot.category, self.cats['Transfers'])
        self.assertEqual(regular.category, self.cats['Groceries'])

    def test_subscriptions_hub_renders_cash_park_checkbox_and_payment_mode_arg(self):
        self._make_atm_lot(Decimal('12000.00'), txn_date=datetime.date(2027, 1, 2))
        ManualSubscription.objects.create(
            group=self.group,
            name='Cook',
            amount=Decimal('15000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )
        ManualSubscription.objects.create(
            group=self.group,
            name='Broadband',
            amount=Decimal('1199.00'),
            category=self.cats['Bills & Utilities'],
            frequency='MONTHLY',
            payment_mode='ONLINE',
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )

        with mock.patch('expenses.views.subscriptions.timezone.localdate', return_value=datetime.date(2027, 1, 15)):
            resp = self.client.get(reverse('expenses_subscriptions') + '?fy=2026')
            self.assertEqual(resp.status_code, 200)
            self.assertIn('cash_park', resp.context)
            self.assertEqual(resp.context['cash_park']['available_balance'], Decimal('12000.00'))
            html = resp.content.decode('utf-8')
            self.assertIn('id="subPayCashParkRow"', html)
            self.assertIn("'2027-01', 'CASH')", html)
            self.assertIn("'2027-01', 'ONLINE')", html)

    def test_partial_subscription_with_fully_funded_placeholder_gates_has_manual_placeholder(self):
        self._make_atm_lot(Decimal('20000.00'), txn_date=datetime.date(2027, 1, 2))
        cook = ManualSubscription.objects.create(
            group=self.group,
            name='Cook',
            amount=Decimal('15000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )
        maid = ManualSubscription.objects.create(
            group=self.group,
            name='Maid',
            amount=Decimal('6000.00'),
            category=self.cats['Househelp'],
            frequency='MONTHLY',
            payment_mode='CASH',
            start_date=datetime.date(2027, 1, 1),
            is_active=True,
        )
        # Create canonical manual placeholder (dedupe_key='msub:...') for Cook at ₹5,000 (PARTIAL vs ₹15k plan)
        # and fund it 100% from Cash Park
        cook_ph = Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 5),
            merchant='Cook',
            category=self.cats['Househelp'],
            manual_subscription=cook,
            dedupe_key=f'msub:{cook.pk}:2027-01',
            source='MANUAL',
            channel='CASH',
        )
        link_existing_expense_to_cash_park(self.group, cook_ph, user=self.user)

        # Create canonical manual placeholder for Maid at ₹2,000 (PARTIAL vs ₹6k plan) and leave it UNFUNDED
        maid_ph = Expense.objects.create(
            group=self.group,
            amount=Decimal('2000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 6),
            merchant='Maid',
            category=self.cats['Househelp'],
            manual_subscription=maid,
            dedupe_key=f'msub:{maid.pk}:2027-01',
            source='MANUAL',
            channel='CASH',
        )

        # Verify both subscriptions are truly PARTIAL with canonical manual placeholders
        cook_prog = subs_svc.subscription_month_progress(cook, 2027, 1)
        maid_prog = subs_svc.subscription_month_progress(maid, 2027, 1)
        self.assertEqual(cook_prog['status'], 'PARTIAL')
        self.assertTrue(cook_prog['has_manual_placeholder'])
        self.assertEqual(maid_prog['status'], 'PARTIAL')
        self.assertTrue(maid_prog['has_manual_placeholder'])

        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2027, 1, 15)):
            resp = self.client.get(reverse('expenses_home') + '?m=2027-01')
            self.assertEqual(resp.status_code, 200)
            by_sub = {item['id']: item for item in resp.context['cash_park_pending_subs']}
            linkable_ids = {item['id'] for item in resp.context['cash_park_linkable_expenses']}

            # Cook placeholder is 100% funded -> absent from Link Cash tab & must NOT emit has_manual_placeholder=True
            self.assertNotIn(cook_ph.pk, linkable_ids)
            self.assertFalse(by_sub[cook.pk]['has_manual_placeholder'])
            self.assertIsNone(by_sub[cook.pk]['placeholder_expense_id'])
            self.assertEqual(by_sub[cook.pk]['remaining_amount'], Decimal('10000.00'))

            # Maid placeholder still has ₹2,000 unfunded -> present in Link Cash tab & points to it
            self.assertIn(maid_ph.pk, linkable_ids)
            self.assertTrue(by_sub[maid.pk]['has_manual_placeholder'])
            self.assertEqual(by_sub[maid.pk]['placeholder_expense_id'], maid_ph.pk)

    def test_expense_add_deduct_cash_park_sets_cash_channel_and_cash_wallet_source(self):
        self._make_atm_lot(Decimal('10000.00'), txn_date=datetime.date(2027, 1, 2))

        # Without explicit payment_source -> defaults channel='CASH' and Cash Wallet PaymentSource
        self.client.post(
            reverse('expense_add'),
            {
                'amount': '1200',
                'direction': 'DEBIT',
                'txn_date': '2027-01-04',
                'merchant': 'Local Grocer',
                'category': str(self.cats['Groceries'].pk),
                'deduct_cash_park': '1',
            },
        )
        exp = Expense.objects.get(group=self.group, merchant='Local Grocer')
        self.assertEqual(exp.channel, 'CASH')
        self.assertIsNotNone(exp.payment_source)
        self.assertEqual(exp.payment_source.kind, 'CASH')
        self.assertEqual(exp.payment_source.nickname, 'Cash Wallet')
        self.assertEqual(CashParkAllocation.objects.filter(expense=exp).count(), 1)

        # With explicit payment_source -> preserves chosen payment_source while still setting channel='CASH'
        self.client.post(
            reverse('expense_add'),
            {
                'amount': '800',
                'direction': 'DEBIT',
                'txn_date': '2027-01-05',
                'merchant': 'Fruit Stand',
                'category': str(self.cats['Groceries'].pk),
                'payment_source': str(self.debit_card.pk),
                'deduct_cash_park': '1',
            },
        )
        exp2 = Expense.objects.get(group=self.group, merchant='Fruit Stand')
        self.assertEqual(exp2.channel, 'CASH')
        self.assertEqual(exp2.payment_source_id, self.debit_card.pk)

    def test_parse_time_possessive_whitespace_preserves_punctuation_and_meridiem(self):
        self.assertEqual(parse_time('19:03:34 (IST)'), datetime.time(19, 3, 34))
        self.assertEqual(parse_time('19:03:34 - HDFC'), datetime.time(19, 3, 34))
        self.assertEqual(parse_time('19:03:34 '), datetime.time(19, 3, 34))
        self.assertEqual(parse_time('7:05 PM'), datetime.time(19, 5, 0))
        self.assertEqual(parse_time('12:15 am'), datetime.time(0, 15, 0))
        self.assertEqual(parse_time('19:03:34 amount Rs 500'), datetime.time(19, 3, 34))

    def test_inline_allocate_click_delegation_capture_and_submit_guard(self):
        """Inline Allocate & child chips sit inside onclick='event.stopPropagation()' strips,
        so CashPark must use capture-phase delegation and handle already-loaded documents."""
        from pathlib import Path
        from django.conf import settings

        cp_js = (Path(settings.BASE_DIR) / 'static/js/expenses-cash-park.js').read_text(encoding='utf-8')
        core_js = (Path(settings.BASE_DIR) / 'static/js/vault-core.js').read_text(encoding='utf-8')

        # Both delegated click handlers use capture phase (`}, true);`)
        self.assertEqual(cp_js.count('}, true);'), 2)
        self.assertIn("if (document.readyState === 'loading')", cp_js)
        self.assertIn('evt.stopPropagation();', cp_js)
        # Global form submit loader respects defaultPrevented
        self.assertIn('if (e.defaultPrevented) return;', core_js)

        # Verify rendered inline Allocate button includes data-cp-open + lot id
        lot = self._make_atm_lot(Decimal('15000.00'), txn_date=datetime.date(2027, 1, 2))
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2027, 1, 2)):
            resp = self.client.get(reverse('expenses_home') + '?m=2027-01')
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode('utf-8')
            self.assertIn('data-cp-open="allocate"', html)
            self.assertIn(f'data-cp-lot-id="{lot.pk}"', html)
