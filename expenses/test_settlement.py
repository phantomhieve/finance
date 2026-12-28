"""Regression tests for CC bill settlement, dual-leg pairing, email/statement parsing, and UPI classification."""
from __future__ import annotations

import datetime
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from tracker.models import AccountGroup, User

from .analytics import FIXED_CATEGORIES, all_refunds_q, credit_refunds_q, month_summary
from .categories import categories_by_name, categorise_expense
from .ingestion import SETTLE_WINDOW_DAYS, build_expense, settle_internal_movements
from .models import (
    CardStatement,
    Expense,
    GmailAccount,
    PaymentSource,
    StatementLine,
)
from .parsing import (
    ParsedTransaction,
    _strip_email_footer,
    brand_category,
    classify_upi_payee,
    is_cc_bill_payment,
    normalize_merchant,
    parse_channel,
    parse_instrument,
    parse_merchant,
    parse_statement_lines,
    parse_transaction,
)
from .statements import _is_payment, auto_track_statement_payments, reconcile, record_card_payment
from .sync import _post_ingest, ingest_email

RECEIVED_DEC26 = datetime.datetime(2026, 12, 26, 11, 30, tzinfo=datetime.timezone.utc)


class ParsingFixesTests(SimpleTestCase):
    """Exact regression tests for screenshot merchant-parsing bugs, CC VPAs, and UPI classification."""

    def test_hdfc_cc_disputes_footer_never_hijacks_merchant_or_channel(self):
        sender = 'alerts@hdfcbank.net'
        subject = 'Alert : Update on your HDFC Bank Credit Card'
        body = (
            'Dear Cardmember, Thank you for using your HDFC Bank Credit Card ending 1383 '
            'for Rs. 1,024.00 at BLINKIT on 26-12-2026 14:20:05. '
            'If you have not done this transaction, please immediately report by writing to '
            'cc.disputes@hdfcbank.com or call 18002586161.'
        )
        parsed = parse_transaction(sender, subject, body, RECEIVED_DEC26)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.merchant, 'Blinkit')
        self.assertEqual(parsed.merchant_key, 'BLINKIT')
        self.assertEqual(parsed.channel, 'CARD')
        self.assertEqual(parsed.instrument, 'CREDIT_CARD')
        self.assertEqual(parsed.last4, '1383')
        self.assertEqual(parsed.amount, Decimal('1024.00'))

    def test_hdfc_cc_disputes_without_if_you_have_not_prefix_still_rejected(self):
        body = (
            'Dear Customer, Rs 245.00 spent on your HDFC Bank Credit Card ending 1383 '
            'at ZEPTO on 26-12-2026. Write to cc.disputes@hdfcbank.com.'
        )
        merchant, _ = parse_merchant(body)
        self.assertEqual(merchant, 'ZEPTO')
        self.assertEqual(parse_channel(body, 'CREDIT_CARD'), 'CARD')

        # Even if an alert omits the merchant entirely, footer email must NEVER become "Cc Disputes"
        body_no_merchant = (
            'Dear Customer, Rs 327.00 spent on your HDFC Bank Credit Card ending 1383 on 26-12-2026. '
            'For unauthorized charges write to cc.disputes@hdfcbank.com.'
        )
        self.assertEqual(parse_merchant(body_no_merchant), ('', ''))
        self.assertEqual(parse_channel(body_no_merchant, 'CREDIT_CARD'), 'CARD')

    def test_amazon_pay_notification_only_footer_never_becomes_merchant(self):
        sender = 'no-reply@amazonpay.in'
        subject = 'Your Amazon Pay refund of Rs. 205.00'
        body = (
            'Hello, We have issued a refund of Rs. 205.00 to your Amazon Pay balance. '
            'Please note: This e-mail was sent from a notification-only address that cannot accept '
            'incoming email. Please do not reply to this message.'
        )
        self.assertEqual(parse_merchant(body), ('', ''))
        parsed = parse_transaction(sender, subject, body, RECEIVED_DEC26)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.direction, 'CREDIT')
        self.assertEqual(parsed.amount, Decimal('205.00'))
        self.assertNotIn('Notification-Only', parsed.merchant)
        self.assertIn(parsed.merchant, ('Amazon', 'Amazon Pay'))

    def test_header_do_not_reply_does_not_truncate_transaction_body(self):
        body = (
            'Please do not reply to this auto-generated email.\n'
            'Dear Customer, Rs 450.00 debited from account **4689 at SWIGGY on 26-12-26.'
        )
        cleaned = _strip_email_footer(body)
        self.assertIn('SWIGGY', cleaned)
        merchant, _ = parse_merchant(body)
        self.assertEqual(merchant, 'SWIGGY')

    def test_cred_masked_vpa_normalizes_and_classifies_as_cc_bill(self):
        for raw in ('*****club@axisb', 'VPA *****club@axisb', 'UPI · club@axisb', 'cred.club@axisb', 'club@axisb'):
            disp, key = normalize_merchant(raw)
            self.assertEqual((disp, key), ('CRED', 'CRED'), raw)
            self.assertTrue(is_cc_bill_payment(raw, disp, key), raw)
            self.assertEqual(classify_upi_payee(raw, disp, key), 'CC_BILL', raw)

        # Other CC bill-pay rails
        for raw in (
            '*****cheq@axisb',
            'ccpay.1234567890@icici',
            'sbicard.9999@sbi',
            'hdfc.12345678@hdfcbank',
            'aebc123456789012345@sc',
            'cc.9198765432101234@axisbank',
            'paytmcc@paytm',
            'BPPY CC PAYMENT',
            'UPICC-26-12-2026',
            'NEFT to SBI CARD',
            'DREAMPLUG TECHNOLOGIES',
        ):
            self.assertTrue(is_cc_bill_payment(raw), raw)
            self.assertEqual(classify_upi_payee(raw), 'CC_BILL', raw)

    def test_ambiguous_vs_merchant_upi_payee_classification(self):
        # Ambiguous masked / P2P handles
        for raw, disp, key in (
            ('******9371@ybl', 'UPI · 9371@ybl', '9371YBL'),
            ('VPA **********ika2@okaxis', 'UPI · ika2@okaxis', 'IKA2OKAXIS'),
            ('9876543210@ybl', '9876543210', '9876543210'),
            ('rahul.sharma@okhdfcbank', 'Rahul Sharma', 'RAHULSHARMA'),
            ('UPI/P2P/412345678901/RAMESH KUMAR', 'Ramesh Kumar', 'RAMESHKUMAR'),
        ):
            self.assertFalse(is_cc_bill_payment(raw, disp, key), raw)
            self.assertEqual(classify_upi_payee(raw, disp, key), 'AMBIGUOUS_UPI', raw)

        # Commercial merchant QR / P2M / business handles
        for raw, disp, key in (
            ('paytmqr281005050101abc@paytm', 'Paytmqr', 'PAYTMQR'),
            ('paytm.s1h22ek@pty SUBXTR RUZZ', 'Subxtr Ruzz', 'SUBXTRRUZZ'),
            ('bharatpe.9001234@fbpe', 'Bharatpe', 'BHARATPE'),
            ('vyapar.1681234@hdfcbank', 'Vyapar', 'VYAPAR'),
            ('gpay-11223344@okbizaxis', 'Local Shop', 'LOCALSHOP'),
            ('q12345678@ybl', 'Shop QR', 'SHOPQR'),
            ('UPI/P2M/412345678901/LOCAL MART', 'Local Mart', 'LOCALMART'),
            ('suresh@ybl', 'Suresh Kirana Store', 'SURESHKIRANASTORE'),
        ):
            self.assertEqual(classify_upi_payee(raw, disp, key), 'MERCHANT', raw)

    def test_fees_keyword_maps_to_bills_and_utilities(self):
        self.assertEqual(brand_category('IGSTFEE', 'IGST FINANCE CHARGES'), 'Bills & Utilities')
        self.assertEqual(brand_category('LATEFEE', 'LATE PAYMENT FEE'), 'Bills & Utilities')

    def test_statement_lines_infer_credit_for_cc_payments_but_not_late_fees(self):
        text = (
            '26/12/2026 BPPY CC PAYMENT 1,43,878.00\n'
            '26/12/2026 INFINITY PAYMENT RECEIVED 80,707.00\n'
            '26/12/2026 CRED CLUB PAYMENT 12,000.00\n'
            '26/12/2026 UPICC-26-12-2026 5,000.00\n'
            '26/12/2026 LATE PAYMENT FEE 1,300.00\n'
            '26/12/2026 SWIGGY INSTAMART 649.00\n'
        )
        lines = parse_statement_lines(text)
        by_amt = {ln.amount: ln for ln in lines}
        self.assertTrue(by_amt[Decimal('143878.00')].is_credit)
        self.assertTrue(by_amt[Decimal('80707.00')].is_credit)
        self.assertTrue(by_amt[Decimal('12000.00')].is_credit)
        self.assertTrue(by_amt[Decimal('5000.00')].is_credit)
        self.assertFalse(by_amt[Decimal('1300.00')].is_credit)
        self.assertFalse(by_amt[Decimal('649.00')].is_credit)

        self.assertTrue(_is_payment('INFINITY PAYMENT RECEIVED'))
        self.assertTrue(_is_payment('CHEQ DIGITAL PAYMENT'))
        self.assertTrue(_is_payment('BBPS CR'))
        self.assertTrue(_is_payment('HDFC AUTOPAY'))
        self.assertTrue(_is_payment('AUTOPAY PAYMENT RECEIVED'))
        self.assertFalse(_is_payment('LATE PAYMENT FEE'))
        self.assertFalse(_is_payment('REFUND CRED CASHBACK'))

    def test_statement_autopay_standing_instruction_and_dr_suffix_stay_debit(self):
        text = (
            '26/12/2026 NETFLIX AUTOPAY MUMBAI 649.00\n'
            '26/12/2026 APPLE STANDING INSTRUCTION 199.00\n'
            '26/12/2026 BPPY CC PAYMENT 1,000.00 Dr\n'
            '26/12/2026 AUTOPAY PAYMENT RECEIVED 15,000.00\n'
            '26/12/2026 AMAZON REFUND 499.00\n'
        )
        lines = parse_statement_lines(text)
        by_amt = {ln.amount: ln for ln in lines}
        self.assertFalse(by_amt[Decimal('649.00')].is_credit)
        self.assertFalse(by_amt[Decimal('199.00')].is_credit)
        self.assertFalse(by_amt[Decimal('1000.00')].is_credit)
        self.assertTrue(by_amt[Decimal('15000.00')].is_credit)
        self.assertTrue(by_amt[Decimal('499.00')].is_credit)

        self.assertFalse(_is_payment('NETFLIX AUTOPAY MUMBAI'))
        self.assertFalse(_is_payment('APPLE STANDING INSTRUCTION'))
        self.assertFalse(_is_payment('AMAZON REFUND'))
        self.assertTrue(_is_payment('AUTOPAY PAYMENT RECEIVED'))
        self.assertTrue(_is_payment('AMAZON PAY CC PAYMENT'))

    def test_amex_and_masked_cc_bill_vpas_normalize_and_classify_as_cc_bill(self):
        for raw in (
            'excc@hdfcbank',
            '*************excc@hdfcbank',
            'VPA *************excc@hdfcbank',
            'UPI · excc@hdfcbank',
            'amexcc@hdfcbank',
            'billpayamexcc@hdfcbank',
            'amex.bill@icici',
            'amexcard@hdfcbank',
            'amex@sc',
            'aebc123456789012345@sc',
            'aebc@sc',
            'hdfccc@hdfcbank',
            'icicicc@icici',
            'axiscc@axisbank',
        ):
            disp, key = normalize_merchant(raw)
            self.assertEqual((disp, key), ('Credit Card Bill', 'CREDITCARDPAYMENT'), raw)
            self.assertTrue(is_cc_bill_payment(raw, disp, key), raw)
            self.assertEqual(classify_upi_payee(raw, disp, key), 'CC_BILL', raw)

        # Stored legacy merchant_key EXCCHDFCBANK must also classify as CC_BILL
        self.assertTrue(is_cc_bill_payment('VPA *************excc@hdfcbank', 'UPI · excc@hdfcbank', 'EXCCHDFCBANK'))
        self.assertEqual(
            classify_upi_payee('VPA *************excc@hdfcbank', 'UPI · excc@hdfcbank', 'EXCCHDFCBANK'),
            'CC_BILL',
        )

        # Ordinary personal VPAs on @hdfcbank must NOT false-positive as CC_BILL
        for personal in ('alex@hdfcbank', 'rex@hdfcbank', '*****alex@hdfcbank'):
            self.assertFalse(is_cc_bill_payment(personal), personal)
            self.assertEqual(classify_upi_payee(personal), 'AMBIGUOUS_UPI', personal)

    def test_parse_instrument_bank_account_upi_paying_credit_card_stays_bank_account(self):
        # Exact HDFC Bank savings UPI alert paying an Amex credit card bill
        hdfc_upi_cc = (
            '❗ You have done a UPI txn. Check details!\n'
            'Dear Customer, Rs. 53000.00 has been debited from account **4689 to VPA '
            '*************excc@hdfcbank AMERICAN EXPRESS CREDIT CARD on 28-12-26. '
            'Your UPI transaction reference number is 636211223344.'
        )
        self.assertEqual(parse_instrument(hdfc_upi_cc), 'BANK_ACCOUNT')

        # HDFC NEFT from bank account towards a credit card
        hdfc_neft_cc = (
            'Rs. 42,500.00 debited from your HDFC Bank A/c XX4689 towards SBI Credit Card ending 1234.'
        )
        self.assertEqual(parse_instrument(hdfc_neft_cc), 'BANK_ACCOUNT')

        # Amex "Card account" payment received stays CREDIT_CARD
        amex_credit = (
            'Payment received on your Card account\n'
            'We have received your payment of Rs. 53,000.00 on your American Express Card account ending 2005.'
        )
        self.assertEqual(parse_instrument(amex_credit), 'CREDIT_CARD')

        # RuPay Credit Card UPI spend stays CREDIT_CARD
        rupay_cc = (
            'Dear Cardmember, Rs. 350.00 has been debited from your HDFC Bank RuPay Credit Card ending 1383 '
            'to VPA swiggy@icici on 28-12-26. Available credit limit: Rs. 2,00,000.'
        )
        self.assertEqual(parse_instrument(rupay_cc), 'CREDIT_CARD')


