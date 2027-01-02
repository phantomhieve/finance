"""Tests for ATM withdrawal detection, Cash Park compatibility guards, P0-1 query/dead-code fixes, and ReDoS bounds."""
from __future__ import annotations

import datetime
import re
import time
from decimal import Decimal
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tracker.models import AccountGroup, User

from . import anomaly, categories, emi, parsing, sync
from .ai.prompts import CATEGORISE_SYSTEM
from .ai.schemas import ExtractedTxn
from .analytics import INVESTMENT_CATEGORY
from .categories import (
    _GENERIC_MERCHANT_KEYS,
    _recurring_hints,
    categories_by_name,
    categorise_expenses_with_ai,
    has_refund_credit_cue,
    learn_category_detailed,
)
from .models import Expense, GmailAccount, ManualSubscription, MerchantRule, PaymentSource, ProcessedEmail


def _gmail_query_matches(query: str, subject: str, body: str) -> bool:
    """Evaluate the OR-clauses of GMAIL_QUERY against (subject, body) for regression testing."""
    m_subj = re.search(r'subject:\(([^)]+)\)', query)
    if m_subj:
        subj_low = subject.lower()
        for raw_tok in m_subj.group(1).split(' OR '):
            tok = raw_tok.strip().strip('"').lower()
            if tok and tok in subj_low:
                return True
    # Check quoted body phrases inside the outer {...} OR-block (excluding subject:(...))
    outer = re.search(r'\{(.+)\}', query)
    if outer:
        remainder = re.sub(r'subject:\([^)]+\)', '', outer.group(1))
        body_low = body.lower()
        for phrase in re.findall(r'"([^"]+)"', remainder):
            if phrase.lower() in body_low:
                return True
    return False


class ATMDetectionBaseTestCase(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name='ATM Test Household')
        self.user = User.objects.create_user(
            username='atm_primary',
            email='atm@example.com',
            password='pw',
            user_type='PRIMARY',
            group=self.group,
        )
        self.cats = categories_by_name(self.group)
        self.gmail = GmailAccount.objects.create(
            group=self.group,
            user=self.user,
            email='alerts@example.com',
            is_active=True,
        )


class HDFCAndCrossBankATMParsingTests(ATMDetectionBaseTestCase):
    """Exact prod HDFC twin-ATM email + ICICI/SBI/Axis/Kotak/IDFC templates + GMAIL_QUERY matching."""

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

    def test_gmail_query_matches_hdfc_and_cross_bank_atm_alerts(self):
        for subj_tok in ('"debit card"', '"account update"', 'instaalert'):
            self.assertIn(subj_tok, sync.GMAIL_QUERY)
        for body_phrase in (
            '"was used for"',
            '"thank you for using your"',
            '"atm withdrawal"',
            '"cash withdrawal"',
            '"withdrawn from"',
            '"withdrawn at"',
        ):
            self.assertIn(body_phrase, sync.GMAIL_QUERY)

        self.assertTrue(_gmail_query_matches(sync.GMAIL_QUERY, self.HDFC_SUBJECT, self.HDFC_BODY_1))
        self.assertTrue(_gmail_query_matches(sync.GMAIL_QUERY, 'Your HDFC Bank InstaAlert', 'Debit of Rs 500'))
        self.assertTrue(_gmail_query_matches(sync.GMAIL_QUERY, 'Debit Card Alert', 'Rs 5000 cash withdrawal'))
        self.assertTrue(
            _gmail_query_matches(
                sync.GMAIL_QUERY,
                'Info from Bank',
                'Your Debit Card XX4321 was used for INR 10,000.00 at JAIPUR ATM.',
            )
        )
        self.assertTrue(
            _gmail_query_matches(
                sync.GMAIL_QUERY,
                'Bank Notification',
                'Rs 10,000 withdrawn from your A/c XX6789 at SBI ATM.',
            )
        )
        self.assertTrue(
            _gmail_query_matches(
                sync.GMAIL_QUERY,
                'Bank Notification',
                'Rs 10,000 withdrawn at ATM on 02-Jan-2027.',
            )
        )

    def test_hdfc_exact_twin_atm_emails_parse_and_ingest_cleanly(self):
        t1 = timezone.make_aware(datetime.datetime(2027, 1, 2, 19, 3, 41))
        t2 = timezone.make_aware(datetime.datetime(2027, 1, 2, 19, 4, 55))

        for body, expected_time in ((self.HDFC_BODY_1, datetime.time(19, 3, 34)), (self.HDFC_BODY_2, datetime.time(19, 4, 48))):
            self.assertEqual(parsing.classify(self.HDFC_SENDER, self.HDFC_SUBJECT, body), 'TXN')
            # _TXN_AMOUNT_RE must match 15000.00 directly (not rely on _AMOUNT_RE fallback)
            m_txn = parsing._TXN_AMOUNT_RE.search(f'{self.HDFC_SUBJECT}\n{body}')
            self.assertIsNotNone(m_txn)
            self.assertEqual(parsing.to_decimal(m_txn.group(1)), Decimal('15000.00'))

            parsed = parsing.parse_transaction(self.HDFC_SENDER, self.HDFC_SUBJECT, body, t1)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.amount, Decimal('15000.00'))
            self.assertEqual(parsed.direction, 'DEBIT')
            self.assertEqual(parsed.txn_date, datetime.date(2027, 1, 2))
            self.assertEqual(parsed.txn_time, expected_time)
            self.assertEqual(parsed.merchant, 'Ramnagariya')
            self.assertEqual(parsed.merchant_key, 'RAMNAGARIYA')
            self.assertEqual(parsed.instrument, 'DEBIT_CARD')
            self.assertEqual(parsed.channel, 'ATM')
            self.assertEqual(parsed.last4, '3588')
            self.assertEqual(parsed.institution, 'HDFC Bank')

        kind1, exp1 = sync.ingest_email(
            self.gmail, '1a2d69b29048f1ea', self.HDFC_SENDER, self.HDFC_SUBJECT, self.HDFC_BODY_1, t1,
        )
        kind2, exp2 = sync.ingest_email(
            self.gmail, '1a2d69c495fa638f', self.HDFC_SENDER, self.HDFC_SUBJECT, self.HDFC_BODY_2, t2,
        )
        self.assertEqual((kind1, kind2), ('TXN', 'TXN'))
        self.assertIsNotNone(exp1)
        self.assertIsNotNone(exp2)
        self.assertNotEqual(exp1.pk, exp2.pk)
        self.assertEqual(exp1.payment_source_id, exp2.payment_source_id)
        self.assertEqual(exp1.payment_source.kind, 'DEBIT_CARD')
        self.assertEqual(exp1.payment_source.last4, '3588')
        self.assertEqual(exp1.channel, 'ATM')
        self.assertEqual(exp2.channel, 'ATM')
        self.assertEqual(PaymentSource.objects.filter(group=self.group, last4='3588').count(), 1)

    def test_balance_before_withdrawal_extracts_withdrawal_amount_not_balance(self):
        body = (
            'Available balance: Rs 63475.33. '
            'Thank you for using your HDFC Bank Debit Card ending 3588 for ATM withdrawal for '
            'Rs 15000.00 at RAMNAGARIYA on 2027-01-02:19:03:34.'
        )
        parsed = parsing.parse_transaction(
            self.HDFC_SENDER, self.HDFC_SUBJECT, body, datetime.date(2027, 1, 2),
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.amount, Decimal('15000.00'))

        # Non-currency numerals after "used for" or bare "withdrawal" must NOT false-match _TXN_AMOUNT_RE
        self.assertIsNone(parsing._TXN_AMOUNT_RE.search('Your card was used for 3D Secure authentication'))
        self.assertIsNone(parsing._TXN_AMOUNT_RE.search('ATM withdrawal 02-01-2027 completed'))

    def test_cross_bank_atm_alert_templates(self):
        cases = [
            # ICICI Debit Card with "on <date> at <HH:MM:SS> at <MERCHANT>"
            (
                'ICICI',
                'credit_cards@icicibank.com',
                'ICICI Bank Debit Card Transaction Alert',
                'Available Balance is INR 85,000.00. Your ICICI Bank Debit Card XX4321 was used for a '
                'transaction of INR 10,000.00 on 02-Jan-2027 at 19:03:34 at JAIPUR ATM.',
                Decimal('10000.00'),
                'DEBIT_CARD',
                'ATM',
                '4321',
                'ICICI Bank',
                'Jaipur Atm',
                datetime.time(19, 3, 34),
            ),
            # ICICI Debit Card with "at HH:MM at MERCHANT" (no seconds)
            (
                'ICICI_HHMM',
                'alerts@icicibank.com',
                'ICICI Bank Debit Card Alert',
                'Your ICICI Bank Debit Card ending 4321 was used for cash withdrawal of Rs. 8,000.00 '
                'on 02-Jan-2027 at 19:03 at MI ROAD ATM. Avl Bal Rs. 40,000.00.',
                Decimal('8000.00'),
                'DEBIT_CARD',
                'ATM',
                '4321',
                'ICICI Bank',
                'Mi Road Atm',
                datetime.time(19, 3, 0),
            ),
            # SBI noun "ATM cash withdrawal of Rs 10,000" (previously dropped as IGNORED!)
            (
                'SBI',
                'alerts@sbi.co.in',
                'SBI ATM Withdrawal Alert',
                'Dear SBI Customer, ATM cash withdrawal of Rs 10,000.00 from your A/c XX6789 '
                'at MALVIYA NAGAR ATM on 02/01/27. Avl Bal Rs 92,000.00.',
                Decimal('10000.00'),
                'BANK_ACCOUNT',
                'ATM',
                '6789',
                'SBI',
                'Malviya Nagar Atm',
                None,
            ),
            # SBI bank-prefixed ATM name: _BAD_MERCHANT strips bank self-reference cleanly
            (
                'SBI_BANK_PREFIX',
                'alerts@sbi.co.in',
                'SBI ATM Withdrawal Alert',
                'Dear SBI Customer, ATM cash withdrawal of Rs 10,000.00 from your A/c XX6789 '
                'at SBI ATM JAIPUR on 02/01/27. Avl Bal Rs 92,000.00.',
                Decimal('10000.00'),
                'BANK_ACCOUNT',
                'ATM',
                '6789',
                'SBI',
                '',
                None,
            ),
            # Axis noun "ATM withdrawal of INR 10,000" (previously dropped as IGNORED!)
            (
                'Axis',
                'alerts@axisbank.com',
                'Axis Bank Account Update',
                'ATM withdrawal of INR 10,000.00 from Axis Bank A/c XX2345 on 02-01-2027 19:03:34 '
                'at TONK ROAD ATM. Available Balance: INR 45,000.00.',
                Decimal('10000.00'),
                'BANK_ACCOUNT',
                'ATM',
                '2345',
                'Axis Bank',
                'Tonk Road Atm',
                datetime.time(19, 3, 34),
            ),
            # Kotak noun "Cash withdrawal of Rs.5,000" (previously dropped as IGNORED!)
            (
                'Kotak',
                'alerts@kotak.com',
                'Kotak Bank Debit Card Alert',
                'Avl Bal: Rs.32,100.00. Cash withdrawal of Rs.5,000.00 using Kotak Debit Card XX9876 '
                'at VAISHALI NAGAR ATM on 02-01-2027.',
                Decimal('5000.00'),
                'DEBIT_CARD',
                'ATM',
                '9876',
                'Kotak Bank',
                'Vaishali Nagar Atm',
                None,
            ),
            # IDFC First Bank Debit Card ATM
            (
                'IDFC',
                'alerts@idfcfirstbank.com',
                'IDFC FIRST Bank Debit Card Update',
                'Your IDFC FIRST Bank Debit Card ending 5555 was used for ATM withdrawal of INR 15,000.00 '
                'at JAIPUR ATM on 02-Jan-2027. Available Balance: INR 1,20,000.00.',
                Decimal('15000.00'),
                'DEBIT_CARD',
                'ATM',
                '5555',
                'IDFC First Bank',
                'Jaipur Atm',
                None,
            ),
        ]

        ref_date = datetime.date(2027, 1, 2)
        for label, sender, subject, body, exp_amt, exp_inst, exp_ch, exp_l4, exp_bank, exp_merch, exp_time in cases:
            with self.subTest(bank=label):
                self.assertEqual(parsing.classify(sender, subject, body), 'TXN')
                parsed = parsing.parse_transaction(sender, subject, body, ref_date)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed.amount, exp_amt)
                self.assertEqual(parsed.direction, 'DEBIT')
                self.assertEqual(parsed.instrument, exp_inst)
                self.assertEqual(parsed.channel, exp_ch)
                self.assertEqual(parsed.last4, exp_l4)
                self.assertEqual(parsed.institution, exp_bank)
                self.assertEqual(parsed.merchant, exp_merch)
                self.assertEqual(parsed.txn_time, exp_time)

    def test_parse_channel_explicit_atm_codes_vs_upi_vpa_safety(self):
        explicit_atm_samples = [
            'CASHWDL/123456/RAMNAGARIYA',
            'ATMWDL 5000 JAIPUR',
            'ATW-4321-RAMNAGARIYA',
            'NWD-987654-JAIPUR ATM',
            'NFS/CASH WDL/123456',
            'NFS*CASH WDL/123456',
            'ATM/CASH 10000',
            'ATM-CASH WITHDRAWAL',
            'Cash dispensed Rs 10000',
            'ATM cash withdrawal via card (ignore @promo)',
            'ATW-12345 ref upi-none',
        ]
        for text in explicit_atm_samples:
            with self.subTest(text=text):
                self.assertEqual(parsing.parse_channel(text, 'DEBIT_CARD'), 'ATM')

        # Bare "atm" inside a UPI VPA MUST stay UPI (not misclassified as ATM)
        self.assertEqual(parsing.parse_channel('Paid Rs 500 to VPA atm@ybl', 'BANK_ACCOUNT'), 'UPI')
        self.assertEqual(parsing.parse_channel('Debited Rs 500 to atm@okhdfcbank', 'UPI'), 'UPI')
        self.assertEqual(parsing.parse_channel('UPI payment to atm@ibl', 'BANK_ACCOUNT'), 'UPI')

        # Bare "atm" without UPI cues still detects ATM
        self.assertEqual(parsing.parse_channel('Debited Rs 5000 at JAIPUR ATM', 'DEBIT_CARD'), 'ATM')

    def test_ai_parsed_preserves_atm_channel_instead_of_hardcoding_card(self):
        ai_txn = ExtractedTxn(
            is_transaction=True,
            amount=15000.0,
            currency='INR',
            direction='DEBIT',
            date='2027-01-02',
            merchant='RAMNAGARIYA',
            instrument='DEBIT_CARD',
            last4='3588',
        )
        with mock.patch('expenses.sync.ai.extract_transaction', return_value=ai_txn):
            parsed = sync._ai_parsed(self.HDFC_SUBJECT, self.HDFC_BODY_1, datetime.date(2027, 1, 2))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.instrument, 'DEBIT_CARD')
        self.assertEqual(parsed.channel, 'ATM')

        # Normal POS debit card swipe still resolves to CARD
        with mock.patch('expenses.sync.ai.extract_transaction', return_value=ai_txn):
            pos_parsed = sync._ai_parsed(
                'Debit Card Spend Alert',
                'Your Debit Card ending 3588 was used for Rs 1500 at RELIANCE SMART.',
                datetime.date(2027, 1, 2),
            )
        self.assertEqual(pos_parsed.channel, 'CARD')

        # AI-extracted UPI without explicit UPI keyword preserves UPI fallback
        upi_txn = ExtractedTxn(
            is_transaction=True,
            amount=500.0,
            currency='INR',
            direction='DEBIT',
            date='2027-01-02',
            merchant='Local Cafe',
            instrument='UPI',
            last4='4689',
        )
        with mock.patch('expenses.sync.ai.extract_transaction', return_value=upi_txn):
            upi_parsed = sync._ai_parsed('Payment Alert', 'Paid Rs 500 to Local Cafe.', datetime.date(2027, 1, 2))
        self.assertEqual(upi_parsed.channel, 'UPI')

    def test_sync_group_removed_and_skip_seen_check_skips_exists_query(self):
        self.assertFalse(hasattr(sync, 'sync_group'))

        t1 = timezone.make_aware(datetime.datetime(2027, 1, 2, 19, 3, 41))
        ProcessedEmail.objects.create(
            gmail_account=self.gmail, message_id='already-seen-1', kind='IGNORED', subject='old',
        )
        # Default skip_seen_check=False returns SEEN immediately
        kind, exp = sync.ingest_email(
            self.gmail, 'already-seen-1', self.HDFC_SENDER, self.HDFC_SUBJECT, self.HDFC_BODY_1, t1,
        )
        self.assertEqual((kind, exp), ('SEEN', None))

        # skip_seen_check=True skips the ProcessedEmail.exists() query
        with CaptureQueriesContext(connection) as ctx:
            sync.ingest_email(
                self.gmail, 'fresh-ignored-1', 'noreply@promo.example', 'Promo', 'No amount here', t1,
                skip_seen_check=True,
            )
        seen_selects = [
            q['sql'] for q in ctx.captured_queries
            if 'expenses_processedemail' in q['sql'].lower() and q['sql'].lstrip().upper().startswith('SELECT')
        ]
        self.assertEqual(seen_selects, [])