class SettlementOverhaulTests(TestCase):
    """End-to-end settlement, cashback-delta pairing, dedupe, and pipeline ordering tests."""

    def setUp(self):
        patcher = mock.patch('expenses.ai.ai_available', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.group = AccountGroup.objects.create(name='Settlement Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(
            username='settle_owner',
            password='pw-123456',
            user_type='PRIMARY',
            group=self.group,
            email='owner@example.com',
        )
        self.cats = categories_by_name(self.group)
        self.account = GmailAccount.objects.create(group=self.group, user=self.user, email='owner@gmail.com')
        self.account.refresh_token = 'rt'
        self.account.save()

        self.bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='4689', owner=self.user,
        )
        self.other_bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='ICICI Bank', last4='9911', owner=self.user,
        )
        self.card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='2555', owner=self.user,
        )

    def test_dec26_screenshot_cred_cashback_delta_pairs_and_excludes_from_spend(self):
        """Exact Dec 26 scenario: UPI · club@axisb ₹1,43,858 (bank 4689) vs HDFC Bank -₹1,43,878 (card 2555)."""
        # Simulate pre-existing bad state where AI had misclassified debit as Travel and flagged it
        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('143858.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='UPI · club@axisb',
            merchant_raw='VPA *****club@axisb',
            merchant_key='CLUBAXISB',
            category=self.cats['Travel'],
            category_source='AI',
            payment_source=self.bank,
            channel='UPI',
            source='EMAIL',
            is_flagged=True,
            flag_reasons=['Large travel spend'],
        )
        credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('143878.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='HDFC Bank',
            merchant_raw='HDFC Bank',
            merchant_key='HDFCBANK',
            category=self.cats['Credit Card Payment'],
            category_source='KEYWORD',
            payment_source=self.card,
            channel='OTHER',
            source='EMAIL',
        )
        # Also include the exact-amount ₹80,707 CC payment on the same day
        debit2 = Expense.objects.create(
            group=self.group,
            amount=Decimal('80707.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='CRED',
            merchant_raw='VPA *****club@axisb',
            merchant_key='CRED',
            payment_source=self.bank,
            channel='UPI',
            source='EMAIL',
        )
        credit2 = Expense.objects.create(
            group=self.group,
            amount=Decimal('80707.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='HDFC Bank',
            payment_source=self.card,
            channel='OTHER',
            source='EMAIL',
        )

        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 24))
        self.assertIn(debit.pk, settled)
        self.assertIn(debit2.pk, settled)

        debit.refresh_from_db()
        credit.refresh_from_db()
        debit2.refresh_from_db()
        credit2.refresh_from_db()

        self.assertEqual(debit.category.name, 'Credit Card Payment')
        self.assertEqual(debit.category_source, 'MATCH')
        self.assertFalse(debit.is_flagged)
        self.assertEqual(debit.review_reason, '')
        self.assertEqual(credit.paired_expense_id, debit.pk)
        self.assertEqual(credit.category.name, 'Credit Card Payment')

        self.assertEqual(debit2.category.name, 'Credit Card Payment')
        self.assertEqual(credit2.paired_expense_id, debit2.pk)

        # Spend for Dec 2026 must be ₹0 (neither ₹1,43,858 nor ₹80,707 counts as spend)
        summary = month_summary(self.group, 2026, 12)
        self.assertEqual(summary['total'], Decimal('0'))

    def test_weekend_neft_5_day_settlement_lag_pairs(self):
        self.assertGreaterEqual(SETTLE_WINDOW_DAYS, 5)
        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('42500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 18),  # Friday night
            merchant='NEFT HDFC Credit Card',
            merchant_raw='NEFT HDFC CREDIT CARD 2555',
            merchant_key='NEFTHDFCCREDITCARD',
            payment_source=self.bank,
            channel='IMPS',
            source='EMAIL',
        )
        credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('42500.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 23),  # Wednesday (5 days later)
            merchant='HDFC Bank',
            payment_source=self.card,
            channel='IMPS',
            source='EMAIL',
        )
        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 18))
        self.assertIn(debit.pk, settled)
        debit.refresh_from_db()
        credit.refresh_from_db()
        self.assertEqual(debit.category.name, 'Credit Card Payment')
        self.assertEqual(credit.paired_expense_id, debit.pk)

    def test_card_refund_never_pairs_with_same_amount_bank_debit(self):
        """A ₹500 Swiggy refund on CC must NOT pair with an unrelated ₹500 bank debit."""
        bank_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='Local Pharmacy',
            merchant_raw='UPI LOCAL PHARMACY',
            merchant_key='LOCALPHARMACY',
            category=self.cats['Bills & Utilities'],
            category_source='KEYWORD',
            payment_source=self.bank,
            channel='UPI',
            source='EMAIL',
        )
        card_refund = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 21),
            merchant='Swiggy',
            merchant_raw='REFUND SWIGGY',
            merchant_key='SWIGGY',
            category=self.cats['Refunds'],
            category_source='KEYWORD',
            payment_source=self.card,
            channel='CARD',
            source='EMAIL',
        )
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            statement_date=datetime.date(2026, 12, 15),
            due_date=datetime.date(2027, 1, 5),
            total_due=Decimal('5000.00'),
            is_paid=False,
        )

        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 18))
        self.assertNotIn(bank_debit.pk, settled)
        card_refund.refresh_from_db()
        self.assertIsNone(card_refund.paired_expense_id)

        # auto_track_statement_payments must also ignore card refunds
        auto_track_statement_payments(self.group)
        st.refresh_from_db()
        self.assertFalse(st.is_paid)
        self.assertIsNone(st.paid_amount)

    def test_third_party_bill_pay_receipt_deduplicates_against_bank_debit(self):
        """CRED confirmation receipt email + bank UPI debit email must collapse into ONE debit row."""
        # Case A: Bank debit arrives first, then CRED confirmation email arrives
        bank_parsed = ParsedTransaction(
            amount=Decimal('143858.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='CRED',
            merchant_raw='VPA *****club@axisb',
            merchant_key='CRED',
            instrument='BANK_ACCOUNT',
            channel='UPI',
            institution='HDFC Bank',
            last4='4689',
            reference='636011112222',
        )
        e1, created1 = build_expense(
            self.group, bank_parsed, source='EMAIL', message_id='msg-bank-1',
            subject='HDFC Bank UPI debit', dedupe_key='gm:msg-bank-1', cats=self.cats,
        )
        self.assertTrue(created1)

        cred_receipt_parsed = ParsedTransaction(
            amount=Decimal('143878.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='CRED',
            merchant_raw='CRED credit card bill payment',
            merchant_key='CRED',
            instrument='OTHER',
            channel='OTHER',
            institution='CRED',
            last4='',
        )
        e2, created2 = build_expense(
            self.group, cred_receipt_parsed, source='EMAIL', message_id='msg-cred-1',
            subject='Your HDFC Credit Card bill payment was successful', dedupe_key='gm:msg-cred-1', cats=self.cats,
        )
        self.assertFalse(created2)
        self.assertEqual(e2.pk, e1.pk)
        self.assertEqual(Expense.objects.filter(group=self.group, direction='DEBIT').count(), 1)

        # Case B: Reverse order — aggregator receipt arrives first, then real bank debit upgrades it
        cheq_receipt = ParsedTransaction(
            amount=Decimal('12050.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='Cheq',
            merchant_raw='Cheq CC Bill Payment',
            merchant_key='CHEQ',
            instrument='OTHER',
            channel='OTHER',
            institution='Cheq',
            last4='',
        )
        e3, created3 = build_expense(
            self.group, cheq_receipt, source='EMAIL', message_id='msg-cheq-1',
            subject='Cheq credit card payment receipt', dedupe_key='gm:msg-cheq-1', cats=self.cats,
        )
        self.assertTrue(created3)

        bank_cheq = ParsedTransaction(
            amount=Decimal('12000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='Cheq',
            merchant_raw='VPA cheq@axisb',
            merchant_key='CHEQ',
            instrument='BANK_ACCOUNT',
            channel='UPI',
            institution='HDFC Bank',
            last4='4689',
            reference='635499998888',
        )
        e4, created4 = build_expense(
            self.group, bank_cheq, source='EMAIL', message_id='msg-bank-2',
            subject='HDFC Bank UPI debit', dedupe_key='gm:msg-bank-2', cats=self.cats,
        )
        self.assertFalse(created4)
        self.assertEqual(e4.pk, e3.pk)
        e3.refresh_from_db()
        self.assertEqual(e3.payment_source_id, self.bank.pk)
        self.assertEqual(e3.amount, Decimal('12000.00'))
        self.assertEqual(e3.reference, '635499998888')

    def test_auto_track_statement_payments_heals_cashback_delta_and_preserves_record_card_payment(self):
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            statement_date=datetime.date(2026, 12, 10),
            due_date=datetime.date(2026, 12, 30),
            total_due=Decimal('143878.00'),
            is_paid=False,
        )
        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('143858.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='UPI · club@axisb',
            merchant_raw='VPA *****club@axisb',
            merchant_key='CLUBAXISB',
            category=self.cats['Travel'],
            category_source='AI',
            payment_source=self.bank,
            channel='UPI',
            source='EMAIL',
        )
        credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('143878.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='HDFC Bank',
            payment_source=self.card,
            category=self.cats['Transfers'],
            category_source='AI',
            source='EMAIL',
        )

        auto_track_statement_payments(self.group)
        st.refresh_from_db()
        debit.refresh_from_db()
        credit.refresh_from_db()

        self.assertTrue(st.is_paid)
        self.assertEqual(st.paid_amount, Decimal('143878.00'))
        self.assertEqual(debit.category.name, 'Credit Card Payment')
        self.assertEqual(debit.category_source, 'MATCH')
        self.assertEqual(credit.paired_expense_id, debit.pk)

        # Preserve record_card_payment() on another card when no Expense credits exist yet
        card2 = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='ICICI Bank', last4='7788', owner=self.user,
        )
        st2 = CardStatement.objects.create(
            group=self.group,
            payment_source=card2,
            statement_date=datetime.date(2026, 12, 10),
            due_date=datetime.date(2026, 12, 30),
            total_due=Decimal('25000.00'),
            is_paid=False,
        )
        record_card_payment(self.group, Decimal('25000.00'), '7788', 'ICICI Bank', datetime.date(2026, 12, 26))
        auto_track_statement_payments(self.group)
        st2.refresh_from_db()
        self.assertTrue(st2.is_paid)
        self.assertEqual(st2.paid_amount, Decimal('25000.00'))

    def test_statement_skip_line_settles_unpaired_bank_debit(self):
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            status='PARSED',
            statement_date=datetime.date(2026, 12, 28),
            due_date=datetime.date(2027, 1, 15),
            total_due=Decimal('50000.00'),
        )
        StatementLine.objects.create(
            statement=st,
            txn_date=datetime.date(2026, 12, 26),
            description='INFINITY PAYMENT RECEIVED',
            amount=Decimal('18500.00'),
            is_credit=True,
        )
        reconcile(st)
        self.assertEqual(st.lines.first().match_method, 'SKIP')

        # Bank debit paid ₹18,480 via CRED with ₹20 cashback; no card credit email arrived
        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('18480.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='CRED',
            merchant_raw='VPA *****club@axisb',
            merchant_key='CRED',
            payment_source=self.bank,
            channel='UPI',
            source='EMAIL',
        )
        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 24))
        self.assertIn(debit.pk, settled)
        debit.refresh_from_db()
        self.assertEqual(debit.category.name, 'Credit Card Payment')
        self.assertEqual(debit.category_source, 'MATCH')

    def test_post_ingest_runs_settlement_and_upi_triage_before_ai_categorise(self):
        """Ambiguous UPI · 9371@ybl ₹10 gets flagged UPI_AMBIGUOUS BEFORE AI, while CRED settles BEFORE AI."""
        kind1, exp_upi = ingest_email(
            self.account,
            'gm-upi-9371',
            'alerts@hdfcbank.net',
            'UPI transaction alert',
            'Dear Customer, Rs. 10.00 has been debited from account **4689 to VPA ******9371@ybl on 26-12-26.',
            RECEIVED_DEC26,
            cats=self.cats,
        )
        self.assertEqual(kind1, 'TXN')
        self.assertEqual(exp_upi.merchant, 'UPI · 9371@ybl')

        kind2, exp_cred = ingest_email(
            self.account,
            'gm-cred-143858',
            'alerts@hdfcbank.net',
            'UPI transaction alert',
            'Dear Customer, Rs. 1,43,858.00 has been debited from account **4689 to VPA *****club@axisb on 26-12-26.',
            RECEIVED_DEC26,
            cats=self.cats,
        )
        self.assertEqual(kind2, 'TXN')
        self.assertEqual(exp_cred.merchant, 'CRED')

        # Card credit email arrives for ₹1,43,878
        card_credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('143878.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='HDFC Bank',
            payment_source=self.card,
            category=self.cats['Credit Card Payment'],
            category_source='KEYWORD',
            source='EMAIL',
        )

        call_order: list[str] = []

        def _track(name, orig):
            def _wrapped(*args, **kwargs):
                call_order.append(name)
                return orig(*args, **kwargs)
            return _wrapped

        from . import categories as cat_mod
        from . import ingestion as ing_mod
        from . import statements as stmt_mod

        with (
            mock.patch.object(ing_mod, 'settle_internal_movements', side_effect=_track('settle', ing_mod.settle_internal_movements)),
            mock.patch.object(stmt_mod, 'auto_track_statement_payments', side_effect=_track('auto_track', stmt_mod.auto_track_statement_payments)),
            mock.patch.object(cat_mod, 'mark_ambiguous_upi_pending', side_effect=_track('triage_upi', cat_mod.mark_ambiguous_upi_pending)),
            mock.patch.object(cat_mod, 'ai_categorise_pending', side_effect=_track('ai_cat', cat_mod.ai_categorise_pending)),
        ):
            _post_ingest(self.group, datetime.date(2026, 12, 25), [exp_upi.pk, exp_cred.pk])

        self.assertEqual(call_order, ['settle', 'auto_track', 'triage_upi', 'ai_cat'])

        exp_upi.refresh_from_db()
        exp_cred.refresh_from_db()
        card_credit.refresh_from_db()

        # Ambiguous UPI ₹10 must be flagged for user triage, NOT silently hidden as Transfers
        self.assertEqual(exp_upi.review_reason, 'UPI_AMBIGUOUS')
        self.assertIsNone(exp_upi.category)

        # CRED ₹1,43,858 must be paired with ₹1,43,878 card credit and never flagged
        self.assertEqual(exp_cred.category.name, 'Credit Card Payment')
        self.assertEqual(exp_cred.category_source, 'MATCH')
        self.assertEqual(card_credit.paired_expense_id, exp_cred.pk)

    def test_analytics_credit_refunds_q_excludes_paired_and_card_issuer_credits(self):
        self.assertEqual(FIXED_CATEGORIES, ('Bills & Utilities', 'Subscriptions', 'Househelp'))

        debit = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26), merchant='CRED',
            category=self.cats['Credit Card Payment'], payment_source=self.bank, source='EMAIL',
        )
        # Uncategorised card issuer credit (even if category is None!) must NOT count as a refund
        issuer_credit = Expense.objects.create(
            group=self.group, amount=Decimal('5020.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26), merchant='HDFC Bank',
            category=None, payment_source=self.card, source='EMAIL',
        )
        # Paired credit leg must NOT count as a refund
        paired_credit = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26), merchant='Self Transfer',
            category=None, payment_source=self.other_bank, paired_expense=debit, source='EMAIL',
        )
        # Genuine Amazon Pay refund MUST count as a refund
        amazon_ps = PaymentSource.objects.create(
            group=self.group, kind='UPI', institution='Amazon Pay', last4='', owner=self.user,
        )
        real_refund = Expense.objects.create(
            group=self.group, amount=Decimal('205.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26), merchant='Amazon',
            category=self.cats['Refunds'], payment_source=amazon_ps, source='EMAIL',
        )

        refund_pks = set(Expense.objects.filter(group=self.group).filter(credit_refunds_q()).values_list('pk', flat=True))
        self.assertNotIn(issuer_credit.pk, refund_pks)
        self.assertNotIn(paired_credit.pk, refund_pks)
        self.assertIn(real_refund.pk, refund_pks)

    def test_gmail_ingested_bank_to_bank_self_transfer_settles_cleanly(self):
        """build_expense files non-refund bank transfer CREDITs as Transfers; settle_internal_movements still pairs them."""
        debit_parsed = ParsedTransaction(
            amount=Decimal('50000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 22),
            merchant='Atul K',
            merchant_raw='NEFT ATUL K',
            merchant_key='ATULK',
            instrument='BANK_ACCOUNT',
            channel='IMPS',
            institution='HDFC Bank',
            last4='4689',
        )
        credit_parsed = ParsedTransaction(
            amount=Decimal('50000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 22),
            merchant='Atul K',
            merchant_raw='NEFT ATUL K',
            merchant_key='ATULK',
            instrument='BANK_ACCOUNT',
            channel='IMPS',
            institution='ICICI Bank',
            last4='9911',
        )
        out_exp, _ = build_expense(
            self.group, debit_parsed, source='EMAIL', message_id='gm-xfer-out',
            subject='NEFT Debit', dedupe_key='gm:gm-xfer-out', cats=self.cats,
        )
        in_exp, _ = build_expense(
            self.group, credit_parsed, source='EMAIL', message_id='gm-xfer-in',
            subject='ICICI Bank Transaction Alert', dedupe_key='gm:gm-xfer-in', cats=self.cats,
        )
        # Confirm build_expense assigned Transfers (TRANSFER / KEYWORD) on the bank transfer credit
        self.assertEqual(in_exp.category.name, 'Transfers')
        self.assertEqual(in_exp.category_source, 'KEYWORD')

        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 20))
        self.assertIn(out_exp.pk, settled)
        out_exp.refresh_from_db()
        in_exp.refresh_from_db()
        self.assertEqual(out_exp.category.name, 'Transfers')
        self.assertEqual(out_exp.category_source, 'MATCH')
        self.assertEqual(in_exp.category.name, 'Transfers')
        self.assertEqual(in_exp.category_source, 'MATCH')
        self.assertEqual(in_exp.paired_expense_id, out_exp.pk)

    def test_pass1_does_not_pair_known_retail_debit_with_unrelated_bank_credit(self):
        """A ₹750 Swiggy UPI debit must NOT pair with an unrelated ₹750 credit into another bank account."""
        swiggy_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('750.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 24),
            merchant='Swiggy',
            merchant_raw='UPI SWIGGY',
            merchant_key='SWIGGY',
            category=self.cats['Eating Out'],
            category_source='KEYWORD',
            payment_source=self.bank,
            channel='UPI',
            source='EMAIL',
        )
        unrelated_credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('750.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 24),
            merchant='Friend Reimburse',
            merchant_raw='UPI FRIEND REIMBURSE',
            merchant_key='FRIENDREIMBURSE',
            category=self.cats['Refunds'],
            category_source='KEYWORD',
            payment_source=self.other_bank,
            channel='UPI',
            source='EMAIL',
        )
        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 22))
        self.assertNotIn(swiggy_debit.pk, settled)
        swiggy_debit.refresh_from_db()
        unrelated_credit.refresh_from_db()
        self.assertEqual(swiggy_debit.category.name, 'Eating Out')
        self.assertIsNone(unrelated_credit.paired_expense_id)

    def test_reconcile_does_not_skip_subscription_autopay_lines(self):
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            status='PARSED',
            statement_date=datetime.date(2026, 12, 28),
            due_date=datetime.date(2027, 1, 15),
            total_due=Decimal('848.00'),
        )
        parsed_lines = parse_statement_lines(
            '26/12/2026 NETFLIX AUTOPAY MUMBAI 649.00\n'
            '26/12/2026 APPLE STANDING INSTRUCTION 199.00\n'
        )
        StatementLine.objects.bulk_create([
            StatementLine(
                statement=st, txn_date=ln.txn_date, description=ln.description,
                amount=ln.amount, is_credit=ln.is_credit,
            )
            for ln in parsed_lines
        ])
        matched, added = reconcile(st)
        self.assertEqual((matched, added), (0, 2))
        self.assertFalse(st.lines.filter(match_method='SKIP').exists())
        added_exps = list(Expense.objects.filter(group=self.group, statement=st).order_by('amount'))
        self.assertEqual([e.amount for e in added_exps], [Decimal('199.00'), Decimal('649.00')])
        self.assertTrue(all(e.direction == 'DEBIT' for e in added_exps))

    def test_dec28_amex_53000_automated_email_sync_pairs_and_avoids_bogus_card_source(self):
        """Automated sync of HDFC bank UPI alert to excc@hdfcbank ₹53,000 + Amex Card credit ₹53,000."""
        amex_card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='American Express', last4='2005', owner=self.user,
        )
        received_dec28 = datetime.datetime(2026, 12, 28, 10, 0, tzinfo=datetime.timezone.utc)

        kind_deb, debit = ingest_email(
            self.account,
            'gm-hdfc-amex-53k',
            'alerts@hdfcbank.net',
            '❗ You have done a UPI txn. Check details!',
            (
                'Dear Customer, Rs. 53000.00 has been debited from account **4689 to VPA '
                '*************excc@hdfcbank on 28-12-26. Payment towards American Express Credit Card.'
            ),
            received_dec28,
            cats=self.cats,
        )
        self.assertEqual(kind_deb, 'TXN')
        self.assertIsNotNone(debit)
        # Must bind to existing HDFC BANK_ACCOUNT 4689 — NEVER create a bogus CREDIT_CARD 4689 source
        self.assertEqual(debit.payment_source_id, self.bank.pk)
        self.assertFalse(
            PaymentSource.objects.filter(group=self.group, kind='CREDIT_CARD', last4='4689').exists()
        )
        self.assertEqual(debit.merchant, 'Credit Card Bill')
        self.assertEqual(debit.merchant_key, 'CREDITCARDPAYMENT')
        self.assertEqual(debit.category.name, 'Credit Card Payment')

        credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('53000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28),
            merchant='Credit Card Bill Payment',
            merchant_raw='',
            merchant_key='',
            channel='CARD',
            payment_source=amex_card,
            category=self.cats['Credit Card Payment'],
            category_source='KEYWORD',
            source='EMAIL',
            email_subject='Payment received on your Card account',
        )

        _post_ingest(self.group, datetime.date(2026, 12, 26), [debit.pk, credit.pk])
        debit.refresh_from_db()
        credit.refresh_from_db()

        self.assertEqual(credit.paired_expense_id, debit.pk)
        self.assertEqual(debit.category.name, 'Credit Card Payment')
        self.assertEqual(debit.category_source, 'MATCH')
        self.assertEqual(debit.review_reason, '')
        self.assertFalse(debit.is_flagged)
        self.assertEqual(month_summary(self.group, 2026, 12)['total'], Decimal('0'))

    def test_dec28_amex_53000_user_transfers_and_misclassified_card_source_settle_cleanly(self):
        """Exact prod state: UPI · excc@hdfcbank ₹53k (USER Transfers, flagged, bogus CC 4689) + Amex 2005 credit."""
        bogus_hdfc_cc = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='4689', owner=self.user,
        )
        amex_card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='American Express', last4='2005', owner=self.user,
        )
        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('53000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 28),
            merchant='UPI · excc@hdfcbank',
            merchant_raw='VPA *************excc@hdfcbank',
            merchant_key='EXCCHDFCBANK',
            channel='UPI',
            payment_source=bogus_hdfc_cc,
            category=self.cats['Transfers'],
            category_source='USER',
            source='EMAIL',
            review_reason='UPI_AMBIGUOUS',
            is_flagged=True,
            flag_reviewed=False,
            flag_reasons=['High-value first-time payment of ₹53,000 via UPI credit card to an unfamiliar VPA address'],
            email_subject='❗ You have done a UPI txn. Check details!',
        )
        credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('53000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28),
            merchant='Credit Card Bill Payment',
            merchant_raw='',
            merchant_key='',
            channel='CARD',
            payment_source=amex_card,
            category=self.cats['Credit Card Payment'],
            category_source='KEYWORD',
            source='EMAIL',
            email_subject='Payment received on your Card account',
        )

        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 26))
        self.assertIn(debit.pk, settled)

        debit.refresh_from_db()
        credit.refresh_from_db()
        self.assertEqual(credit.paired_expense_id, debit.pk)
        # USER Transfers debit paired to a CREDIT_CARD credit upgrades cleanly to Credit Card Payment
        self.assertEqual(debit.category.name, 'Credit Card Payment')
        self.assertEqual(debit.category_source, 'MATCH')
        self.assertEqual(debit.review_reason, '')
        self.assertFalse(debit.is_flagged)
        self.assertEqual(debit.flag_reasons, [])

    def test_settle_internal_movements_pairs_manual_legs_without_stealing_manual_spend(self):
        """Manual transfer/CC-payment legs pair with email or manual twins, while manual SPEND stays untouched."""
        amex_card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='American Express', last4='2005', owner=self.user,
        )
        # Case A: MANUAL Transfers debit + EMAIL Amex credit
        m_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('53000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 28),
            merchant='UPI · excc@hdfcbank',
            merchant_raw='excc@hdfcbank',
            merchant_key='EXCCHDFCBANK',
            channel='UPI',
            payment_source=self.bank,
            category=self.cats['Transfers'],
            category_source='USER',
            source='MANUAL',
            is_flagged=True,
            flag_reviewed=False,
            flag_reasons=['Large payment'],
        )
        e_credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('53000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28),
            merchant='Credit Card Bill Payment',
            channel='CARD',
            payment_source=amex_card,
            category=self.cats['Credit Card Payment'],
            category_source='KEYWORD',
            source='EMAIL',
        )
        # Case B: EMAIL bank debit + MANUAL Amex credit
        e_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('12500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='UPI · excc@hdfcbank',
            merchant_raw='VPA *************excc@hdfcbank',
            merchant_key='EXCCHDFCBANK',
            channel='UPI',
            payment_source=self.bank,
            category=self.cats['Transfers'],
            category_source='USER',
            source='EMAIL',
        )
        m_credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('12500.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='Credit Card Bill Payment',
            channel='CARD',
            payment_source=amex_card,
            category=self.cats['Credit Card Payment'],
            category_source='USER',
            source='MANUAL',
        )
        # Case C: MANUAL SPEND debit must NEVER pair with a matching bank credit
        m_spend = Expense.objects.create(
            group=self.group,
            amount=Decimal('4500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 15),
            merchant='Local Carpenter',
            merchant_key='LOCALCARPENTER',
            payment_source=self.bank,
            category=self.cats['Shopping'],
            category_source='USER',
            source='MANUAL',
        )
        bank_credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('4500.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 15),
            merchant='Reimbursement',
            payment_source=self.other_bank,
            category=self.cats['Transfers'],
            category_source='USER',
            source='EMAIL',
        )

        settled = settle_internal_movements(self.group, datetime.date(2026, 12, 15))
        self.assertIn(m_debit.pk, settled)
        self.assertIn(e_debit.pk, settled)
        self.assertNotIn(m_spend.pk, settled)

        for obj in (m_debit, e_credit, e_debit, m_credit, m_spend, bank_credit):
            obj.refresh_from_db()

        self.assertEqual(e_credit.paired_expense_id, m_debit.pk)
        self.assertEqual(m_debit.category.name, 'Credit Card Payment')
        self.assertEqual(m_debit.category_source, 'MATCH')
        self.assertFalse(m_debit.is_flagged)

        self.assertEqual(m_credit.paired_expense_id, e_debit.pk)
        self.assertEqual(e_debit.category.name, 'Credit Card Payment')
        self.assertEqual(e_debit.category_source, 'MATCH')

        self.assertEqual(m_spend.category.name, 'Shopping')
        self.assertIsNone(bank_credit.paired_expense_id)

    def test_huf_and_household_member_bank_credit_files_as_transfers_not_refund_and_renders_muted(self):
        """Exact Dec 28 prod bug: ₹60,000 Atul Kumar Khetan credit on HDFC ••0824 must be Transfers, not -₹60,000 Refund."""
        self.user.first_name = 'Atul'
        self.user.last_name = 'Khetan'
        self.user.save(update_fields=['first_name', 'last_name'])

        huf_bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='0824', owner=self.user,
        )
        # Baseline genuine monthly spend of ₹80,000
        Expense.objects.create(
            group=self.group,
            amount=Decimal('80000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 15),
            merchant='BigBasket',
            merchant_key='BIGBASKET',
            category=self.cats['Groceries'],
            category_source='KEYWORD',
            payment_source=self.card,
            source='EMAIL',
        )
        # Incoming ₹60,000 deposit from Atul Kumar Khetan into HUF HDFC ••0824 (no debit leg exists)
        huf_parsed = ParsedTransaction(
            amount=Decimal('60000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28),
            merchant='Atul Kumar Khetan',
            merchant_raw='ATUL KUMAR KHETAN',
            merchant_key='ATULKUMARKHETAN',
            instrument='BANK_ACCOUNT',
            channel='OTHER',
            institution='HDFC Bank',
            last4='0824',
        )
        huf_credit, created = build_expense(
            self.group, huf_parsed, source='EMAIL', message_id='gm-huf-60k',
            subject='❗ New Deposit Alert: Check your A/c balance now!',
            dedupe_key='gm:gm-huf-60k', cats=self.cats,
        )
        self.assertTrue(created)
        self.assertEqual(huf_credit.category.name, 'Transfers')
        self.assertEqual(huf_credit.category.kind, 'TRANSFER')
        self.assertEqual(huf_credit.category_source, 'KEYWORD')
        self.assertFalse(huf_credit.is_credit_refund)

        # Explicit HUF label, generic NEFT/IMPS/P2P UPI bank credits, and investment returns -> Transfers
        for merchant, raw, key, chan, subj in (
            ('Atul Khetan HUF', 'ATUL KHETAN HUF', 'ATULKHETANHUF', 'IMPS', 'NEFT Deposit Alert'),
            ('Rahul Sharma', 'UPI/P2P/RAHUL SHARMA', 'RAHULSHARMA', 'UPI', 'UPI Credit Alert'),
            ('Priya Verma', 'IMPS CR PRIYA VERMA', 'PRIYAVERMA', 'IMPS', 'IMPS Credit Alert'),
            ('Grip Broking', 'Grip Broking Private Limited', 'GRIPBROKING', 'OTHER',
             "Congratulations! Your returns for investment in Navi Finserv Ltd May'27 are here"),
        ):
            c = Expense(
                group=self.group,
                amount=Decimal('5000.00'),
                direction='CREDIT',
                txn_date=datetime.date(2026, 12, 21),
                merchant=merchant,
                merchant_raw=raw,
                merchant_key=key,
                channel=chan,
                payment_source=huf_bank,
                email_subject=subj,
                source='EMAIL',
            )
            categorise_expense(c, self.cats)
            self.assertEqual(c.category.name, 'Transfers', merchant)
            self.assertEqual(c.category_source, 'KEYWORD', merchant)

        # Genuine bank refund (Amazon Pay Refund Voucher) STILL classifies as Refunds and nets spend
        amz_refund_parsed = ParsedTransaction(
            amount=Decimal('375.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 11),
            merchant='Unknown merchant',
            merchant_raw='',
            merchant_key='',
            instrument='BANK_ACCOUNT',
            channel='OTHER',
            institution='Amazon Pay',
            last4='',
        )
        amz_refund, _ = build_expense(
            self.group, amz_refund_parsed, source='EMAIL', message_id='gm-amz-ref-375',
            subject='Amazon has added a Refund Voucher to Your Account',
            dedupe_key='gm:gm-amz-ref-375', cats=self.cats,
        )
        self.assertEqual(amz_refund.category.name, 'Refunds')
        self.assertTrue(amz_refund.is_credit_refund)

        # Genuine bank refund from known SPEND brand (even without "refund" in subject) STILL gets Refunds
        for brand_name, brand_key in (
            ('Meesho', 'MEESHO'),
            ('Flipkart', 'FLIPKART'),
            ('Swiggy', 'SWIGGY'),
            ('Zomato', 'ZOMATO'),
            ('Blinkit', 'BLINKIT'),
            ('MakeMyTrip', 'MAKEMYTRIP'),
        ):
            brand_cr = Expense(
                group=self.group,
                amount=Decimal('450.00'),
                direction='CREDIT',
                txn_date=datetime.date(2026, 12, 18),
                merchant=brand_name,
                merchant_raw=brand_name,
                merchant_key=brand_key,
                payment_source=huf_bank,
                email_subject='HDFC Bank Deposit Alert',
                source='EMAIL',
            )
            categorise_expense(brand_cr, self.cats)
            self.assertEqual(brand_cr.category.name, 'Refunds', brand_name)

        # Explicit refund / cashback / reversal / chargeback / credit-note keywords -> Refunds
        for kw_subj in (
            'UPI Reversal credited to account',
            'Cashback credited to HDFC A/c',
            'Chargeback settled for txn',
            'Credit Note processed for order',
        ):
            kw_cr = Expense(
                group=self.group,
                amount=Decimal('150.00'),
                direction='CREDIT',
                txn_date=datetime.date(2026, 12, 19),
                merchant='Local Store',
                merchant_raw='LOCAL STORE',
                merchant_key='LOCALSTORE',
                payment_source=huf_bank,
                email_subject=kw_subj,
                source='EMAIL',
            )
            categorise_expense(kw_cr, self.cats)
            self.assertEqual(kw_cr.category.name, 'Refunds', kw_subj)

        # refund_of-linked bank credit (even with unknown merchant & no keywords) -> Refunds
        prior_debit = Expense.objects.create(
            group=self.group, amount=Decimal('900.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Local Boutique',
            merchant_key='LOCALBOUTIQUE', category=self.cats['Shopping'],
            payment_source=huf_bank, source='EMAIL',
        )
        linked_cr = Expense(
            group=self.group, amount=Decimal('900.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 12), merchant='Local Boutique',
            merchant_key='LOCALBOUTIQUE', payment_source=huf_bank,
            email_subject='New Deposit Alert', refund_of=prior_debit,
        )
        categorise_expense(linked_cr, self.cats)
        self.assertEqual(linked_cr.category.name, 'Refunds')

        # Uncategorised BANK_ACCOUNT credit (category=None, refund_of=None) is excluded from credit_refunds_q
        uncat_bank_cr = Expense.objects.create(
            group=self.group, amount=Decimal('10000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 22), merchant='Self Deposit',
            merchant_key='SELFDEPOSIT', payment_source=huf_bank,
            category=None, category_source='NONE',
        )
        self.assertFalse(uncat_bank_cr.is_credit_refund)

        # Monthly net spend = ₹80,000 + ₹900 - ₹375 = ₹80,525 (₹60,000 HUF credit & ₹10,000 uncat do NOT subtract!)
        summary = month_summary(self.group, 2026, 12)
        self.assertEqual(summary['total'], Decimal('80525.00'))
        self.assertEqual(summary['refunded_total'], Decimal('375.00'))
        self.assertEqual(summary['refund_count'], 1)

        refund_pks = set(Expense.objects.filter(group=self.group).filter(credit_refunds_q()).values_list('pk', flat=True))
        self.assertNotIn(huf_credit.pk, refund_pks)
        self.assertNotIn(uncat_bank_cr.pk, refund_pks)
        self.assertIn(amz_refund.pk, refund_pks)

        all_ref_pks = set(Expense.objects.filter(group=self.group).filter(all_refunds_q()).values_list('pk', flat=True))
        self.assertNotIn(huf_credit.pk, all_ref_pks)
        self.assertIn(amz_refund.pk, all_ref_pks)

        # Render home.html: HUF ₹60,000 renders muted ₹60,000 + Credited (NO green -₹60,000, NO Refund badge!)
        self.client.force_login(self.user)
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            resp = self.client.get(reverse('expenses_home') + '?m=2026-12')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertNotContains(resp, '-₹60,000')
        self.assertContains(resp, '₹60,000')
        self.assertContains(resp, '-₹375')
        # Isolate the Atul Kumar Khetan row HTML and verify Credited + Transfers + no Refund badge
        row_marker = f'data-exp-id="{huf_credit.pk}"'
        row_start = html.index(row_marker)
        row_end = html.index('data-exp-id=', row_start + len(row_marker))
        huf_row_html = html[row_start:row_end]
        self.assertIn('Atul Kumar Khetan', huf_row_html)
        self.assertIn('Transfers', huf_row_html)
        self.assertIn('Credited', huf_row_html)
        self.assertNotIn('>Refund<', huf_row_html)
        self.assertNotIn('replay</span>Refund', huf_row_html)
        self.assertNotIn('-₹60,000', huf_row_html)
        self.assertFalse(resp.context['payload'][str(huf_credit.pk)]['is_credit_refund'])
        self.assertTrue(resp.context['payload'][str(amz_refund.pk)]['is_credit_refund'])

    def test_unified_helpers_monthly_trend_reconcile_refunds_and_pipeline(self):
        """Regression tests for unified predicates, monthly_trend netting, reconcile_refunds guard, subs preload, and member cache."""
        from .analytics import monthly_trend
        from .categories import _is_household_member_or_huf_credit
        from .ingestion import build_expense, is_known_retail_merchant
        from .statements import reconcile_refunds, run_post_statement_pipeline

        # 1. Unified is_known_retail_merchant excludes Investments (fixes drift with _common & statements)
        zerodha_exp = Expense(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Zerodha', merchant_key='ZERODHA',
        )
        swiggy_exp = Expense(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Swiggy', merchant_key='SWIGGY',
        )
        self.assertFalse(is_known_retail_merchant(zerodha_exp))
        self.assertTrue(is_known_retail_merchant(swiggy_exp))

        # 2. monthly_trend nets refunded_amount consistently with month_summary
        Expense.objects.create(
            group=self.group, amount=Decimal('2000.00'), refunded_amount=Decimal('500.00'),
            direction='DEBIT', txn_date=datetime.date(2026, 12, 12),
            merchant='Amazon', merchant_key='AMAZON', category=self.cats['Shopping'],
        )
        trend = monthly_trend(self.group, 2026, 12, n=1, today=datetime.date(2026, 12, 28))
        self.assertEqual(trend['months'][0]['total'], Decimal('1500.00'))

        # 3. reconcile_refunds ignores paired_expense-linked credits
        orig_debit = Expense.objects.create(
            group=self.group, amount=Decimal('3000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 14), merchant='Local Shop', merchant_key='LOCALSHOP',
            category=self.cats['Shopping'], payment_source=self.card,
        )
        paired_cr = Expense.objects.create(
            group=self.group, amount=Decimal('3000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 15), merchant='Local Shop', merchant_key='LOCALSHOP',
            category=self.cats['Refunds'], payment_source=self.card, paired_expense=orig_debit,
        )
        self.assertEqual(reconcile_refunds(self.group), 0)
        paired_cr.refresh_from_db()
        self.assertIsNone(paired_cr.refund_of_id)

        # 4. build_expense accepts preloaded subs=[] without failing and respects contract
        parsed = ParsedTransaction(
            amount=Decimal('350.00'), direction='DEBIT', txn_date=datetime.date(2026, 12, 16),
            merchant='Swiggy', merchant_raw='SWIGGY', merchant_key='SWIGGY',
            instrument='CREDIT_CARD', channel='CARD', institution='HDFC Bank', last4='2555',
        )
        exp, created = build_expense(
            self.group, parsed, source='EMAIL', message_id='gm-subs-preload',
            dedupe_key='gm:gm-subs-preload', cats=self.cats, subs=[],
        )
        self.assertTrue(created)
        self.assertEqual(exp.category.name, 'Eating Out')

        # 5. run_post_statement_pipeline returns expected summary keys
        res = run_post_statement_pipeline(
            self.group, datetime.date(2026, 12, 1), has_new_expenses=False, track_payments=True,
        )
        self.assertEqual(
            set(res.keys()),
            {'refunds_linked', 'subs_linked', 'settled_ids', 'upi_triaged', 'ai_categorised'},
        )

        # 6. _is_household_member_or_huf_credit caches member tokens and invalidates on User.save()
        credit_check = Expense(
            group=self.group, amount=Decimal('1000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 20), merchant='Priya Sharma', merchant_raw='PRIYA SHARMA',
        )
        self.assertFalse(_is_household_member_or_huf_credit(credit_check))
        self.user.first_name = 'Priya'
        self.user.last_name = 'Sharma'
        self.user.save(update_fields=['first_name', 'last_name'])
        self.assertTrue(_is_household_member_or_huf_credit(credit_check))