class ATMAnomalyAndBatchQueryTests(ATMDetectionBaseTestCase):
    """Twin-ATM duplicate exemption, Cash Park skip, and O(1) batch prefetch query count bound."""

    def setUp(self):
        super().setUp()
        self.debit_card = PaymentSource.objects.create(
            group=self.group, kind='DEBIT_CARD', institution='HDFC Bank', last4='3588', owner=self.user,
        )
        self.credit_card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='2555', owner=self.user,
        )

    def test_twin_atm_withdrawals_distinct_times_not_flagged_as_double_charge(self):
        # Seed prior Ramnagariya visit so _new_merchant_large doesn't fire; isolate _duplicate behavior
        Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 15), txn_time=datetime.time(11, 0, 0),
            merchant='Ramnagariya', merchant_key='RAMNAGARIYA',
            payment_source=self.debit_card, channel='ATM', source='EMAIL',
        )
        w1 = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2), txn_time=datetime.time(19, 3, 34),
            merchant='Ramnagariya', merchant_key='RAMNAGARIYA',
            payment_source=self.debit_card, channel='ATM', source='EMAIL',
        )
        w2 = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2), txn_time=datetime.time(19, 4, 48),
            merchant='Ramnagariya', merchant_key='RAMNAGARIYA',
            payment_source=self.debit_card, channel='ATM', source='EMAIL',
        )

        # Direct evaluate() -> neither flagged as double charge (74s >= 30s)
        self.assertEqual(anomaly.evaluate(w1), [])
        self.assertEqual(anomaly.evaluate(w2), [])

        # Batched ai_detect_anomalies_for_expenses (offline & online) -> neither flagged
        with mock.patch('expenses.anomaly.ai.ai_available', return_value=False):
            self.assertEqual(anomaly.ai_detect_anomalies_for_expenses([w1, w2], group=self.group), {})
        with (
            mock.patch('expenses.anomaly.ai.ai_available', return_value=True),
            mock.patch('expenses.anomaly.ai.detect_anomalies', return_value={}),
        ):
            self.assertEqual(anomaly.ai_detect_anomalies_for_expenses([w1, w2], group=self.group), {})

        # Boundary: < 30s apart on ATM MUST still flag as possible double charge
        w_close = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2), txn_time=datetime.time(19, 3, 55),
            merchant='Ramnagariya', merchant_key='RAMNAGARIYA',
            payment_source=self.debit_card, channel='ATM', source='EMAIL',
        )
        self.assertTrue(any('double charge' in r for r in anomaly.evaluate(w_close)))

        # Non-ATM (CARD) charges 74s apart MUST still flag as possible double charge
        c1 = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2), txn_time=datetime.time(19, 3, 34),
            merchant='Croma', merchant_key='CROMA',
            payment_source=self.credit_card, channel='CARD', source='EMAIL',
        )
        c2 = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2), txn_time=datetime.time(19, 4, 48),
            merchant='Croma', merchant_key='CROMA',
            payment_source=self.credit_card, channel='CARD', source='EMAIL',
        )
        self.assertTrue(any('double charge' in r for r in anomaly.evaluate(c2)))
        with mock.patch('expenses.anomaly.ai.ai_available', return_value=False):
            batch_res = anomaly.ai_detect_anomalies_for_expenses([c1, c2], group=self.group)
        self.assertTrue(any('double charge' in r for r in batch_res.get(c2.pk, [])))

    def test_cash_park_rows_skipped_in_evaluate_and_batch_audit(self):
        exp = Expense.objects.create(
            group=self.group, amount=Decimal('25000.00'), direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2), txn_time=datetime.time(2, 15, 0),
            merchant='Ramnagariya', merchant_key='RAMNAGARIYA',
            payment_source=self.debit_card, channel='ATM', source='EMAIL',
        )
        # Without is_cash_park -> odd-hour + new-merchant-large fire
        self.assertTrue(len(anomaly.evaluate(exp)) >= 1)

        # With is_cash_park=True -> skipped cleanly in both evaluate() and batch audit
        exp.is_cash_park = True
        self.assertEqual(anomaly.evaluate(exp), [])
        with mock.patch('expenses.anomaly.ai.ai_available', return_value=False):
            self.assertEqual(anomaly.ai_detect_anomalies_for_expenses([exp], group=self.group), {})

    def test_batch_anomaly_detection_query_count_bound_and_parity(self):
        # Seed 6 baseline Eating Out rows so _large_for_category & category_medians activate
        for day in range(1, 7):
            Expense.objects.create(
                group=self.group, amount=Decimal('400.00'), direction='DEBIT',
                txn_date=datetime.date(2026, 12, day),
                merchant=f'Cafe {day}', merchant_key=f'CAFE{day}',
                category=self.cats['Eating Out'], category_source='KEYWORD',
                payment_source=self.credit_card, channel='CARD', source='EMAIL',
            )

        # Create 24 diverse debit expenses to audit in one batch
        batch: list[Expense] = []
        for i in range(18):
            batch.append(
                Expense.objects.create(
                    group=self.group, amount=Decimal('450.00') + i, direction='DEBIT',
                    txn_date=datetime.date(2026, 12, 10 + (i % 10)),
                    merchant=f'Regular Shop {i}', merchant_key=f'REGULARSHOP{i}',
                    category=self.cats['Eating Out'], category_source='KEYWORD',
                    payment_source=self.credit_card, channel='CARD', source='EMAIL',
                )
            )
        # Spike + new large + duplicate pair + foreign + rapid-fire burst
        batch.append(
            Expense.objects.create(
                group=self.group, amount=Decimal('12000.00'), direction='DEBIT',
                txn_date=datetime.date(2026, 12, 22),
                merchant='Luxury Bistro', merchant_key='LUXURYBISTRO',
                category=self.cats['Eating Out'], category_source='KEYWORD',
                payment_source=self.credit_card, channel='CARD', source='EMAIL',
            )
        )
        batch.append(
            Expense.objects.create(
                group=self.group, amount=Decimal('999.00'), direction='DEBIT',
                txn_date=datetime.date(2026, 12, 23),
                merchant='Bookstore', merchant_key='BOOKSTORE',
                category=self.cats['Shopping'], category_source='KEYWORD',
                payment_source=self.credit_card, channel='CARD', source='EMAIL',
            )
        )
        batch.append(
            Expense.objects.create(
                group=self.group, amount=Decimal('999.00'), direction='DEBIT',
                txn_date=datetime.date(2026, 12, 24),
                merchant='Bookstore', merchant_key='BOOKSTORE',
                category=self.cats['Shopping'], category_source='KEYWORD',
                payment_source=self.credit_card, channel='CARD', source='EMAIL',
            )
        )
        for minute in (10, 12, 14):
            batch.append(
                Expense.objects.create(
                    group=self.group, amount=Decimal('250.00') + minute, direction='DEBIT',
                    txn_date=datetime.date(2026, 12, 25),
                    txn_time=datetime.time(14, minute, 0),
                    merchant=f'Burst {minute}', merchant_key=f'BURST{minute}',
                    category=self.cats['Shopping'], category_source='KEYWORD',
                    payment_source=self.credit_card, channel='CARD', source='EMAIL',
                )
            )

        # Capture exact per-row baseline using direct unbatched evaluate()
        expected = {e.pk: anomaly.evaluate(e) for e in batch if anomaly.evaluate(e)}

        # Re-fetch with select_related (matching sync.py and ai_audit_expenses)
        prefetched = list(
            Expense.objects.filter(pk__in=[e.pk for e in batch]).select_related('category', 'payment_source')
        )

        # Offline batch: 1 history query + 1 earliest-merchant query + 1 bulk_update = 3 SQL queries for 24 rows!
        with (
            mock.patch('expenses.anomaly.ai.ai_available', return_value=False),
            self.assertNumQueries(3),
        ):
            batched_offline = anomaly.ai_detect_anomalies_for_expenses(prefetched, group=self.group)
        self.assertEqual(batched_offline, expected)

        # Online batch: 1 history query + 1 earliest-merchant query + 1 bulk_update (zero extra median query!)
        captured: dict = {}

        def fake_detect(items, context):
            captured['items'] = items
            captured['context'] = context
            return {}

        prefetched2 = list(
            Expense.objects.filter(pk__in=[e.pk for e in batch]).select_related('category', 'payment_source')
        )
        with (
            mock.patch('expenses.anomaly.ai.ai_available', return_value=True),
            mock.patch('expenses.anomaly.ai.detect_anomalies', side_effect=fake_detect),
            CaptureQueriesContext(connection) as ctx_ai,
        ):
            anomaly.ai_detect_anomalies_for_expenses(prefetched2, group=self.group)
        self.assertLessEqual(len(ctx_ai), 3, [q['sql'] for q in ctx_ai.captured_queries])
        self.assertIn('Eating Out', captured['context'].get('category_medians', {}))
        self.assertEqual(captured['context']['category_medians']['Eating Out'], 400.0)


class CategoriesAndCashParkGuardTests(ATMDetectionBaseTestCase):
    """_recurring_hints N+1 fix, ATM/Cash Park MerchantRule & AI guards, and prompt coverage."""

    def test_recurring_hints_no_n_plus_one_on_manual_subscriptions(self):
        for i in range(8):
            ManualSubscription.objects.create(
                group=self.group,
                name=f'Service {i}',
                match_keyword=f'service{i}',
                amount=Decimal('1000.00') + i * 100,
                category=self.cats['Subscriptions'] if i % 2 == 0 else self.cats['Househelp'],
                frequency='MONTHLY',
                payment_mode='ONLINE',
                billing_day=5,
                start_date=datetime.date(2026, 1, 1),
                created_by=self.user,
            )
        eligible = [
            Expense.objects.create(
                group=self.group,
                amount=Decimal('1000.00'),
                direction='DEBIT',
                txn_date=datetime.date(2027, 1, 2),
                merchant=f'Merchant {j}',
                merchant_key=f'MERCHANT{j}',
                notes='partial payment',
            )
            for j in range(5)
        ]

        # Must run in <= 2 SQL queries (1 history query + 1 select_related ManualSubscription query)
        with self.assertNumQueries(2):
            hints = _recurring_hints(self.group, eligible, _GENERIC_MERCHANT_KEYS)
        self.assertEqual(len(hints), 5)
        self.assertTrue(all('household commitments:' in v for v in hints.values()))

    def test_has_refund_credit_cue_alias_removed(self):
        self.assertFalse(hasattr(categories, '_has_refund_credit_cue'))
        self.assertTrue(has_refund_credit_cue(merchant='Amazon Refund'))
        self.assertFalse(has_refund_credit_cue(merchant='Investment Returns'))

    def test_ai_categorise_guards_atm_and_cash_park_rows(self):
        atm_no_notes = Expense.objects.create(
            group=self.group,
            amount=Decimal('15000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Ramnagariya',
            merchant_key='RAMNAGARIYA',
            channel='ATM',
            source='EMAIL',
        )
        atm_with_notes = Expense.objects.create(
            group=self.group,
            amount=Decimal('3000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Jaipur Atm',
            merchant_key='JAIPURATM',
            channel='ATM',
            notes='Paid maid salary in cash',
            source='EMAIL',
        )
        parked = Expense.objects.create(
            group=self.group,
            amount=Decimal('15000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Parked Atm',
            merchant_key='PARKEDATM',
            channel='ATM',
            source='EMAIL',
        )
        parked.is_cash_park = True

        seen_ids: list[int] = []

        def fake_ai_categorise(items, allowed, examples):
            seen_ids.extend(it['id'] for it in items)
            return {
                atm_no_notes.pk: ('Transfers', 0.96, False),
                atm_with_notes.pk: ('Househelp', 0.95, False),
            }

        with (
            mock.patch('expenses.categories.ai.ai_available', return_value=True),
            mock.patch('expenses.categories.ai.categorise', side_effect=fake_ai_categorise),
        ):
            updated = categorise_expenses_with_ai(self.group, [atm_no_notes, atm_with_notes, parked])

        # Parked row never even sent to AI
        self.assertNotIn(parked.pk, seen_ids)
        parked.refresh_from_db()
        self.assertIsNone(parked.category_id)
        self.assertEqual(parked.review_reason, '')

        # Un-noted ATM row MUST NOT be auto-filed as Transfers or cached as MerchantRule
        atm_no_notes.refresh_from_db()
        self.assertIsNone(atm_no_notes.category_id)
        self.assertEqual(atm_no_notes.category_source, 'NONE')
        self.assertEqual(atm_no_notes.review_reason, 'LOW_CONFIDENCE')
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='RAMNAGARIYA').exists())

        # Noted ATM row can be filed on that single row, but MUST NOT cache an AI MerchantRule
        atm_with_notes.refresh_from_db()
        self.assertEqual(updated, 1)
        self.assertEqual(atm_with_notes.category.name, 'Househelp')
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='JAIPURATM').exists())

        # Prompt must instruct AI that ATM withdrawals use Cash Park
        self.assertIn('Cash Park', CATEGORISE_SYSTEM)
        self.assertIn('ATM', CATEGORISE_SYSTEM)

    def test_learn_category_detailed_never_creates_updates_or_conflicts_rule_for_atm_or_cash_park(self):
        # Pre-existing USER rule for a real shop sharing the locality key
        existing_rule = MerchantRule.objects.create(
            group=self.group,
            merchant_key='RAMNAGARIYA',
            merchant_label='Ramnagariya Mart',
            category=self.cats['Groceries'],
            source='USER',
        )
        atm_exp = Expense.objects.create(
            group=self.group,
            amount=Decimal('15000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Ramnagariya',
            merchant_key='RAMNAGARIYA',
            channel='ATM',
            source='EMAIL',
        )
        res = learn_category_detailed(atm_exp, self.cats['Househelp'], self.user, apply_to_similar=True)
        self.assertEqual(res.refiled, 0)
        self.assertEqual(res.rule_status, 'unchanged')

        # Existing rule must remain untouched and NOT marked conflicted
        existing_rule.refresh_from_db()
        self.assertEqual(existing_rule.category.name, 'Groceries')
        self.assertFalse(existing_rule.is_conflicted)

        # Fresh ATM merchant key creates zero MerchantRule rows
        atm_new = Expense.objects.create(
            group=self.group,
            amount=Decimal('10000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Jaipur Atm',
            merchant_key='JAIPURATM',
            channel='ATM',
            source='EMAIL',
        )
        res_new = learn_category_detailed(atm_new, self.cats['Househelp'], self.user, apply_to_similar=False)
        self.assertEqual(res_new.rule_status, 'unchanged')
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='JAIPURATM').exists())

        # Cash Park row (even with channel='CASH') also creates zero MerchantRule rows
        cp_exp = Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 2),
            merchant='Cash Withdrawal',
            merchant_key='CASHWITHDRAWAL',
            channel='CASH',
            source='MANUAL',
        )
        cp_exp.is_cash_park = True
        res_cp = learn_category_detailed(cp_exp, self.cats['Transfers'], self.user, apply_to_similar=True)
        self.assertEqual(res_cp.rule_status, 'unchanged')
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='CASHWITHDRAWAL').exists())


class EmiAndBackfillValidationTests(ATMDetectionBaseTestCase):
    """P0-1 EMI shift_month / INVESTMENT_CATEGORY cleanup & backfill_statements --since validation."""

    def test_emi_add_months_uses_shift_month_and_clamps_month_end(self):
        self.assertEqual(emi._add_months(datetime.date(2026, 1, 31), 1), datetime.date(2026, 2, 28))
        self.assertEqual(emi._add_months(datetime.date(2026, 12, 15), 2), datetime.date(2027, 2, 15))
        self.assertEqual(emi._add_months(datetime.date(2028, 1, 31), 1), datetime.date(2028, 2, 29))

    def test_emi_hides_investments_using_constant(self):
        card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='1111',
        )
        Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2027, 1, 5),
            merchant='Loan ••9999 (Principal #1)',
            merchant_key='LOAN9999',
            category=self.cats[INVESTMENT_CATEGORY],
            payment_source=card,
            is_emi=True,
            emi_reference='9999',
            emi_installment_num=1,
            emi_total_installments=6,
            emi_component='PRINCIPAL',
        )
        visible = emi.emi_projection(
            self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31), hide_investments=False,
        )
        hidden = emi.emi_projection(
            self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31), hide_investments=True,
        )
        self.assertEqual(len(visible['cards']), 1)
        self.assertEqual(len(hidden['cards']), 0)

    def test_backfill_statements_raises_command_error_on_malformed_since(self):
        for bad_since in ('not-a-date', '2026', '2026-13-01', '2026-02-30', '2026-01-02-03', 'abcd-ef'):
            with self.subTest(since=bad_since), self.assertRaises(CommandError):
                call_command('backfill_statements', since=bad_since)


class ATMRegexReDoSTimingTests(TestCase):
    """Verify every new and modified regex in expenses/parsing.py executes in strictly linear time (<50ms)."""

    def test_modified_atm_regexes_under_50ms_on_adversarial_inputs(self):
        # Prime caches once so timing measures regex work only
        parsing.parse_channel('ATM withdrawal', 'DEBIT_CARD')

        for n in (600, 1200, 6000):
            checks = [
                ('_TXN_AMOUNT_RE_withdrawal_spaces', lambda n=n: parsing._TXN_AMOUNT_RE.search('withdrawal' + ' ' * n + '!')),
                ('_TXN_AMOUNT_RE_withdrawal_colon', lambda n=n: parsing._TXN_AMOUNT_RE.search('withdrawal:' + ' ' * n + '!')),
                ('_TXN_AMOUNT_RE_withdrawal_repeat', lambda n=n: parsing._TXN_AMOUNT_RE.search('withdrawal ' * (n // 10) + '!')),
                ('_TXN_AMOUNT_RE_used_spaces', lambda n=n: parsing._TXN_AMOUNT_RE.search('used' + ' ' * n + '!')),
                ('_TXN_AMOUNT_RE_used_for_spaces', lambda n=n: parsing._TXN_AMOUNT_RE.search('used for' + ' ' * n + '!')),
                ('_TXN_AMOUNT_RE_used_for_repeat', lambda n=n: parsing._TXN_AMOUNT_RE.search('used for ' * (n // 10) + '!')),
                ('_DEBIT_WORDS_atm_spaces', lambda n=n: parsing._DEBIT_WORDS.search('atm' + ' ' * n + '!')),
                ('_DEBIT_WORDS_withdrawal_spaces', lambda n=n: parsing._DEBIT_WORDS.search('withdrawal' + ' ' * n + '!')),
                ('_DEBIT_EXPLICIT_RE_cash_spaces', lambda n=n: parsing._DEBIT_EXPLICIT_RE.search('cash' + ' ' * n + '!')),
                ('_DEBIT_EXPLICIT_RE_withdrawal', lambda n=n: parsing._DEBIT_EXPLICIT_RE.search('withdrawal' + ' ' * n + '!')),
                ('_CHANNEL_ATM_EXPLICIT_spaces', lambda n=n: parsing._CHANNEL_ATM_EXPLICIT_RE.search('atm cash' + ' ' * n + '!')),
                ('_TIME_RE_colons', lambda n=n: parsing._TIME_RE.search('12:' * (n // 3) + '!')),
                ('parse_channel_atm_spaces', lambda n=n: parsing.parse_channel('atm' + ' ' * n + 'cash' + ' ' * n + '!', 'DEBIT_CARD')),
                (
                    'parse_merchant_icici_date_spaces',
                    lambda n=n: parsing.parse_merchant('on 02-Jan-2027' + ' ' * n + '!'),
                ),
                (
                    'parse_merchant_icici_date_at_spaces',
                    lambda n=n: parsing.parse_merchant('on 02-Jan-2027 at' + ' ' * n + '!'),
                ),
                (
                    'parse_merchant_icici_time_at_spaces',
                    lambda n=n: parsing.parse_merchant('on 02-Jan-2027 at 19:03:34 at ab' + ' ' * n + 'X'),
                ),
            ]
            for name, fn in checks:
                t0 = time.process_time()
                fn()
                elapsed_ms = (time.process_time() - t0) * 1000
                self.assertLess(elapsed_ms, 50.0, f'{name} took {elapsed_ms:.2f}ms CPU at n={n}')
