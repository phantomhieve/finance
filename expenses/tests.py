import base64
import datetime
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from tracker.models import AccountGroup, User

from . import crypto
from .anomaly import apply_flags, evaluate
from .emails import build_summary_context, recipients
from .gmail import GmailAuthError
from .models import (
    CardStatement, Expense, ExpenseCategory, GmailAccount, MerchantRule, PaymentSource, ProcessedEmail, StatementLine,
)
from .parsing import (
    brand_category, classify, mask_sensitive, normalize_merchant, parse_card_payment, parse_statement_lines,
    parse_statement_summary, parse_transaction,
)
from .services import (
    categories_by_name, fy_summary, learn_category, month_summary, monthly_trend, settle_internal_movements,
    subscription_summary,
)
from .ai.schemas import LineMatch
from .statements import due_reminders, find_duplicate, reconcile, record_card_payment, resolve_line
from .sync import ingest_email, sync_account

RECEIVED = datetime.datetime(2026, 3, 5, 10, 0, tzinfo=datetime.timezone.utc)

HDFC_CARD = ('alerts@hdfcbank.net', 'Alert : Update on your HDFC Bank Credit Card',
             'Dear Customer, Thank you for using your HDFC Bank Credit Card ending 8066 for Rs 1,249.00 at '
             'SWIGGY*INSTAMART on 04-03-2026 21:14:05. Authorization code:- 123456')
AXIS_UPI = ('alerts@axisbank.com', 'Debit transaction alert',
            'INR 450.00 debited from A/c no. XX4321 on 03-03-26 for UPI/P2M/412345678901/Zomato Ltd. '
            'Not you? Call 18001035577')
ICICI_CREDIT = ('alerts@icicibank.com', 'Transaction alert',
                'Dear Customer, Your account XX9876 has been credited with Rs 52,000.00 on 01-Mar-26 by NEFT '
                'from ACME CORP. Available balance: Rs 1,00,000')
OTP = ('alerts@hdfcbank.net', 'OTP', 'Your OTP for transaction of Rs 500.00 is 123456. Do not share.')
STATEMENT = ('statements@hdfcbank.net', 'Your HDFC Bank Credit Card Statement for March 2026',
             'Your statement for card ending 8066 is attached. Total Amount Due: Rs 32,450.00 '
             'Minimum Amount Due: Rs 1,630.00 Payment Due Date: 25 Mar 2026')
CARD_PAYMENT = ('alerts@hdfcbank.net', 'Payment received',
                'We have received payment of Rs 32,450.00 towards your HDFC Bank Credit Card ending 8066. Thank you.')
STATEMENT_TEXT = """04/03/2026 SWIGGY INSTAMART BANGALORE 1,249.00
06/03/2026 NETFLIX.COM MUMBAI 649.00
10/03/2026 PAYMENT RECEIVED - THANK YOU 20,000.00 Cr
Total Amount Due 32,450.00"""


class ParserTests(TestCase):
    def test_card_alert(self):
        self.assertEqual(classify(*HDFC_CARD), 'TXN')
        p = parse_transaction(*HDFC_CARD, RECEIVED)
        self.assertEqual(p.amount, Decimal('1249.00'))
        self.assertEqual(p.direction, 'DEBIT')
        self.assertEqual(p.txn_date, datetime.date(2026, 3, 4))
        self.assertEqual(p.txn_time, datetime.time(21, 14, 5))
        self.assertEqual((p.merchant, p.merchant_key), ('Swiggy Instamart', 'SWIGGYINSTAMART'))
        self.assertEqual((p.instrument, p.last4, p.institution), ('CREDIT_CARD', '8066', 'HDFC Bank'))

    def test_upi_debit(self):
        p = parse_transaction(*AXIS_UPI, RECEIVED)
        self.assertEqual((p.amount, p.merchant, p.channel, p.last4), (Decimal('450.00'), 'Zomato', 'UPI', '4321'))

    def test_credit(self):
        p = parse_transaction(*ICICI_CREDIT, RECEIVED)
        self.assertEqual((p.direction, p.amount, p.merchant), ('CREDIT', Decimal('52000.00'), 'Acme'))

    def test_merchant_payment_receipt_is_debit(self):
        gcloud = (
            'google-cloud-compliance@google.com',
            "Google Cloud Platform & APIs: We've received your payment for 01A311-DB1EF5-F7FAD9",
            "Thanks for your payment of Rs 500.00 for Google Cloud Platform. We have received your payment.",
        )
        self.assertEqual(classify(*gcloud), 'TXN')
        p = parse_transaction(*gcloud, RECEIVED)
        self.assertIsNotNone(p)
        self.assertEqual(p.direction, 'DEBIT')
        self.assertEqual(p.amount, Decimal('500.00'))

        airtel = (
            'airtel@airtel.com',
            "Here’s your Airtel payment receipt!",
            "Dear Customer, we have received your payment of Rs 529.82 towards your Airtel broadband bill. Thank you.",
        )
        self.assertEqual(classify(*airtel), 'TXN')
        p2 = parse_transaction(*airtel, RECEIVED)
        self.assertIsNotNone(p2)
        self.assertEqual(p2.direction, 'DEBIT')
        self.assertEqual(p2.amount, Decimal('529.82'))


    def test_otp_and_other_kinds(self):
        self.assertEqual(classify(*OTP), 'IGNORED')
        self.assertEqual(classify(*STATEMENT), 'STATEMENT')
        self.assertEqual(classify(*CARD_PAYMENT), 'CARD_PAYMENT')

    def test_statement_summary(self):
        s = parse_statement_summary(*STATEMENT)
        self.assertEqual((s.total_due, s.min_due), (Decimal('32450.00'), Decimal('1630.00')))
        self.assertEqual((s.due_date, s.last4), (datetime.date(2026, 3, 25), '8066'))

    def test_card_payment(self):
        self.assertEqual(parse_card_payment(*CARD_PAYMENT), (Decimal('32450.00'), '8066', 'HDFC Bank'))

    def test_statement_lines(self):
        lines = parse_statement_lines(STATEMENT_TEXT)
        self.assertEqual([ln.amount for ln in lines], [Decimal('1249.00'), Decimal('649.00'), Decimal('20000.00')])
        self.assertEqual([ln.is_credit for ln in lines], [False, False, True])

    def test_mask_sensitive(self):
        self.assertEqual(mask_sensitive('card 4111111111118066'), 'card XXXXXXXXXXXX8066')

    def test_short_brand_tokens_need_whole_words(self):
        self.assertEqual(normalize_merchant('RELIANCE JIO INFOCOMM'), ('Jio', 'JIO'))
        self.assertEqual(normalize_merchant('LIC OF INDIA')[1], 'LIC')
        for raw in ('SLICE CARD', 'TOYOTA SERVICE', 'BLUE TOKAI COFFEE'):
            display, key = normalize_merchant(raw)
            self.assertIsNone(brand_category(key, f'{display} {raw}'), raw)

    def test_alert_and_statement_share_merchant_key(self):
        self.assertEqual(normalize_merchant('SWIGGY*INSTAMART')[1], normalize_merchant('SWIGGY INSTAMART BLR')[1])


class CryptoTests(SimpleTestCase):
    def test_round_trip_and_tamper(self):
        token = crypto.encrypt('refresh-token-value')
        self.assertNotIn('refresh-token-value', token)
        self.assertEqual(crypto.decrypt(token), 'refresh-token-value')
        self.assertEqual(crypto.decrypt(token[:-4] + 'AAAA'), '')


class ExpenseTestCase(TestCase):
    def setUp(self):
        patcher = mock.patch('expenses.ai.ai_available', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.group = AccountGroup.objects.create(name='Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(username='atul', password='pw-123456', user_type='PRIMARY',
                                             group=self.group, email='atul@example.com', first_name='Atul')
        self.spouse = User.objects.create_user(username='riya', password='pw-123456', user_type='ACCOUNT_HOLDER',
                                               group=self.group, email='riya@example.com', first_name='Riya')
        self.cats = categories_by_name(self.group)
        self.account = GmailAccount.objects.create(group=self.group, user=self.user, email='testuser@gmail.com')
        self.account.refresh_token = 'rt'
        self.account.save()

    def email_expense(self, sample=HDFC_CARD, message_id='m1'):
        kind, expense = ingest_email(self.account, message_id, *sample, RECEIVED, cats=self.cats)
        return expense

    def add(self, amount, merchant, date, category=None, **kw):
        _, key = normalize_merchant(merchant)
        return Expense.objects.create(group=self.group, amount=Decimal(amount), merchant=merchant, merchant_key=key,
                                      txn_date=date, category=self.cats.get(category), source=kw.pop('source', 'EMAIL'),
                                      **kw)


class CategorisationTests(ExpenseTestCase):
    def test_brand_category_applied_on_import(self):
        e = self.email_expense()
        self.assertEqual(e.category.name, 'Groceries')
        self.assertEqual(e.category_source, 'KEYWORD')
        self.assertEqual(e.member, self.user)
        self.assertEqual(e.payment_source.last4, '8066')

    def test_learning_refiles_similar_and_applies_to_future(self):
        first = self.email_expense()
        second = self.email_expense(message_id='m2')
        shopping = self.cats['Shopping']
        refiled = learn_category(first, shopping, self.user, apply_to_similar=True)
        self.assertEqual(refiled, 1)
        second.refresh_from_db()
        self.assertEqual((second.category, second.category_source), (shopping, 'RULE'))
        rule = MerchantRule.objects.get(group=self.group, merchant_key='SWIGGYINSTAMART')
        self.assertEqual((rule.category, rule.source), (shopping, 'USER'))
        third = self.email_expense(message_id='m3')
        self.assertEqual((third.category, third.category_source), (shopping, 'RULE'))

    def test_learning_does_not_override_user_choices(self):
        first = self.email_expense()
        second = self.email_expense(message_id='m2')
        learn_category(second, self.cats['Kids'], self.user, apply_to_similar=False)
        learn_category(first, self.cats['Shopping'], self.user, apply_to_similar=True)
        second.refresh_from_db()
        self.assertEqual(second.category.name, 'Kids')

    def test_manual_category_change_on_ai_expense_does_not_mutate_other_ai_expenses(self):
        """When multiple expenses are categorized by AI, manually editing one expense
        must NOT update other expenses of the same merchant unless explicitly opted in."""
        e1 = self.email_expense(message_id='ai1')
        e2 = self.email_expense(message_id='ai2')
        e3 = self.email_expense(message_id='ai3')
        for e in (e1, e2, e3):
            e.category = self.cats['Eating Out']
            e.category_source = 'AI'
            e.save()

        kids = self.cats['Kids']
        # Default behavior: apply_to_similar=False
        refiled = learn_category(e1, kids, self.user)
        self.assertEqual(refiled, 0)

        e1.refresh_from_db()
        e2.refresh_from_db()
        e3.refresh_from_db()

        # e1 updated to Kids (USER)
        self.assertEqual(e1.category, kids)
        self.assertEqual(e1.category_source, 'USER')

        # e2 and e3 remain Eating Out (AI)
        self.assertEqual(e2.category, self.cats['Eating Out'])
        self.assertEqual(e2.category_source, 'AI')
        self.assertEqual(e3.category, self.cats['Eating Out'])
        self.assertEqual(e3.category_source, 'AI')

    def test_expense_edit_view_defaults_remember_to_false(self):
        """Editing an expense via the web UI without 'remember' checked must not touch other expenses."""
        from django.urls import reverse
        e1 = self.email_expense(message_id='edit1')
        e2 = self.email_expense(message_id='edit2')
        for e in (e1, e2):
            e.category = self.cats['Eating Out']
            e.category_source = 'AI'
            e.save()

        self.client.force_login(self.user)
        response = self.client.post(reverse('expense_edit', args=[e1.pk]), {
            'amount': str(e1.amount),
            'direction': e1.direction,
            'txn_date': e1.txn_date.isoformat(),
            'merchant': e1.merchant,
            'category': self.cats['Shopping'].pk,
        })
        self.assertEqual(response.status_code, 302)

        e1.refresh_from_db()
        e2.refresh_from_db()

        self.assertEqual(e1.category, self.cats['Shopping'])
        self.assertEqual(e1.category_source, 'USER')
        self.assertEqual(e2.category, self.cats['Eating Out'])
        self.assertEqual(e2.category_source, 'AI')

    def test_transfers_are_not_spend(self):
        self.add('1000', 'Swiggy', datetime.date(2026, 3, 2), 'Eating Out')
        self.add('50000', 'Zerodha', datetime.date(2026, 3, 3), 'Investments')
        self.add('20000', 'CRED', datetime.date(2026, 3, 4), 'Credit Card Payment')
        s = month_summary(self.group, 2026, 3)
        self.assertEqual(s['total'], Decimal('1000'))
        self.assertEqual(s['transfers'], Decimal('70000'))


class TrendTests(ExpenseTestCase):
    def test_month_in_progress_compares_to_same_day_last_month(self):
        self.add('1000', 'Swiggy', datetime.date(2026, 2, 3), 'Eating Out')
        self.add('9000', 'Croma', datetime.date(2026, 2, 20), 'Shopping')
        self.add('1500', 'Zomato', datetime.date(2026, 3, 2), 'Eating Out')
        s = month_summary(self.group, 2026, 3, today=datetime.date(2026, 3, 5))
        self.assertEqual(s['pace']['prev_to_date'], Decimal('1000'))
        self.assertEqual(s['pace']['delta'], Decimal('500'))
        self.assertEqual(s['pace']['projected'], Decimal('10500'))
        food = next(c for c in s['categories'] if c['name'] == 'Eating Out')
        self.assertEqual(food['delta'], Decimal('500'))
        self.assertIsNone(month_summary(self.group, 2026, 3, today=datetime.date(2026, 4, 2))['pace'])

    def test_day_to_day_figures_ignore_rent(self):
        self.add('30000', 'House Rent', datetime.date(2026, 3, 1), 'Bills & Utilities')
        for day in (2, 3):
            self.add('400', 'Zomato', datetime.date(2026, 3, day), 'Eating Out')
        s = month_summary(self.group, 2026, 3, today=datetime.date(2026, 4, 1))
        self.assertEqual(s['biggest'].merchant, 'Zomato')
        self.assertEqual(s['frequent']['merchant'], 'Zomato')
        self.assertEqual(s['per_day'], Decimal('800') / 31)

    def test_six_month_trend(self):
        self.add('1000', 'A', datetime.date(2025, 11, 5), 'Shopping')
        self.add('3000', 'B', datetime.date(2026, 2, 5), 'Shopping')
        self.add('500', 'C', datetime.date(2026, 3, 2), 'Shopping')
        trend = monthly_trend(self.group, 2026, 3, today=datetime.date(2026, 3, 10))
        self.assertEqual([m['label'] for m in trend['months']], ['Oct', 'Nov', 'Dec', 'Jan', 'Feb', 'Mar'])
        self.assertEqual(trend['months'][-1]['total'], Decimal('500'))
        self.assertTrue(trend['months'][-1]['partial'])
        self.assertEqual(trend['avg'], Decimal('2000'))

    def test_fy_summary_stack_and_previous_year(self):
        self.add('2000', 'A', datetime.date(2025, 5, 10), 'Shopping')
        self.add('3000', 'B', datetime.date(2026, 5, 10), 'Shopping')
        self.add('1000', 'C', datetime.date(2026, 6, 10), 'Groceries')
        s = fy_summary(self.group, 2026, today=datetime.date(2026, 6, 20))
        self.assertEqual(s['prev_total'], Decimal('2000'))
        self.assertEqual(s['prev_delta_pct'], 100)
        self.assertEqual(s['stack'][0]['label'], 'Shopping')
        self.assertEqual(s['stack'][0]['values'][1], 3000.0)
        shopping = s['categories'][0]
        self.assertEqual(shopping['avg_month'], Decimal('1500'))

    def test_fy_summary_subscriptions_month_wise(self):
        # Add subscription expenses in different months
        self.add('649', 'NETFLIX', datetime.date(2026, 4, 15), 'Subscriptions')
        self.add('649', 'Netflix Mumbai', datetime.date(2026, 5, 15), 'Subscriptions')
        self.add('119', 'SPOTIFY', datetime.date(2026, 4, 20), 'Subscriptions')
        self.add('1999', 'OpenAI ChatGPT', datetime.date(2026, 5, 2), 'Subscriptions')
        # Non-subscription expense should not be included
        self.add('2500', 'Grocery Mart', datetime.date(2026, 4, 5), 'Groceries')

        s = fy_summary(self.group, 2026, today=datetime.date(2026, 6, 1))
        subs = s['subscriptions']
        direct_subs = subscription_summary(self.group, 2026, today=datetime.date(2026, 6, 1))
        self.assertEqual(direct_subs['total'], subs['total'])
        self.assertTrue(subs['has_subscriptions'])
        self.assertEqual(subs['total'], Decimal('3416.00'))
        self.assertEqual(subs['count'], 4)
        self.assertEqual(subs['services_count'], 3)

        # April should have Netflix (649) + Spotify (119) = 768
        apr = next(m for m in subs['months'] if m['param'] == '2026-04')
        self.assertEqual(apr['total'], Decimal('768.00'))
        self.assertEqual(apr['count'], 2)
        apr_services = [it['service'] for it in apr['items']]
        self.assertIn('Netflix', apr_services)
        self.assertIn('Spotify', apr_services)

        # May should have Netflix (649) + OpenAI (1999) = 2648
        may = next(m for m in subs['months'] if m['param'] == '2026-05')
        self.assertEqual(may['total'], Decimal('2648.00'))
        self.assertEqual(may['count'], 2)

        # Services matrix
        svc_names = [svc['name'] for svc in subs['services']]
        self.assertIn('Netflix', svc_names)
        self.assertIn('OpenAI', svc_names)
        self.assertIn('Spotify', svc_names)

        netflix_svc = next(svc for svc in subs['services'] if svc['name'] == 'Netflix')
        self.assertEqual(netflix_svc['total'], Decimal('1298.00'))
        self.assertEqual(netflix_svc['count'], 2)
        self.assertEqual(netflix_svc['months_active'], 2)
        self.assertEqual(netflix_svc['icon'], 'tv')

        # Test view renders subscriptions section
        self.client.force_login(self.user)
        resp = self.client.get(reverse('expenses_year') + '?fy=2026')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Recurring Subscriptions')
        self.assertContains(resp, 'Service Cadence &amp; FY Spend Matrix')
        self.assertContains(resp, 'Netflix')
        self.assertContains(resp, 'Spotify')


class SettlementTests(ExpenseTestCase):
    def setUp(self):
        super().setUp()
        self.bank = PaymentSource.objects.create(group=self.group, kind='BANK_ACCOUNT', institution='Axis Bank', last4='4321')
        self.other_bank = PaymentSource.objects.create(group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='1111')
        self.card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')

    def test_bank_debit_paying_card_bill_is_not_spend(self):
        CardStatement.objects.create(group=self.group, payment_source=self.card, total_due=Decimal('28450'),
                                     statement_date=datetime.date(2026, 3, 1), due_date=datetime.date(2026, 3, 20))
        bill = self.add('28450', 'BillDesk HDFC', datetime.date(2026, 3, 18), payment_source=self.bank)
        self.assertEqual(settle_internal_movements(self.group, datetime.date(2026, 3, 1)), [bill.pk])
        bill.refresh_from_db()
        self.assertEqual((bill.category.name, bill.category_source), ('Credit Card Payment', 'MATCH'))
        self.assertEqual(month_summary(self.group, 2026, 3)['total'], Decimal('0'))

    def test_self_transfer_between_own_accounts(self):
        out = self.add('50000', 'Atul K', datetime.date(2026, 3, 5), payment_source=self.bank)
        into = self.add('50000', 'Atul K', datetime.date(2026, 3, 5), payment_source=self.other_bank, direction='CREDIT')
        settle_internal_movements(self.group, datetime.date(2026, 3, 1))
        out.refresh_from_db()
        into.refresh_from_db()
        self.assertEqual((out.category.name, into.category.name), ('Transfers', 'Transfers'))
        self.assertEqual(evaluate(out), [])

    def test_user_choice_and_card_spend_left_alone(self):
        CardStatement.objects.create(group=self.group, payment_source=self.card, total_due=Decimal('999'),
                                     statement_date=datetime.date(2026, 3, 1))
        mine = self.add('999', 'Amazon', datetime.date(2026, 3, 4), 'Shopping', payment_source=self.bank,
                        category_source='USER')
        on_card = self.add('999', 'Amazon', datetime.date(2026, 3, 4), 'Shopping', payment_source=self.card)
        self.assertEqual(settle_internal_movements(self.group, datetime.date(2026, 3, 1)), [])
        mine.refresh_from_db()
        on_card.refresh_from_db()
        self.assertEqual((mine.category.name, on_card.category.name), ('Shopping', 'Shopping'))

    def test_short_name(self):
        self.assertEqual(self.card.short_name, 'HDFC ••8066')
        self.card.nickname = 'Regalia'
        self.assertEqual(self.card.short_name, 'Regalia')


class AnomalyTests(ExpenseTestCase):
    def test_duplicate_charge(self):
        self.add('999', 'Amazon', datetime.date(2026, 3, 1), 'Shopping')
        dup = self.add('999', 'Amazon', datetime.date(2026, 3, 2), 'Shopping')
        self.assertTrue(any('double charge' in r for r in evaluate(dup)))

    def test_large_for_category(self):
        for day in range(1, 7):
            self.add('400', f'Cafe {day}', datetime.date(2026, 2, day), 'Eating Out')
        big = self.add('6000', 'Cafe X', datetime.date(2026, 3, 1), 'Eating Out')
        self.assertTrue(any('usual Eating Out' in r for r in evaluate(big)))

    def test_foreign_and_review_is_sticky(self):
        e = self.add('20', 'Steam', datetime.date(2026, 3, 1), 'Shopping', currency='USD')
        apply_flags(e)
        self.assertTrue(e.is_flagged)
        e.flag_reviewed = True
        e.save()
        apply_flags(e)
        self.assertTrue(e.flag_reviewed)

    def test_credits_never_flagged(self):
        e = self.add('90000', 'Acme', datetime.date(2026, 3, 1), direction='CREDIT')
        self.assertEqual(evaluate(e), [])


class ReconcileTests(ExpenseTestCase):
    def make_statement(self):
        card, _ = PaymentSource.objects.get_or_create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        st = CardStatement.objects.create(group=self.group, payment_source=card, status='PARSED',
                                          statement_date=datetime.date(2026, 3, 15),
                                          due_date=datetime.date(2026, 4, 2), total_due=Decimal('1898'))
        StatementLine.objects.bulk_create([
            StatementLine(statement=st, txn_date=ln.txn_date, description=ln.description, amount=ln.amount,
                          is_credit=ln.is_credit)
            for ln in parse_statement_lines(STATEMENT_TEXT)
        ])
        return st

    def test_matches_alerts_and_adds_missing(self):
        alert = self.email_expense()
        st = self.make_statement()
        self.assertEqual(reconcile(st), (1, 1))
        self.assertEqual(st.lines.get(amount=Decimal('1249.00')).matched_expense, alert)
        added = Expense.objects.get(group=self.group, source='STATEMENT')
        self.assertEqual((added.merchant, added.amount, added.category.name), ('Netflix', Decimal('649.00'), 'Subscriptions'))
        self.assertEqual(added.payment_source, alert.payment_source)
        self.assertEqual(reconcile(st), (1, 0))
        self.assertEqual(Expense.objects.filter(source='STATEMENT').count(), 1)

    def test_payment_marks_statement_paid(self):
        self.email_expense()
        st = self.make_statement()
        record_card_payment(self.group, Decimal('1898'), '8066', 'HDFC Bank', datetime.date(2026, 3, 30))
        st.refresh_from_db()
        self.assertTrue(st.is_paid)

    def test_auto_track_statement_payments_multi_part(self):
        from .statements import auto_track_statement_payments, upcoming_dues
        card, _ = PaymentSource.objects.get_or_create(group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='1383')
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
            statement_date=datetime.date(2026, 10, 5), due_date=datetime.date(2026, 10, 25),
            total_due=Decimal('20000.00'), is_paid=False,
        )
        # Part 1 payment: ₹8,000 credit on card
        Expense.objects.create(
            group=self.group, payment_source=card, direction='CREDIT', amount=Decimal('8000.00'),
            txn_date=datetime.date(2026, 10, 10), merchant='Credit Card Bill Payment',
        )
        auto_track_statement_payments(self.group)
        dues = upcoming_dues(self.group, datetime.date(2026, 10, 15))
        st.refresh_from_db()
        self.assertFalse(st.is_paid)
        self.assertEqual(st.paid_amount, Decimal('8000.00'))
        self.assertEqual(dues[0].remaining_due, Decimal('12000.00'))
        self.assertTrue(dues[0].is_partial)

        # Part 2 payment: ₹12,000 credit on card
        Expense.objects.create(
            group=self.group, payment_source=card, direction='CREDIT', amount=Decimal('12000.00'),
            txn_date=datetime.date(2026, 10, 18), merchant='Credit Card Bill Payment',
        )
        auto_track_statement_payments(self.group)
        dues2 = upcoming_dues(self.group, datetime.date(2026, 10, 19))
        st.refresh_from_db()
        self.assertTrue(st.is_paid)
        self.assertEqual(st.paid_amount, Decimal('20000.00'))
        self.assertEqual(len(dues2), 0)

    def test_due_reminders_windows(self):
        self.email_expense()
        st = self.make_statement()
        self.assertEqual(due_reminders(self.group, datetime.date(2026, 3, 28)), [(st, 5)])
        self.assertEqual(due_reminders(self.group, datetime.date(2026, 3, 29)), [])
        st.reminder_sent_on = datetime.date(2026, 4, 1)
        st.save()
        self.assertEqual(due_reminders(self.group, datetime.date(2026, 4, 1)), [])

    def test_duplicate_statement_sha_and_period(self):
        card, _ = PaymentSource.objects.get_or_create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        st1 = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
            pdf_sha256='sha256-sample-hash', statement_date=datetime.date(2026, 3, 15),
            period_end=datetime.date(2026, 3, 15),
        )
        st2 = CardStatement(group=self.group, payment_source=card, pdf_sha256='sha256-sample-hash')
        self.assertEqual(find_duplicate(st2), st1)

        # Same period_end on same card family
        st3 = CardStatement(group=self.group, payment_source=card, period_end=datetime.date(2026, 3, 15))
        self.assertEqual(find_duplicate(st3), st1)

    def test_reconcile_card_family_matching(self):
        # Create an alert under an auto-created card with the same last4
        alt_card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='8066', is_auto=True,
        )
        alert = Expense.objects.create(
            group=self.group, amount=Decimal('1249.00'), direction='DEBIT',
            merchant='Swiggy Instamart', merchant_key='SWIGGYINSTAMART',
            txn_date=datetime.date(2026, 3, 4), payment_source=alt_card, source='EMAIL',
        )
        st = self.make_statement()
        matched, added = reconcile(st)
        self.assertGreaterEqual(matched, 1)
        line = st.lines.get(amount=Decimal('1249.00'))
        self.assertEqual(line.matched_expense, alert)
        self.assertEqual(line.match_method, 'RULE')

    def test_reconcile_ai_matching_and_parking(self):
        card, _ = PaymentSource.objects.get_or_create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        # Existing expense from alert with different merchant spelling and slightly loose amount
        alert = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            merchant='Amazon Web Services', merchant_key='AWS',
            txn_date=datetime.date(2026, 3, 1), payment_source=card, source='EMAIL',
        )
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
            statement_date=datetime.date(2026, 3, 15),
        )
        line = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 3, 6),
            description='AMZN AWS CLOUD SERVICES', amount=Decimal('500.00'), is_credit=False,
        )

        # 1. Test AI confident match
        verdicts = {line.pk: LineMatch(line_id=line.pk, expense_id=alert.pk, confidence=0.95, reason='Amazon cloud service match')}
        with mock.patch('expenses.ai.match_statement_lines', return_value=verdicts):
            reconcile(st)
        line.refresh_from_db()
        self.assertEqual(line.matched_expense, alert)
        self.assertEqual(line.match_method, 'AI')
        self.assertFalse(line.needs_review)

        # 2. Reset and test AI ambiguous / low confidence -> parked for review
        line.matched_expense = None
        line.match_method = ''
        line.save()
        low_verdicts = {line.pk: LineMatch(line_id=line.pk, expense_id=alert.pk, confidence=0.5, reason='Unsure if same transaction')}
        with mock.patch('expenses.ai.match_statement_lines', return_value=low_verdicts):
            reconcile(st)
        line.refresh_from_db()
        self.assertTrue(line.needs_review)
        self.assertEqual(line.suggested_expense, alert)
        st.refresh_from_db()
        self.assertEqual(st.review_count, 1)

    def test_resolve_line(self):
        card, _ = PaymentSource.objects.get_or_create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        alert = Expense.objects.create(
            group=self.group, amount=Decimal('999.00'), direction='DEBIT',
            merchant='Hotstar', merchant_key='HOTSTAR',
            txn_date=datetime.date(2026, 3, 1), payment_source=card, source='EMAIL',
        )
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
            statement_date=datetime.date(2026, 3, 15),
        )
        line = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 3, 2),
            description='DISNEY+ HOTSTAR', amount=Decimal('999.00'), is_credit=False,
            needs_review=True, suggested_expense=alert,
        )
        st.review_count = 1
        st.save()

        # Link
        ok = resolve_line(line, 'link')
        self.assertTrue(ok)
        line.refresh_from_db()
        self.assertFalse(line.needs_review)
        self.assertEqual(line.matched_expense, alert)
        self.assertEqual(line.match_method, 'USER')
        st.refresh_from_db()
        self.assertEqual(st.review_count, 0)

        # Add as new
        line2 = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 3, 2),
            description='NEW EXPENSE ENTRY', amount=Decimal('350.00'), is_credit=False,
            needs_review=True, suggested_expense=alert,
        )
        ok2 = resolve_line(line2, 'add')
        self.assertTrue(ok2)
        line2.refresh_from_db()
        self.assertFalse(line2.needs_review)
        self.assertTrue(line2.was_added)
        self.assertIsNotNone(line2.matched_expense)
        self.assertEqual(line2.matched_expense.source, 'STATEMENT')

    def test_partial_payment_accumulation(self):
        st = self.make_statement()
        # First partial payment
        record_card_payment(self.group, Decimal('1000'), '8066', 'HDFC Bank', datetime.date(2026, 3, 20))
        st.refresh_from_db()
        self.assertFalse(st.is_paid)
        self.assertEqual(st.paid_amount, Decimal('1000'))

        # Second payment completing the total due
        record_card_payment(self.group, Decimal('898'), '8066', 'HDFC', datetime.date(2026, 3, 25))
        st.refresh_from_db()
        self.assertTrue(st.is_paid)
        self.assertEqual(st.paid_amount, Decimal('1898'))
        self.assertEqual(st.paid_at, datetime.date(2026, 3, 25))

    def test_resolve_line_enriches_orphan_expense(self):
        card, _ = PaymentSource.objects.get_or_create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        # Expense without payment source
        orphan = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            merchant='Uber', merchant_key='UBER',
            txn_date=datetime.date(2026, 3, 5), payment_source=None, source='MANUAL',
        )
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
            statement_date=datetime.date(2026, 3, 15),
        )
        line = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 3, 5),
            description='UBER TRIP', amount=Decimal('500.00'), is_credit=False,
            needs_review=True, suggested_expense=orphan,
        )
        ok = resolve_line(line, 'link')
        self.assertTrue(ok)
        orphan.refresh_from_db()
        self.assertEqual(orphan.payment_source, card)

    def test_duplicate_statement_paid_and_reconcile_views(self):
        card, _ = PaymentSource.objects.get_or_create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        orig = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
            statement_date=datetime.date(2026, 3, 15),
        )
        dup = CardStatement.objects.create(
            group=self.group, payment_source=card, status='DUPLICATE',
            duplicate_of=orig, statement_date=datetime.date(2026, 3, 15),
        )
        self.client.force_login(self.user)
        from django.urls import reverse

        # Toggle paid on the duplicate
        resp = self.client.post(reverse('expenses_statement_paid', kwargs={'pk': dup.pk}))
        self.assertEqual(resp.status_code, 302)
        orig.refresh_from_db()
        dup.refresh_from_db()
        self.assertTrue(orig.is_paid)
        self.assertTrue(dup.is_paid)

        # Reconcile on duplicate forwards to original
        resp = self.client.post(reverse('expenses_statement_reconcile', kwargs={'pk': dup.pk}))
        self.assertRedirects(resp, reverse('expenses_statement_detail', kwargs={'pk': orig.pk}))


def _gmail_message(sender, subject, body):
    data = base64.urlsafe_b64encode(body.encode()).decode().rstrip('=')
    return {'id': 'x', 'internalDate': '1772704800000', 'payload': {
        'mimeType': 'text/plain', 'body': {'data': data},
        'headers': [{'name': 'From', 'value': sender}, {'name': 'Subject', 'value': subject},
                    {'name': 'Date', 'value': 'Thu, 05 Mar 2026 10:00:00 +0000'}],
    }}


class SyncTests(ExpenseTestCase):
    def test_ingest_is_idempotent(self):
        self.email_expense()
        kind, expense = ingest_email(self.account, 'm1', *HDFC_CARD, RECEIVED, cats=self.cats)
        self.assertEqual((kind, expense), ('SEEN', None))
        self.assertEqual(Expense.objects.count(), 1)

    def test_otp_recorded_as_ignored(self):
        ingest_email(self.account, 'otp', *OTP, RECEIVED)
        self.assertEqual(ProcessedEmail.objects.get(message_id='otp').kind, 'IGNORED')
        self.assertFalse(Expense.objects.exists())

    def test_statement_email_creates_statement(self):
        ingest_email(self.account, 'st1', *STATEMENT, RECEIVED)
        st = CardStatement.objects.get(gmail_message_id='st1')
        self.assertEqual((st.status, st.total_due, st.payment_source.last4), ('BODY_ONLY', Decimal('32450.00'), '8066'))

    def test_soft_deleted_rows_are_not_reimported(self):
        e = self.email_expense()
        e.is_deleted = True
        e.save()
        ProcessedEmail.objects.all().delete()
        self.email_expense()
        self.assertEqual(Expense.objects.filter(is_deleted=False).count(), 0)

    @mock.patch('expenses.sync.GmailClient')
    def test_sync_account(self, client_cls):
        client = client_cls.return_value
        client.list_message_ids.return_value = ['a', 'b', 'c']
        client.get_message.side_effect = lambda mid: _gmail_message(*{'a': HDFC_CARD, 'b': AXIS_UPI, 'c': OTP}[mid])
        result = sync_account(self.account)
        self.assertEqual((result.transactions, result.ignored, result.complete), (2, 1, True))
        self.account.refresh_from_db()
        self.assertIsNotNone(self.account.last_synced_at)
        self.assertEqual(sync_account(self.account).transactions, 0)

    @mock.patch('expenses.sync.GmailClient')
    def test_revoked_token_deactivates(self, client_cls):
        client_cls.return_value.list_message_ids.side_effect = GmailAuthError('revoked')
        result = sync_account(self.account)
        self.account.refresh_from_db()
        self.assertFalse(self.account.is_active)
        self.assertTrue(self.account.needs_reconnect)
        self.assertEqual(result.error, 'revoked')

    @mock.patch('expenses.sync.GmailClient')
    def test_backfill_statements(self, client_cls):
        client = client_cls.return_value
        client.list_message_ids.return_value = ['st_msg_1']
        msg = {
            'id': 'st_msg_1', 'internalDate': '1772704800000',
            'payload': {
                'mimeType': 'multipart/mixed',
                'headers': [
                    {'name': 'From', 'value': STATEMENT[0]},
                    {'name': 'Subject', 'value': STATEMENT[1]},
                    {'name': 'Date', 'value': 'Thu, 05 Mar 2026 10:00:00 +0000'},
                ],
                'parts': [
                    {'mimeType': 'text/plain', 'body': {'data': base64.urlsafe_b64encode(STATEMENT[2].encode()).decode()}},
                    {'mimeType': 'application/pdf', 'filename': 'statement.pdf', 'body': {'attachmentId': 'att1'}},
                ],
            },
        }
        client.get_message.return_value = msg
        client.get_attachment.return_value = b'%PDF-mock-data'

        with mock.patch('expenses.statements.read_pdf') as mock_read:
            def fake_read(st, data, password=''):
                st.status = 'PARSED'
                st.line_count = 2
                st.matched_count = 1
                st.added_count = 1
                st.save()
            mock_read.side_effect = fake_read

            call_command('backfill_statements', since='2026-01-01', stdout=mock.MagicMock())
            st = CardStatement.objects.get(gmail_message_id='st_msg_1')
            self.assertEqual(st.status, 'PARSED')
            self.assertEqual(st.line_count, 2)


class ViewTests(ExpenseTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.expense = self.email_expense()

    def test_pages_render(self):
        for name, args in [('expenses_home', []), ('expenses_year', []), ('expenses_settings', []),
                           ('expenses_statements', [])]:
            resp = self.client.get(reverse(name, args=args))
            self.assertEqual(resp.status_code, 200, name)
        resp = self.client.get(reverse('expenses_home') + '?m=2026-03')
        self.assertContains(resp, 'Swiggy Instamart')

    def test_spouse_can_view_and_edit(self):
        self.client.force_login(self.spouse)
        self.assertEqual(self.client.get(reverse('expenses_home')).status_code, 200)
        resp = self.client.post(reverse('expense_edit', args=[self.expense.pk]), {
            'amount': '1249', 'direction': 'DEBIT', 'txn_date': '2026-03-04', 'merchant': 'Swiggy Instamart',
            'category': self.cats['Eating Out'].pk, 'remember': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        self.expense.refresh_from_db()
        self.assertEqual(self.expense.category_source, 'USER')

    def test_landlord_forbidden_and_feature_toggle(self):
        landlord = User.objects.create_user(username='ll', password='pw-123456', user_type='LANDLORD', group=self.group)
        self.client.force_login(landlord)
        self.assertEqual(self.client.get(reverse('expenses_home')).status_code, 403)
        self.client.force_login(self.user)
        self.group.config.feature_expenses = False
        self.group.config.save()
        self.assertEqual(self.client.get(reverse('expenses_home')).status_code, 404)

    def test_other_household_cannot_touch(self):
        other = AccountGroup.objects.create(name='Other')
        intruder = User.objects.create_user(username='x', password='pw-123456', user_type='PRIMARY', group=other)
        self.client.force_login(intruder)
        resp = self.client.post(reverse('expense_delete', args=[self.expense.pk]))
        self.assertEqual(resp.status_code, 404)

    def test_add_manual_and_learn(self):
        resp = self.client.post(reverse('expense_add'), {
            'amount': '300', 'direction': 'DEBIT', 'txn_date': '2026-03-06', 'merchant': 'Ramesh Dairy',
            'category': self.cats['Groceries'].pk, 'remember': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        e = Expense.objects.get(merchant='Ramesh Dairy')
        self.assertEqual((e.source, e.member, e.created_by), ('MANUAL', self.user, self.user))
        self.assertTrue(MerchantRule.objects.filter(merchant_key=e.merchant_key, source='USER').exists())

    def test_invalid_amount_rejected(self):
        self.client.post(reverse('expense_add'), {'amount': '-5', 'direction': 'DEBIT', 'txn_date': '2026-03-06',
                                                  'merchant': 'X'})
        self.assertFalse(Expense.objects.filter(merchant='X').exists())

    def test_delete_soft_for_imported_hard_for_manual(self):
        self.client.post(reverse('expense_delete', args=[self.expense.pk]))
        self.expense.refresh_from_db()
        self.assertTrue(self.expense.is_deleted)
        manual = self.add('100', 'Chai', datetime.date(2026, 3, 1), source='MANUAL')
        self.client.post(reverse('expense_delete', args=[manual.pk]))
        self.assertFalse(Expense.objects.filter(pk=manual.pk).exists())

    def test_review_flag(self):
        self.expense.is_flagged = True
        self.expense.save()
        self.client.post(reverse('expense_review', args=[self.expense.pk]))
        self.expense.refresh_from_db()
        self.assertTrue(self.expense.flag_reviewed)

    def test_gmail_callback_rejects_bad_state(self):
        session = self.client.session
        session['expenses_gmail_oauth_state'] = 'good'
        session.save()
        with mock.patch('expenses.views.gmail.exchange_code') as exchange:
            resp = self.client.get(reverse('expenses_gmail_callback'), {'state': 'bad', 'code': 'c'})
        self.assertRedirects(resp, reverse('expenses_settings'), fetch_redirect_response=False)
        exchange.assert_not_called()

    @mock.patch('expenses.views.gmail.revoke')
    def test_disconnect_keeps_expenses(self, revoke):
        self.client.post(reverse('expenses_gmail_disconnect', args=[self.account.pk]))
        revoke.assert_called_once()
        self.assertFalse(GmailAccount.objects.exists())
        self.assertTrue(Expense.objects.filter(pk=self.expense.pk).exists())

    def test_category_delete_uncategorises(self):
        cat = self.expense.category
        self.client.post(reverse('expenses_category_delete', args=[cat.pk]))
        self.expense.refresh_from_db()
        self.assertIsNone(self.expense.category)
        self.assertFalse(ExpenseCategory.objects.filter(pk=cat.pk).exists())

    def test_statement_detail_and_paid_toggle(self):
        st = CardStatement.objects.create(group=self.group, payment_source=self.expense.payment_source,
                                          due_date=datetime.date(2026, 4, 2), total_due=Decimal('1249'))
        self.assertEqual(self.client.get(reverse('expenses_statement_detail', args=[st.pk])).status_code, 200)
        self.client.post(reverse('expenses_statement_paid', args=[st.pk]))
        st.refresh_from_db()
        self.assertTrue(st.is_paid)

    def test_statement_line_resolve_view(self):
        st = CardStatement.objects.create(group=self.group, payment_source=self.expense.payment_source,
                                          due_date=datetime.date(2026, 4, 2), total_due=Decimal('1249'))
        line = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 3, 4),
            description='Test Resolve Line', amount=Decimal('500.00'), is_credit=False,
            needs_review=True, suggested_expense=self.expense,
        )
        st.review_count = 1
        st.save()

        # Link action
        resp = self.client.post(reverse('expenses_statement_line_resolve', args=[line.pk]), {'action': 'link'})
        self.assertRedirects(resp, reverse('expenses_statement_detail', args=[st.pk]))
        line.refresh_from_db()
        self.assertFalse(line.needs_review)
        self.assertEqual(line.matched_expense, self.expense)

        # Add action
        line2 = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 3, 4),
            description='Second Resolve Line', amount=Decimal('600.00'), is_credit=False,
            needs_review=True, suggested_expense=self.expense,
        )
        resp2 = self.client.post(reverse('expenses_statement_line_resolve', args=[line2.pk]), {'action': 'add'})
        self.assertRedirects(resp2, reverse('expenses_statement_detail', args=[st.pk]))
        line2.refresh_from_db()
        self.assertFalse(line2.needs_review)
        self.assertTrue(line2.was_added)


def _pdf(password=None, pages=1):
    import io
    from pypdf import PdfWriter
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    if password:
        writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class SecurityTests(ExpenseTestCase):
    def test_locked_statement_pdf_is_encrypted_at_rest(self):
        from .statements import read_pdf
        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        st = CardStatement.objects.create(group=self.group, payment_source=card)
        data = _pdf(password='ATUL0101')
        read_pdf(st, data)
        st.refresh_from_db()
        self.assertEqual(st.status, 'NEEDS_PASSWORD')
        self.assertNotIn(b'%PDF', bytes(st.pdf_blob))
        self.assertEqual(crypto.decrypt_bytes(st.pdf_blob), data)

    def test_pdf_page_cap(self):
        from .statements import MAX_PDF_PAGES, pdf_text
        with mock.patch('pypdf._page.PageObject.extract_text', return_value='x') as extract:
            pdf_text(_pdf(pages=MAX_PDF_PAGES + 5))
        self.assertEqual(extract.call_count, MAX_PDF_PAGES)

    def test_email_subject_is_masked(self):
        sample = (HDFC_CARD[0], 'Alert for card 4111111111118066', HDFC_CARD[2])
        e = self.email_expense(sample)
        self.assertNotIn('411111111111', e.email_subject)

    def _investment(self):
        return self.add('25000', 'Zerodha', datetime.date(2026, 3, 1), 'Investments')

    def test_spouse_cannot_see_investment_debits(self):
        inv = self._investment()
        self.client.force_login(self.spouse)
        page = self.client.get(reverse('expenses_home') + '?m=2026-03').content.decode()
        self.assertNotIn('Zerodha', page)
        resp = self.client.post(reverse('expense_delete', args=[inv.pk]))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(month_summary(self.group, 2026, 3, hide_investments=True)['transfers'], Decimal('0'))

    def test_primary_still_sees_investments(self):
        self._investment()
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse('expenses_home') + '?m=2026-03'), 'Zerodha')

    def test_household_email_leaves_out_investments(self):
        self._investment()
        ctx = build_summary_context(self.group, 2026, 3, with_ai=False)
        self.assertEqual(ctx['summary']['transfers'], Decimal('0'))


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class EmailTests(ExpenseTestCase):
    def test_summary_counts_only_mail_transactions(self):
        self.email_expense()
        self.add('5000', 'Cash to maid', datetime.date(2026, 3, 3), 'Househelp', source='MANUAL')
        ctx = build_summary_context(self.group, 2026, 3, with_ai=False)
        self.assertEqual(ctx['summary']['total'], Decimal('1249.00'))
        html = render_to_string('emails/expense_summary.html', ctx)
        self.assertIn('Swiggy Instamart', html)
        self.assertNotIn('Cash to maid', html)

    def test_foreign_flags_reach_the_email(self):
        e = self.add('20', 'OpenAI', datetime.date(2026, 3, 2), 'Subscriptions', currency='USD')
        apply_flags(e)
        ctx = build_summary_context(self.group, 2026, 3, with_ai=False)
        self.assertEqual(ctx['flagged'], [e])

    def test_recipients_are_household_members(self):
        self.assertEqual(recipients(self.group), ['atul@example.com', 'riya@example.com'])

    def test_summary_command_sends_with_flags(self):
        e = self.email_expense()
        e.is_flagged, e.flag_reasons = True, ['Possible double charge']
        e.save()
        call_command('send_expense_summary', month='2026-03', stdout=mock.MagicMock())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('1 to review', mail.outbox[0].subject)
        self.assertIn('Possible double charge', mail.outbox[0].alternatives[0][0])

    def test_reminder_command(self):
        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        today = datetime.date.today()
        st = CardStatement.objects.create(group=self.group, payment_source=card, total_due=Decimal('5000'),
                                          due_date=today + datetime.timedelta(days=1))
        with mock.patch('expenses.management.commands.expense_reminders.timezone.localdate', return_value=today):
            call_command('expense_reminders', stdout=mock.MagicMock())
            call_command('expense_reminders', stdout=mock.MagicMock())
        self.assertEqual(len(mail.outbox), 1)
        st.refresh_from_db()
        self.assertEqual(st.reminder_sent_on, today)


class ExpensesAITests(SimpleTestCase):
    def test_prompt_builders(self):
        from .ai.prompts import (
            build_categorise_prompt, build_extract_prompt,
            build_monthly_note_prompt, build_statement_prompt,
        )

        cat_prompt = build_categorise_prompt(
            [{'id': 1, 'merchant': 'Uber', 'amount': 250.0}],
            ['Travel', 'Eating Out'],
            [('Uber', 'Travel')],
        )
        self.assertIn('Allowed categories:', cat_prompt)
        self.assertIn('Travel', cat_prompt)
        self.assertIn('Uber', cat_prompt)

        ext_prompt = build_extract_prompt('Alert', 'A/c 12345678 debited by Rs 500')
        self.assertIn('Subject: Alert', ext_prompt)
        self.assertNotIn('12345678', ext_prompt)  # Sensitive account masked

        st_prompt = build_statement_prompt('01/03/2026 SWIGGY 500.00')
        self.assertIn('SWIGGY', st_prompt)

        note_prompt = build_monthly_note_prompt({'total_spend': 50000})
        self.assertIn('50000', note_prompt)

    @mock.patch('expenses.ai.runner.gateway.generate_structured')
    @mock.patch('expenses.ai.runner.ai_available', return_value=True)
    def test_categorise_runner(self, mock_avail, mock_gen):
        from .ai import CategoryBatch, CategoryChoice, categorise

        mock_gen.return_value = CategoryBatch(
            results=[CategoryChoice(id=42, category='Groceries', confidence=0.95)]
        )
        res = categorise(
            [{'id': 42, 'merchant': 'Blinkit', 'amount': 400.0}],
            ['Groceries', 'Travel'],
            [],
        )
        self.assertEqual(res, {42: ('Groceries', 0.95)})

    @mock.patch('expenses.ai.runner.gateway.generate_structured')
    @mock.patch('expenses.ai.runner.ai_available', return_value=True)
    def test_extract_transaction_runner(self, mock_avail, mock_gen):
        from .ai import ExtractedTxn, extract_transaction

        mock_gen.return_value = ExtractedTxn(
            is_transaction=True, amount=1249.0, merchant='Swiggy', direction='DEBIT'
        )
        res = extract_transaction('Swiggy Order', 'Debited INR 1249 for Swiggy')
        self.assertIsNotNone(res)
        self.assertEqual(res.amount, 1249.0)
        self.assertEqual(res.merchant, 'Swiggy')

    @mock.patch('expenses.ai.runner.gateway.generate_structured')
    @mock.patch('expenses.ai.runner.ai_available', return_value=True)
    def test_monthly_commentary_model_and_thinking(self, mock_avail, mock_gen):
        from pftracker.ai_gateway import TaskProfile, ai_config
        from .ai import MonthlyNote, monthly_commentary

        mock_gen.return_value = MonthlyNote(headline='Spend was high', observations=['Food was up'])
        res = monthly_commentary({'total_spend': 50000})
        self.assertIsNotNone(res)
        self.assertEqual(res['headline'], 'Spend was high')
        mock_gen.assert_called_once()
        _, kwargs = mock_gen.call_args
        self.assertEqual(kwargs.get('task'), TaskProfile.MONTHLY_EXPENSE_NOTE)
        self.assertIsNone(kwargs.get('model'))
        self.assertIsNone(kwargs.get('thinking_level'))

        cfg = ai_config.resolve(TaskProfile.MONTHLY_EXPENSE_NOTE, is_debug=False)
        self.assertEqual(cfg.model, 'gemini-3.8-flash')
        self.assertEqual(cfg.thinking_level, 'HIGH')

    @mock.patch('expenses.ai.runner.gateway.generate_structured')
    @mock.patch('expenses.ai.runner.ai_available', return_value=True)
    def test_categorise_deduplicates_merchants_and_heals_casing(self, mock_avail, mock_gen):
        from .ai import CategoryBatch, CategoryChoice, categorise

        # 50 items across only 2 canonical merchants -> should require ONLY 1 gateway call (not 2 batches of 40+10)
        items = [
            {'id': i, 'merchant': 'Swiggy   Instamart', 'amount': 300.0 + i, 'direction': 'DEBIT', 'channel': 'UPI'}
            for i in range(1, 31)
        ] + [
            {'id': i, 'merchant': 'UBER INDIA', 'amount': 250.0, 'direction': 'DEBIT', 'channel': 'CARD'}
            for i in range(31, 51)
        ]
        mock_gen.return_value = CategoryBatch(
            results=[
                CategoryChoice(id=1, category='groceries ', confidence=0.94),  # case/space mismatch healed
                CategoryChoice(id=31, category='Travel', confidence=0.91),
            ]
        )
        out = categorise(items, ['Groceries', 'Travel'], [])
        self.assertEqual(mock_gen.call_count, 1)
        self.assertEqual(len(out), 50)
        for i in range(1, 31):
            self.assertEqual(out[i], ('Groceries', 0.94))
        for i in range(31, 51):
            self.assertEqual(out[i], ('Travel', 0.91))

    @mock.patch('expenses.ai.runner.chunk_statement_text', return_value=['CHUNK_ONE', 'CHUNK_TWO', 'CHUNK_THREE'])
    @mock.patch('expenses.ai.runner.gateway.generate_structured')
    @mock.patch('expenses.ai.runner.ai_available', return_value=True)
    def test_extract_statement_lines_parallel_preserves_chunk_order(self, mock_avail, mock_gen, mock_chunks):
        import time as _time
        from .ai.runner import extract_statement_lines
        from .ai.schemas import ExtractedLine, ExtractedLines

        def fake_extract(schema, prompt, **kwargs):
            if "CHUNK_ONE" in prompt:
                _time.sleep(0.05)  # Slowest chunk finishes last, must still appear 1st!
                return ExtractedLines(lines=[ExtractedLine(date="2026-03-01", description="First", amount=100.0, is_credit=False)])
            if "CHUNK_TWO" in prompt:
                raise RuntimeError("Transient chunk 2 parse error")
            return ExtractedLines(lines=[ExtractedLine(date="2026-03-03", description="Third", amount=300.0, is_credit=False)])

        mock_gen.side_effect = fake_extract
        lines = extract_statement_lines("raw statement text")
        self.assertEqual([ln.description for ln in lines], ["First", "Third"])


class BrandKnowledgeTests(TestCase):
    def setUp(self):
        super().setUp()
        from .knowledge import ensure_seed_knowledge

        ensure_seed_knowledge()

    def test_seed_and_lookup(self):
        from .knowledge import ensure_seed_knowledge, lookup_brand
        from .models import BrandKnowledge

        ensure_seed_knowledge()
        self.assertTrue(BrandKnowledge.objects.filter(merchant_key='SWIGGY').exists())
        swiggy = lookup_brand('SWIGGY')
        self.assertIsNotNone(swiggy)
        self.assertEqual(swiggy[0], 'Swiggy')
        self.assertEqual(swiggy[1], 'Eating Out')
        self.assertEqual(swiggy[2], 'delivery_dining')
        self.assertEqual(lookup_brand('CLUBAXISB')[1], 'Credit Card Payment')
        self.assertEqual(lookup_brand('FIRSTCRY')[1], 'Kids')
        self.assertEqual(lookup_brand('IKEA')[1], 'Shopping')
        self.assertEqual(lookup_brand('CULTFIT')[1], 'Subscriptions')

    def test_ai_expansion(self):
        from .knowledge import lookup_brand, record_ai_brand

        entry = record_ai_brand(
            merchant_key='CHAIPOINT',
            display_name='Chai Point',
            category_name='Eating Out',
            icon='coffee',
            confidence=0.9,
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry.source, 'AI')

        looked_up = lookup_brand('CHAIPOINT')
        self.assertIsNotNone(looked_up)
        self.assertEqual(looked_up[0], 'Chai Point')
        self.assertEqual(looked_up[1], 'Eating Out')
        self.assertEqual(looked_up[2], 'coffee')

    def test_category_template_and_proxy(self):
        from .categories import DEFAULT_CATEGORIES
        from .knowledge import get_category_hue, get_category_icon, get_category_templates
        from .models import CategoryTemplate

        templates = get_category_templates()
        self.assertEqual(len(templates), 13)
        self.assertEqual(len(DEFAULT_CATEGORIES), 13)
        self.assertEqual(CategoryTemplate.objects.count(), 13)

        self.assertEqual(get_category_icon('Eating Out'), 'restaurant')
        self.assertEqual(get_category_hue('Eating Out'), 20)
        self.assertEqual(get_category_icon('Househelp'), 'cleaning_services')
        self.assertEqual(get_category_icon('Refunds'), 'replay')

    def test_keyword_knowledge_and_resolution(self):
        from .models import KeywordKnowledge
        from .parsing import brand_category, brand_icon

        self.assertFalse(KeywordKnowledge.objects.filter(keyword='ATM').exists())
        self.assertIsNone(brand_category('UNKNOWNXYZ', 'Payment for ATM cash'))
        self.assertTrue(KeywordKnowledge.objects.filter(keyword='MAID').exists())
        self.assertEqual(brand_category('UNKNOWNXYZ', 'Payment to Maid'), 'Househelp')
        self.assertEqual(brand_icon('UNKNOWNXYZ', 'Payment to Maid'), 'cleaning_services')

    def test_ensure_default_categories_populates_group(self):
        from tracker.models import AccountGroup
        from .categories import ensure_default_categories
        from .models import CategoryTemplate, ExpenseCategory

        grp = AccountGroup.objects.create(name='Knowledge Test Group')
        ensure_default_categories(grp)
        group_cats = ExpenseCategory.objects.filter(group=grp)
        self.assertEqual(group_cats.count(), CategoryTemplate.objects.count())


class ExpenseAuditCooldownTests(ExpenseTestCase):
    def test_audit_cooldown_allows_first_run(self):
        from .anomaly import audit_cooldown_status
        status = audit_cooldown_status(self.group)
        self.assertTrue(status['can_audit'])
        self.assertIsNone(status['latest_run'])

    def test_audit_cooldown_blocks_within_seven_days(self):
        import datetime
        from django.utils import timezone
        from .anomaly import audit_cooldown_status
        from .models import ExpenseAuditRun

        # Create an audit run 2 days ago
        two_days_ago = timezone.now() - datetime.timedelta(days=2)
        run = ExpenseAuditRun.objects.create(
            group=self.group,
            run_by=self.user,
            expenses_scanned=20,
            anomalies_flagged=1,
            flagged_ids=[101],
        )
        ExpenseAuditRun.objects.filter(pk=run.pk).update(created_at=two_days_ago)

        status = audit_cooldown_status(self.group)
        self.assertFalse(status['can_audit'])
        self.assertEqual(status['remaining_days'], 4)
        self.assertIsNotNone(status['next_available'])

    def test_audit_cooldown_allows_after_seven_days(self):
        import datetime
        from django.utils import timezone
        from .anomaly import audit_cooldown_status
        from .models import ExpenseAuditRun

        # Create an audit run 8 days ago
        eight_days_ago = timezone.now() - datetime.timedelta(days=8)
        run = ExpenseAuditRun.objects.create(
            group=self.group,
            run_by=self.user,
            expenses_scanned=20,
            anomalies_flagged=0,
        )
        ExpenseAuditRun.objects.filter(pk=run.pk).update(created_at=eight_days_ago)

        status = audit_cooldown_status(self.group)
        self.assertTrue(status['can_audit'])

    def test_ai_audit_view_enforces_cooldown(self):
        import datetime
        from django.urls import reverse
        from django.utils import timezone
        from .models import ExpenseAuditRun

        run = ExpenseAuditRun.objects.create(
            group=self.group,
            run_by=self.user,
            expenses_scanned=10,
            anomalies_flagged=0,
        )
        one_day_ago = timezone.now() - datetime.timedelta(days=1)
        ExpenseAuditRun.objects.filter(pk=run.pk).update(created_at=one_day_ago)

        self.client.force_login(self.user)
        # Attempt to run audit while cooldown is active
        response = self.client.post(reverse('expenses_ai_audit'))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn('?flagged=1', response.url)

        # Count of audit runs should still be 1 (no new run created)
        self.assertEqual(ExpenseAuditRun.objects.filter(group=self.group).count(), 1)


class RefundAndEmiTrackingTests(TestCase):
    def setUp(self):
        from tracker.models import AccountGroup, User
        self.group = AccountGroup.objects.create(name='Test Household')
        self.user = User.objects.create_user(username='tester', email='t@example.com', password='pw')
        self.group.members.add(self.user)
        self.card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='2555', owner=self.user,
        )

    def test_refund_matching_deducts_net_spend(self):
        from .analytics import month_summary
        from .models import Expense
        from .statements import reconcile_refunds

        # Purchase on Oct 16
        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('82954.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 10, 16),
            merchant='MakeMyTrip',
            merchant_key='MAKEMYTRIP',
            payment_source=self.card,
        )
        # Refund on Oct 7
        credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('82954.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 10, 7),
            merchant='MakeMyTrip',
            merchant_key='MAKEMYTRIP',
            payment_source=self.card,
        )

        linked = reconcile_refunds(self.group)
        self.assertEqual(linked, 1)

        debit.refresh_from_db()
        credit.refresh_from_db()

        self.assertEqual(credit.refund_of_id, debit.pk)
        self.assertEqual(debit.refunded_amount, Decimal('82954.00'))
        self.assertEqual(debit.refund_date, datetime.date(2026, 10, 7))
        self.assertTrue(debit.is_fully_refunded)
        self.assertEqual(debit.net_amount, Decimal('0.00'))
        self.assertFalse(debit.is_spend)

        # In month_summary, net spend should be 0, and refunded_total should be 82954
        summary = month_summary(self.group, 2026, 10)
        self.assertEqual(summary['total'], Decimal('0.00'))
        self.assertEqual(summary['gross_total'], Decimal('82954.00'))
        self.assertEqual(summary['refunded_total'], Decimal('82954.00'))
        self.assertEqual(summary['refund_count'], 1)

    def test_partial_refund_calculates_net_spend(self):
        from .analytics import month_summary
        from .models import Expense
        from .statements import reconcile_refunds

        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('1000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 10, 5),
            merchant='Meesho',
            merchant_key='MEESHO',
            payment_source=self.card,
        )
        Expense.objects.create(
            group=self.group,
            amount=Decimal('400.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 10, 10),
            merchant='Meesho',
            merchant_key='MEESHO',
            payment_source=self.card,
        )

        reconcile_refunds(self.group)
        debit.refresh_from_db()

        self.assertEqual(debit.refunded_amount, Decimal('400.00'))
        self.assertEqual(debit.net_amount, Decimal('600.00'))
        self.assertTrue(debit.is_spend)

        summary = month_summary(self.group, 2026, 10)
        self.assertEqual(summary['total'], Decimal('600.00'))
        self.assertEqual(summary['gross_total'], Decimal('1000.00'))

    def test_emi_parsing_and_analytics_grouping(self):
        from .analytics import month_summary
        from .models import Expense
        from .parsing import parse_emi_details

        p_info = parse_emi_details('OFFUS EMI,PRIN NB:03,XXXXXXXXXX9861 (Ref# 123)')
        self.assertTrue(p_info['is_emi'])
        self.assertEqual(p_info['component'], 'PRINCIPAL')
        self.assertEqual(p_info['installment_num'], 3)
        self.assertEqual(p_info['reference'], '9861')

        i_info = parse_emi_details('OFFUS EMI,INT NBR:03,XXXXXXXXXX9861 (Ref# 124)')
        self.assertTrue(i_info['is_emi'])
        self.assertEqual(i_info['component'], 'INTEREST')
        self.assertEqual(i_info['installment_num'], 3)

        v_info = parse_emi_details('EMI VIJAY SALES INDIA PRI')
        self.assertTrue(v_info['is_emi'])
        self.assertEqual(v_info['component'], 'PURCHASE')

        # Create EMI expense rows
        Expense.objects.create(
            group=self.group, amount=Decimal('3475.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 23), merchant='Loan ••9861 (Principal #3)',
            is_emi=True, emi_component='PRINCIPAL', emi_installment_num=3, emi_reference='9861',
            payment_source=self.card,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('395.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 23), merchant='Loan ••9861 (Interest #3)',
            is_emi=True, emi_component='INTEREST', emi_installment_num=3, emi_reference='9861',
            payment_source=self.card,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('83000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 19), merchant='Vijay Sales (EMI)',
            is_emi=True, emi_component='PURCHASE',
            payment_source=self.card,
        )

        summary = month_summary(self.group, 2026, 10)
        emi_data = summary['emi_summary']
        self.assertEqual(emi_data['count'], 3)
        self.assertEqual(len(emi_data['ongoing']), 1)
        # 3475 + 395 = 3870
        self.assertEqual(emi_data['ongoing'][0]['total'], Decimal('3870.00'))
        self.assertEqual(emi_data['monthly_commitment'], Decimal('3870.00'))
        # Initially total_installments is None, so pending is None
        self.assertIsNone(emi_data['ongoing'][0]['total_installments'])
        self.assertIsNone(emi_data['ongoing'][0]['pending_installments'])

        # Set tenure via view
        self.client.force_login(self.user)
        response = self.client.post(reverse('expense_set_emi_tenure'), {
            'ref': '9861',
            'total_installments': '12',
            'installment_num': '3',
        })
        self.assertEqual(response.status_code, 302)

        # Check that month_summary now reflects total & pending installments (12 - 3 = 9)
        summary2 = month_summary(self.group, 2026, 10)
        emi2 = summary2['emi_summary']['ongoing'][0]
        self.assertEqual(emi2['total_installments'], 12)
        self.assertEqual(emi2['pending_installments'], 9)

    def test_bppy_cc_payments_skipped_in_reconcile(self):
        from .models import CardStatement, StatementLine
        from .statements import _is_payment, reconcile

        self.assertTrue(_is_payment('BPPY CC PAYMENT DPXXXXXXXX3739S9aoA (Ref#STXXXXXXXXXXXXXXXXX6401)'))
        self.assertTrue(_is_payment('UPICC-26-09-2026-XXXXXXXX6139 +'))
        self.assertFalse(_is_payment('MAKEMYTRIP INDIA PVTNEW DELHI (Ref# VTXXXXXXXXXXXXXXXXX0134)'))
        self.assertFalse(_is_payment('AtlysMumbai (Ref# VTXXXXXXXXXXXXXXXXX0075)'))

        st = CardStatement.objects.create(
            group=self.group, payment_source=self.card, statement_date=datetime.date(2026, 10, 23),
            status='BODY_ONLY',
        )
        line = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 9, 25),
            description='BPPY CC PAYMENT DPXXXXXXXX3739S9aoA',
            amount=Decimal('50000.00'), is_credit=True,
        )
        reconcile(st)
        line.refresh_from_db()
        self.assertEqual(line.match_method, 'SKIP')
        self.assertFalse(line.was_added)
        self.assertIsNone(line.matched_expense)

    def test_toggle_emi_on_expense(self):
        from .forms import ExpenseForm

        e = Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 10, 15),
            merchant='Some Store',
            is_emi=True,
            emi_component='PURCHASE',
        )

        # Toggle is_emi off via form edit
        data = {
            'amount': '5000.00',
            'direction': 'DEBIT',
            'txn_date': '2026-10-15',
            'merchant': 'Some Store',
            'is_emi': False,
        }
        form = ExpenseForm(data, instance=e, group=self.group)
        self.assertTrue(form.is_valid())
        saved = form.save()
        self.assertFalse(saved.is_emi)

    def test_refunds_filter_excludes_credit_card_payments(self):
        # Create an actual refund
        refund = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 10, 10), merchant='Amazon Refund',
        )
        # Create a credit card bill payment credit receipt
        card_payment = Expense.objects.create(
            group=self.group, amount=Decimal('22958.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 10, 10), merchant='Credit Card Bill Payment',
            payment_source=self.card,
        )
        cats = categories_by_name(self.group)
        card_payment.category = cats.get('Credit Card Payment')
        card_payment.save()

        self.client.force_login(self.user)
        response = self.client.get(reverse('expenses_home') + '?m=2026-10&refunds=1')
        self.assertEqual(response.status_code, 200)
        items = [e for day in response.context['days'] for e in day['items']]
        self.assertIn(refund, items)
        self.assertNotIn(card_payment, items)

    def test_modular_refund_q_and_aggregation(self):
        from .analytics import all_refunds_q, credit_refunds_q, month_summary
        from .models import Expense

        refund_credit = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 10, 12), merchant='Amazon Return',
        )
        bill_credit = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 10, 12), merchant='Credit Card Bill Payment',
            payment_source=self.card,
        )
        self.card.kind = 'CREDIT_CARD'
        self.card.save()

        matched_credits = list(Expense.objects.filter(group=self.group).filter(credit_refunds_q()))
        self.assertIn(refund_credit, matched_credits)
        self.assertNotIn(bill_credit, matched_credits)

        all_matched = list(Expense.objects.filter(group=self.group).filter(all_refunds_q()))
        self.assertIn(refund_credit, all_matched)
        self.assertNotIn(bill_credit, all_matched)

        summary = month_summary(self.group, 2026, 10)
        self.assertIn('gross_total', summary)
        self.assertIn('refunded_total', summary)

    def test_expense_set_emi_tenure_security_and_validation(self):
        from .models import Expense
        exp = Expense.objects.create(
            group=self.group, amount=Decimal('1000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 1), merchant='EMI Test',
            is_emi=True, emi_reference='SEC99',
        )
        self.client.force_login(self.user)

        # 1. Open redirect attack attempt: should not redirect to external host
        resp = self.client.post(reverse('expense_set_emi_tenure'), {
            'ref': 'SEC99',
            'expense_id': str(exp.pk),
            'total_installments': '12',
            'installment_num': '2',
            'next': 'https://evil.com/phish',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn('evil.com', resp.url)
        self.assertTrue(resp.url.endswith(reverse('expenses_home')))

        # 2. Integer out of smallint bounds (e.g. 999999): should be rejected safely without 500 error
        resp = self.client.post(reverse('expense_set_emi_tenure'), {
            'ref': 'SEC99',
            'expense_id': str(exp.pk),
            'total_installments': '9999999',
            'installment_num': '9999999',
        })
        self.assertEqual(resp.status_code, 302)
        exp.refresh_from_db()
        self.assertNotEqual(exp.emi_total_installments, 9999999)

    def test_crypto_fernet_lru_caching(self):
        from .crypto import _fernet, decrypt, encrypt

        f1 = _fernet()
        f2 = _fernet()
        self.assertIs(f1, f2)
        token = encrypt('secret-payload')
        self.assertEqual(decrypt(token), 'secret-payload')

    def test_model_meta_indexes(self):
        from .models import CardStatement, Expense

        exp_index_names = [idx.name for idx in Expense._meta.indexes]
        self.assertIn('exp_grp_del_date_idx', exp_index_names)
        self.assertIn('exp_grp_emi_ref_idx', exp_index_names)

        st_index_names = [idx.name for idx in CardStatement._meta.indexes]
        self.assertIn('st_grp_paid_due_idx', st_index_names)
        self.assertIn('st_grp_status_idx', st_index_names)

    def test_partial_card_statement_payment_tracking(self):
        from .categories import categories_by_name
        from .models import CardStatement, Expense, PaymentSource
        from .statements import auto_track_statement_payments, upcoming_dues

        card2 = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='2555',
        )
        st = CardStatement.objects.create(
            group=self.group, payment_source=card2, total_due=Decimal('571780.00'),
            statement_date=datetime.date(2026, 9, 20), due_date=datetime.date(2026, 10, 10),
            is_paid=False,
        )

        cats = categories_by_name(self.group)
        transfer_cat = cats.get('Transfers')

        # Credit of 4.3L received on card2 on 26 Oct (today)
        credit = Expense.objects.create(
            group=self.group, amount=Decimal('430000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 10, 26), merchant='Unknown merchant',
            payment_source=card2, category=transfer_cat,
        )

        # Debit from bank of 4.3L
        Expense.objects.create(
            group=self.group, amount=Decimal('430000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 26), merchant='VPA club@axisb',
            category=transfer_cat,
        )

        auto_track_statement_payments(self.group)
        dues = upcoming_dues(self.group, today=datetime.date(2026, 10, 26))
        st.refresh_from_db()
        credit.refresh_from_db()

        self.assertEqual(st.paid_amount, Decimal('430000.00'))
        self.assertFalse(st.is_paid)
        self.assertEqual(len(dues), 1)
        self.assertTrue(dues[0].is_partial)
        self.assertEqual(dues[0].remaining_due, Decimal('141780.00'))
        self.assertEqual(credit.merchant, 'Credit Card Bill Payment')
        self.assertEqual(credit.category.name, 'Credit Card Payment')

        self.client.force_login(self.user)
        with mock.patch('expenses.views.timezone.localdate', return_value=datetime.date(2026, 10, 26)):
            response = self.client.get(reverse('expenses_home') + '?m=2026-10')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['total_dues_amount'], Decimal('141780.00'))
            self.assertNotContains(response, '>AI Audit</')
            # Only Leg 1 (DEBIT) is shown in the activity feed; Leg 2 (CREDIT) is collapsed into it
            feed_items = [e for day in response.context['days'] for e in day['items']]
            self.assertEqual(len(feed_items), 1)
            self.assertEqual(feed_items[0].direction, 'DEBIT')
            self.assertEqual(feed_items[0].paired_source, card2)

    def test_spouse_cannot_delete_or_rename_investments_category(self):
        from .categories import ensure_default_categories
        ensure_default_categories(self.group)
        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')
        spouse = User.objects.create_user(
            username='spouse_sec', email='s@example.com', password='pw',
            user_type='ACCOUNT_HOLDER', group=self.group,
        )
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.client.force_login(spouse)

        resp_del = self.client.post(reverse('expenses_category_delete', args=[inv_cat.pk]))
        self.assertEqual(resp_del.status_code, 404)
        self.assertTrue(ExpenseCategory.objects.filter(pk=inv_cat.pk).exists())

        resp_save = self.client.post(reverse('expenses_category_edit', args=[inv_cat.pk]), {
            'name': 'Renamed Inv', 'kind': 'TRANSFER',
        })
        self.assertEqual(resp_save.status_code, 404)
        inv_cat.refresh_from_db()
        self.assertEqual(inv_cat.name, 'Investments')

        # Spouse learning a category for a merchant must not re-file existing Investments transactions
        shopping_cat = ExpenseCategory.objects.get(group=self.group, name='Shopping')
        inv_exp = Expense.objects.create(
            group=self.group, amount=Decimal('50000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 1), merchant='Zerodha', merchant_key='ZERODHA',
            category=inv_cat, category_source='KEYWORD',
        )
        spouse_exp = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 2), merchant='Zerodha', merchant_key='ZERODHA',
            category=shopping_cat, category_source='NONE',
        )
        learn_category(spouse_exp, shopping_cat, spouse, apply_to_similar=True)
        inv_exp.refresh_from_db()
        self.assertEqual(inv_exp.category, inv_cat)







class EmiProjectionTests(ExpenseTestCase):
    def _emi(self, num, date, principal='3475.00', interest='395.00', total=None):
        for comp, amt in (('PRINCIPAL', principal), ('INTEREST', interest)):
            Expense.objects.create(
                group=self.group, amount=Decimal(amt), direction='DEBIT', txn_date=date,
                merchant=f'Loan ••9861 ({comp} #{num})', is_emi=True, emi_component=comp,
                emi_installment_num=num, emi_reference='9861', emi_total_installments=total,
            )

    def test_no_projection_without_tenure(self):
        from .emi import emi_projection
        self._emi(3, datetime.date(2026, 10, 23))
        plan = emi_projection(self.group, datetime.date(2026, 11, 1), datetime.date(2026, 11, 30),
                              today=datetime.date(2026, 11, 2))
        self.assertEqual(plan['items'], [])

    def test_setting_tenure_projects_following_months(self):
        from .emi import emi_projection
        self._emi(3, datetime.date(2026, 10, 23))
        self.client.force_login(self.user)
        self.client.post(reverse('expense_set_emi_tenure'),
                         {'ref': '9861', 'total_installments': '6', 'installment_num': '3'})
        today = datetime.date(2026, 11, 2)
        nov = emi_projection(self.group, datetime.date(2026, 11, 1), datetime.date(2026, 11, 30), today=today)
        self.assertEqual([(i['num'], i['date']) for i in nov['items']], [(4, datetime.date(2026, 11, 23))])
        self.assertEqual(nov['items'][0]['amount'], Decimal('3870.00'))
        self.assertEqual(nov['loans'][0]['paid'], 3)
        self.assertEqual(nov['loans'][0]['remaining'], 3)
        self.assertEqual(nov['loans'][0]['ends_on'], datetime.date(2027, 1, 23))
        self.assertEqual(nov['remaining_total'], Decimal('11610.00'))
        jan = emi_projection(self.group, datetime.date(2027, 1, 1), datetime.date(2027, 1, 31), today=today)
        self.assertEqual([i['num'] for i in jan['items']], [6])
        feb = emi_projection(self.group, datetime.date(2027, 2, 1), datetime.date(2027, 2, 28), today=today)
        self.assertEqual(feb['items'], [])  # tenure finished

    def test_real_debit_replaces_projection(self):
        from .emi import emi_projection
        self._emi(3, datetime.date(2026, 10, 23), total=6)
        self._emi(4, datetime.date(2026, 11, 23), total=6)
        today = datetime.date(2026, 11, 25)
        nov = emi_projection(self.group, datetime.date(2026, 11, 1), datetime.date(2026, 11, 30), today=today)
        self.assertEqual(nov['items'], [])
        dec = emi_projection(self.group, datetime.date(2026, 12, 1), datetime.date(2026, 12, 31), today=today)
        self.assertEqual([i['num'] for i in dec['items']], [5])

    def test_month_end_clamping(self):
        from .emi import _add_months
        self.assertEqual(_add_months(datetime.date(2026, 1, 31), 1), datetime.date(2026, 2, 28))

    def test_home_shows_upcoming_emi(self):
        self._emi(3, datetime.date(2026, 10, 23), total=6)
        self.client.force_login(self.user)
        resp = self.client.get(reverse('expenses_home') + '?m=2026-11')
        self.assertContains(resp, 'Credit Card EMIs')
        self.assertContains(resp, 'Loan ••9861')
        self.assertContains(resp, 'Installment #4 of 6')
        self.assertContains(resp, 'left to pay')
        self.assertContains(resp, '3/6 paid')


class ExpensesSecondFactorTests(ExpenseTestCase):
    def test_not_gated_without_vault_password(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('expenses_home')).status_code, 200)

    def test_gated_when_vault_password_set(self):
        self.group.set_portfolio_password('vault-pass')
        self.group.save()
        self.client.force_login(self.user)
        resp = self.client.get(reverse('expenses_home'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('portfolio_unlock'), resp['Location'])

    def test_unlock_then_access_then_expiry(self):
        self.group.set_portfolio_password('vault-pass')
        self.group.save()
        self.client.force_login(self.user)
        self.client.post(reverse('portfolio_unlock'), {'password': 'vault-pass', 'next': '/expenses/'})
        self.assertEqual(self.client.get(reverse('expenses_home')).status_code, 200)
        session = self.client.session
        session['portfolio_unlocked_at'] = session['portfolio_unlocked_at'] - 10 * 3600
        session.save()
        self.assertEqual(self.client.get(reverse('expenses_home')).status_code, 302)

    def test_xhr_gets_json_403_when_locked(self):
        self.group.set_portfolio_password('vault-pass')
        self.group.save()
        self.client.force_login(self.user)
        resp = self.client.post(reverse('expense_set_emi_tenure'), {}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(resp.json()['locked'])


class SessionLifetimeTests(SimpleTestCase):
    def test_sessions_are_persistent_30_days(self):
        from django.conf import settings
        self.assertEqual(settings.SESSION_COOKIE_AGE, 30 * 24 * 3600)
        self.assertFalse(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)


class StatementPaymentReconciliationAndOptimizationsTests(ExpenseTestCase):
    def test_auto_track_statement_payments_and_twin_debit_healing(self):
        from expenses.statements import auto_track_statement_payments, upcoming_dues
        from expenses.models import CardStatement, PaymentSource, ExpenseCategory, Expense

        card = PaymentSource.objects.create(
            group=self.group, institution="ICICI", nickname="Amazon Pay ICICI", kind="CREDIT_CARD", last4="5678"
        )
        cc_cat = ExpenseCategory.objects.get(group=self.group, name="Credit Card Payment")
        transfer_cat = ExpenseCategory.objects.get(group=self.group, name="Transfers")

        due_date = datetime.date.today() + datetime.timedelta(days=10)
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=card,
            statement_date=datetime.date.today() - datetime.timedelta(days=15),
            due_date=due_date,
            total_due=Decimal('12500.00'),
            is_paid=False,
        )

        # 1. Card credit (payment receipt on credit card)
        credit_txn = Expense.objects.create(
            group=self.group,
            payment_source=card,
            direction='CREDIT',
            amount=Decimal('12500.00'),
            txn_date=datetime.date.today(),
            category=transfer_cat,
        )

        # 2. Bank debit (twin payment from savings account)
        bank_source = PaymentSource.objects.create(group=self.group, institution="HDFC", nickname="HDFC Savings", kind="BANK_ACCOUNT", last4="9988")
        debit_txn = Expense.objects.create(
            group=self.group,
            payment_source=bank_source,
            direction='DEBIT',
            amount=Decimal('12500.00'),
            txn_date=datetime.date.today(),
            category=transfer_cat,
        )

        # Run reconciliation
        auto_track_statement_payments(self.group)

        st.refresh_from_db()
        self.assertTrue(st.is_paid)
        self.assertEqual(st.paid_amount, Decimal('12500.00'))

        # Check that categories were healed to 'Credit Card Payment'
        credit_txn.refresh_from_db()
        debit_txn.refresh_from_db()
        self.assertEqual(credit_txn.category, cc_cat)
        self.assertEqual(debit_txn.category, cc_cat)

        # Check upcoming_dues computation
        dues = upcoming_dues(self.group, today=datetime.date.today())
        # Since statement is fully paid, it should not be in unpaid dues
        self.assertNotIn(st.pk, [d.pk for d in dues])

    def test_upcoming_dues_partial_payment(self):
        from expenses.statements import upcoming_dues
        from expenses.models import CardStatement, PaymentSource

        card = PaymentSource.objects.create(
            group=self.group, institution="Axis", nickname="Axis Atlas", kind="CREDIT_CARD", last4="1122"
        )
        due_date = datetime.date.today() + datetime.timedelta(days=5)
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=card,
            due_date=due_date,
            total_due=Decimal('50000.00'),
            paid_amount=Decimal('20000.00'),
            is_paid=False,
        )

        dues = upcoming_dues(self.group, today=datetime.date.today())
        due_item = next((d for d in dues if d.pk == st.pk), None)
        self.assertIsNotNone(due_item)
        self.assertEqual(due_item.remaining_due, Decimal('30000.00'))
        self.assertTrue(due_item.is_partial)


class ExpensesSecurityHardeningTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        from .categories import ensure_default_categories
        cache.clear()
        self.group = AccountGroup.objects.create(name="ExpSecGroup")
        self.group.config.feature_expenses = True
        self.group.config.save()
        ensure_default_categories(self.group)
        self.primary = User.objects.create_user(
            username="exp_primary", password="pw", user_type="PRIMARY", group=self.group
        )
        self.spouse = User.objects.create_user(
            username="exp_spouse", password="pw", user_type="ACCOUNT_HOLDER", group=self.group
        )

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def test_crypto_fails_closed_in_prod_when_secret_key_is_weak(self):
        with mock.patch.dict('os.environ', {'EXPENSES_ENCRYPTION_KEY': ''}, clear=False):
            with override_settings(DEBUG=False, SECRET_KEY='django-insecure-short'):
                with self.assertRaises(RuntimeError):
                    crypto._fernet()
            with override_settings(DEBUG=False, SECRET_KEY='short'):
                with self.assertRaises(RuntimeError):
                    crypto._fernet()

    def test_spouse_investment_isolation_across_analytics_emi_and_tenure(self):
        from .emi import emi_projection
        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')
        shop_cat = ExpenseCategory.objects.get(group=self.group, name='Shopping')

        # Previous month investment + shopping
        Expense.objects.create(
            group=self.group, amount=Decimal('500000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 9, 15), merchant='Zerodha SIP', category=inv_cat,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 9, 15), merchant='Amazon', category=shop_cat,
        )
        # Current month investment EMI + shopping
        inv_emi = Expense.objects.create(
            group=self.group, amount=Decimal('25000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 5), merchant='Investment Loan EMI',
            category=inv_cat, is_emi=True, emi_reference='INVEMI01',
            emi_installment_num=1, emi_total_installments=12,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('4000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 5), merchant='Flipkart', category=shop_cat,
        )

        summary_hidden = month_summary(
            self.group, 2026, 10, today=datetime.date(2026, 10, 31), hide_investments=True
        )
        self.assertEqual(summary_hidden['prev_total'], Decimal('5000.00'))
        self.assertEqual(summary_hidden['total'], Decimal('4000.00'))

        trend_hidden = monthly_trend(
            self.group, 2026, 10, n=2, today=datetime.date(2026, 10, 31), hide_investments=True
        )
        totals_by_month = {row['month']: row['total'] for row in trend_hidden['months']}
        self.assertEqual(totals_by_month.get(9), Decimal('5000.00'))
        self.assertEqual(totals_by_month.get(10), Decimal('4000.00'))

        from .emi import emi_schedules
        sched_hidden = emi_schedules(self.group, today=datetime.date(2026, 10, 15), hide_investments=True)
        self.assertEqual(sched_hidden, [])
        proj_hidden = emi_projection(
            self.group,
            datetime.date(2026, 10, 1),
            datetime.date(2026, 12, 31),
            today=datetime.date(2026, 10, 15),
            hide_investments=True,
        )
        self.assertEqual(proj_hidden['items'], [])

        # Spouse cannot mutate EMI tenure on an Investments EMI (returns 404)
        self.client.force_login(self.spouse)
        resp = self.client.post(reverse('expense_set_emi_tenure'), {
            'ref': 'INVEMI01',
            'expense_id': str(inv_emi.pk),
            'total_installments': '6',
            'installment_num': '2',
        })
        self.assertEqual(resp.status_code, 404)
        inv_emi.refresh_from_db()
        self.assertEqual(inv_emi.emi_total_installments, 12)

    def test_statement_unlock_rate_limiting_and_password_preservation(self):
        card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='7788'
        )
        card.statement_password = 'GoodCardPass1!'
        card.save()
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='NEEDS_PASSWORD',
            pdf_blob=crypto.encrypt_bytes(b'%PDF-1.4 encrypted dummy'),
        )

        self.client.force_login(self.primary)
        # 5 wrong attempts must NOT overwrite card.statement_password and must lock out on 6th attempt
        with mock.patch('expenses.views.read_pdf', return_value=(None, True)):
            for _ in range(5):
                self.client.post(reverse('expenses_statement_unlock', args=[st.pk]), {
                    'password': 'WrongGuess!',
                    'save_password': '1',
                })

        card.refresh_from_db()
        self.assertEqual(card.statement_password, 'GoodCardPass1!')

        # 6th attempt is rate-limited before read_pdf is even called
        with mock.patch('expenses.views.read_pdf') as mocked_read:
            resp = self.client.post(reverse('expenses_statement_unlock', args=[st.pk]), {
                'password': 'GoodCardPass1!',
            })
            self.assertEqual(resp.status_code, 302)
            mocked_read.assert_not_called()

    def test_gmail_oauth_callback_rejects_expired_and_cross_user_state(self):
        import time as _time
        self.client.force_login(self.primary)

        # 1. Expired state (> 600s old)
        session = self.client.session
        session['expenses_gmail_oauth_state'] = {
            'state': 'valid-token-123',
            'uid': self.primary.pk,
            'ts': _time.time() - 700,
        }
        session.save()
        with mock.patch('expenses.views.gmail.exchange_code') as exchange:
            resp = self.client.get(reverse('expenses_gmail_callback'), {'state': 'valid-token-123', 'code': 'abc'})
            self.assertEqual(resp.status_code, 302)
            exchange.assert_not_called()

        # 2. Cross-user state (initiated by another user_id)
        session = self.client.session
        session['expenses_gmail_oauth_state'] = {
            'state': 'valid-token-456',
            'uid': self.spouse.pk,
            'ts': _time.time(),
        }
        session.save()
        with mock.patch('expenses.views.gmail.exchange_code') as exchange:
            resp = self.client.get(reverse('expenses_gmail_callback'), {'state': 'valid-token-456', 'code': 'abc'})
            self.assertEqual(resp.status_code, 302)
            exchange.assert_not_called()


class EmiFalsePositiveTests(ExpenseTestCase):
    def test_email_upsell_footers_do_not_trigger_emi(self):
        from .parsing import parse_emi_details

        hdfc_promo = (
            'alerts@hdfcbank.net',
            'Alert : Update on your HDFC Bank Credit Card',
            'Dear Customer, Thank you for using your HDFC Bank Credit Card ending 8066 for Rs 1,249.00 at '
            'AMAZON PAY INDIA on 04-10-2026 14:20:00. Convert this transaction into SmartEMI at attractive interest rates. '
            'Click https://hdfcbk.io/smartemi to know more. T&C apply.',
        )
        p1 = parse_transaction(*hdfc_promo, RECEIVED)
        self.assertIsNotNone(p1)
        self.assertFalse(p1.is_emi)
        self.assertEqual(p1.emi_component, '')
        e1 = self.email_expense(hdfc_promo, message_id='emi_promo_1')
        self.assertFalse(e1.is_emi)
        self.assertEqual(e1.category.name if e1.category else '', 'Shopping')

        sbi_promo = (
            'onlinesbicard@sbicard.com',
            'Transaction Alert for SBI Card',
            'Rs. 4,500.00 spent on SBI Credit Card XX4321 at MYNTRA on 05-10-26. '
            'Convert your purchase into Flexipay in 3 easy steps! Avail attractive interest rate.',
        )
        p2 = parse_transaction(*sbi_promo, RECEIVED)
        self.assertIsNotNone(p2)
        self.assertFalse(p2.is_emi)

        no_cost_promo = (
            'credit_cards@icicibank.com',
            'Transaction alert for ICICI Credit Card',
            'Your ICICI Bank Credit Card XX1111 has been used for Rs 2,500.00 at FLIPKART on 06-10-26. '
            'Eligible for No Cost EMI on select cards.',
        )
        p3 = parse_transaction(*no_cost_promo, RECEIVED)
        self.assertIsNotNone(p3)
        self.assertFalse(p3.is_emi)

        # Single-line promotional or non-EMI strings
        self.assertFalse(parse_emi_details('Eligible for SmartEMI offer')['is_emi'])

    def test_fee_gst_credit_and_date_lookalikes_do_not_trigger_emi(self):
        from .models import CardStatement, StatementLine
        from .parsing import parse_emi_details
        from .statements import reconcile

        for desc in (
            'EMI PROCESSING FEE',
            'SMARTEMI PROCESSING FEE',
            'IGST ON EMI INTEREST',
            'SMARTEMI FORECLOSURE FEE',
            'EMI 15/10/2026',
            'EMI 10/2026',
            'EMI 1 OF 1',
            'EMI 5/9999',
        ):
            info = parse_emi_details(desc)
            self.assertFalse(info['is_emi'], desc)

        # Credit reversal / conversion credit must never be tagged EMI
        self.assertFalse(parse_emi_details('OFFUS EMI CONVERSION CREDIT', direction='CREDIT')['is_emi'])

        # Fees mentioning EMI should resolve to Bills & Utilities (not tagged as EMI)
        self.assertEqual(brand_category('EMIPROCESSINGFEE', 'EMI PROCESSING FEE'), 'Bills & Utilities')
        # Mutual fund / NACH SIP and generic NACH should not force Bills & Utilities
        self.assertEqual(brand_category('NACHMUTUALFUNDSIP', 'NACH-MUTUAL FUND SIP'), 'Investments')
        self.assertIsNone(brand_category('NACHTATAPOWER', 'NACH-TATA POWER'))

        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='9090')
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED', statement_date=datetime.date(2026, 10, 20),
        )
        StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 10, 10),
            description='SMARTEMI PROCESSING FEE', amount=Decimal('299.00'), is_credit=False,
        )
        StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 10, 11),
            description='OFFUS EMI CONVERSION CREDIT', amount=Decimal('15000.00'), is_credit=True,
        )
        reconcile(st)
        fee_exp = Expense.objects.get(group=self.group, amount=Decimal('299.00'))
        self.assertFalse(fee_exp.is_emi)
        self.assertEqual(fee_exp.category.name, 'Bills & Utilities')
        credit_exp = Expense.objects.get(group=self.group, amount=Decimal('15000.00'))
        self.assertFalse(credit_exp.is_emi)

    def test_true_emi_formats_still_detected(self):
        from .parsing import parse_emi_details

        p = parse_emi_details('OFFUS EMI,PRIN NB:03,XXXXXXXXXX9861')
        self.assertEqual((p['is_emi'], p['component'], p['installment_num'], p['reference']), (True, 'PRINCIPAL', 3, '9861'))

        i = parse_emi_details('OFFUS EMI,INT NBR:03,XXXXXXXXXX9861')
        self.assertEqual((i['is_emi'], i['component'], i['installment_num'], i['reference']), (True, 'INTEREST', 3, '9861'))

        inst = parse_emi_details('BAJAJ FINANCE EMI 04/12')
        self.assertEqual((inst['is_emi'], inst['component'], inst['installment_num'], inst['total_installments']), (True, 'PRINCIPAL', 4, 12))

        purch = parse_emi_details('EMI VIJAY SALES INDIA PRI')
        self.assertEqual((purch['is_emi'], purch['component']), (True, 'PURCHASE'))

        loan_email = (
            'alerts@hdfcbank.net',
            'Loan EMI Debit Alert',
            'Your Loan EMI of Rs. 18,500.00 towards Loan A/c XX9861 has been debited on 05-10-2026.',
        )
        pe = parse_transaction(*loan_email, RECEIVED)
        self.assertIsNotNone(pe)
        self.assertTrue(pe.is_emi)
        self.assertEqual(pe.emi_component, 'PRINCIPAL')
        self.assertEqual(pe.emi_reference, '9861')


class ManualCategoryPriorityTests(ExpenseTestCase):
    def _run_ai_categorize_day(self, return_cat='Shopping', confidence=0.95):
        with (
            mock.patch('expenses.ai.ai_available', return_value=True),
            mock.patch('expenses.ai.categorise', side_effect=lambda items, cats, examples: {
                it['id']: (return_cat, confidence) for it in items
            }) as mocked_cat,
        ):
            call_command('ai_categorize_day', all_pending=True, stdout=mock.MagicMock())
            return mocked_cat

    def test_manual_expense_via_view_not_overridden_by_ai(self):
        from .categories import ai_categorise_pending

        self.client.force_login(self.user)
        resp = self.client.post(reverse('expense_add'), {
            'amount': '850.00',
            'direction': 'DEBIT',
            'txn_date': '2026-10-12',
            'merchant': 'Local Corner Kirana',
            'category': self.cats['Groceries'].pk,
        })
        self.assertEqual(resp.status_code, 302)
        exp = Expense.objects.get(merchant='Local Corner Kirana')
        self.assertEqual(exp.category_source, 'USER')

        with (
            mock.patch('expenses.ai.ai_available', return_value=True),
            mock.patch('expenses.ai.categorise', return_value={exp.pk: ('Shopping', 0.99)}),
        ):
            ai_categorise_pending(self.group)
        self._run_ai_categorize_day(return_cat='Shopping')

        exp.refresh_from_db()
        self.assertEqual(exp.category, self.cats['Groceries'])
        self.assertEqual(exp.category_source, 'USER')

    def test_manual_edit_clears_stale_ai_rule_and_blocks_cron_override(self):
        from .categories import _user_examples, categorise_expense

        merchant_name = 'Urban Bistro Cafe'
        _, key = normalize_merchant(merchant_name)
        MerchantRule.objects.create(
            group=self.group, merchant_key=key, merchant_label=merchant_name,
            category=self.cats['Shopping'], source='AI',
        )
        exp = Expense.objects.create(
            group=self.group, amount=Decimal('650.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 14), merchant=merchant_name, merchant_key=key,
            source='EMAIL', category=self.cats['Shopping'], category_source='AI',
        )

        self.client.force_login(self.user)
        resp = self.client.post(reverse('expense_edit', args=[exp.pk]), {
            'amount': '650.00',
            'direction': 'DEBIT',
            'txn_date': '2026-10-14',
            'merchant': merchant_name,
            'category': self.cats['Eating Out'].pk,
        })
        self.assertEqual(resp.status_code, 302)
        exp.refresh_from_db()
        self.assertEqual(exp.category, self.cats['Eating Out'])
        self.assertEqual(exp.category_source, 'USER')
        # Contradicted AI rule must be promoted to USER rule even when remember=False
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key=key, source='AI').exists())
        self.assertTrue(
            MerchantRule.objects.filter(
                group=self.group, merchant_key=key, source='USER', category=self.cats['Eating Out'], is_conflicted=False,
            ).exists()
        )
        # Few-shot examples include the user's manual decision
        examples = _user_examples(self.group)
        self.assertIn([merchant_name, 'Eating Out'], examples)

        # Create an uncategorized expense to verify cron still processes pending rows, while skipping manual one
        pending = Expense.objects.create(
            group=self.group, amount=Decimal('320.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 14), merchant='Mystery Vendor', merchant_key='MYSTERYVENDOR',
            source='EMAIL', category=None, category_source='NONE',
        )
        self._run_ai_categorize_day(return_cat='Shopping')

        exp.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(exp.category, self.cats['Eating Out'])
        self.assertEqual(exp.category_source, 'USER')
        self.assertEqual(pending.category, self.cats['Shopping'])
        self.assertEqual(pending.category_source, 'AI')

        # Future transaction from same merchant applies the new USER override instead of the stale AI rule
        future_exp = Expense(
            group=self.group, amount=Decimal('400.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 15), merchant=merchant_name, merchant_key=key, source='EMAIL',
        )
        categorise_expense(future_exp, self.cats)
        self.assertEqual(future_exp.category, self.cats['Eating Out'])
        self.assertEqual(future_exp.category_source, 'RULE')

    def test_admin_save_marks_category_user_and_cron_skips_cleared_and_existing_categories(self):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        from .admin import ExpenseAdmin

        exp_admin = ExpenseAdmin(Expense, AdminSite())
        factory = RequestFactory()
        req = factory.post('/vault-manage/expenses/expense/')
        req.user = self.user

        # 1. Admin edit marks category_source = 'USER'
        admin_exp = Expense.objects.create(
            group=self.group, amount=Decimal('900.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 14), merchant='Admin Edited Store', merchant_key='ADMINEDITEDSTORE',
            source='EMAIL', category=self.cats['Shopping'], category_source='NONE',
        )
        admin_exp.category = self.cats['Bills & Utilities']
        form_mock = mock.MagicMock(changed_data=['category'])
        exp_admin.save_model(req, admin_exp, form_mock, change=True)
        admin_exp.refresh_from_db()
        self.assertEqual(admin_exp.category_source, 'USER')

        # 2. Existing KEYWORD category and NONE category (already categorized) and user-cleared category
        kw_exp = self.add('1500', 'Swiggy Instamart', datetime.date(2026, 10, 14), 'Groceries', category_source='KEYWORD')
        legacy_exp = self.add('1200', 'Legacy Store', datetime.date(2026, 10, 14), 'Bills & Utilities', category_source='NONE')

        # Explicitly clear category via UI -> stays Uncategorised with category_source='USER'
        to_clear = self.add('500', 'Ambiguous Store', datetime.date(2026, 10, 14), 'Shopping', category_source='AI')
        self.client.force_login(self.user)
        self.client.post(reverse('expense_edit', args=[to_clear.pk]), {
            'amount': '500.00',
            'direction': 'DEBIT',
            'txn_date': '2026-10-14',
            'merchant': 'Ambiguous Store',
            'category': '',
        })
        to_clear.refresh_from_db()
        self.assertIsNone(to_clear.category)
        self.assertEqual(to_clear.category_source, 'USER')

        self._run_ai_categorize_day(return_cat='Travel')

        for item, expected_cat, expected_src in (
            (admin_exp, self.cats['Bills & Utilities'], 'USER'),
            (kw_exp, self.cats['Groceries'], 'KEYWORD'),
            (legacy_exp, self.cats['Bills & Utilities'], 'NONE'),
            (to_clear, None, 'USER'),
        ):
            item.refresh_from_db()
            self.assertEqual(item.category, expected_cat)
            self.assertEqual(item.category_source, expected_src)


class StatementPipelineAndNightlyAiRegressionTests(ExpenseTestCase):
    def test_modern_hdfc_icici_sbi_statement_lines_and_charges_parsed(self):
        sample = """15/11/2026| 14:22 SWIGGY INSTAMART + 24 C 1,249.00 l
15/11/2026| 00:00 OFFUS EMI,PRIN NB:03,XXXXXXXXXX9861 C 3,475.00 l
15/11/2026| 00:00 OFFUS EMI,INT NBR:03,XXXXXXXXXX9861 C 395.00 l
15/11/2026| 00:00 IGST-CI@18% C 71.10 l
15/11/2026| 00:00 BPPY CC PAYMENT + C 50,000.00 l
16-Nov-2026 Principal Amount Amortization - <03/12> - FLIPKART 4,200.00 Dr.
16-Nov-2026 Interest Amount Amortization - <03/12> - FLIPKART 310.00 Dr.
17.11.2026 FUEL SURCHARGE 118.00
18/11/2026 FINANCE CHARGE 450.00
19/11/2026 UPICC-19-11-2026-XXXX6139 20,000.00 +"""
        lines = parse_statement_lines(sample)
        self.assertEqual(len(lines), 10)
        self.assertEqual(lines[0].description, 'SWIGGY INSTAMART')
        self.assertEqual(lines[0].amount, Decimal('1249.00'))
        self.assertFalse(lines[0].is_credit)
        self.assertTrue(lines[4].is_credit)
        self.assertEqual(lines[4].amount, Decimal('50000.00'))
        self.assertEqual(lines[5].txn_date, datetime.date(2026, 11, 16))
        self.assertEqual(lines[7].txn_date, datetime.date(2026, 11, 17))
        self.assertTrue(lines[9].is_credit)

        # Charges & GST taxes categorize deterministically as Bills & Utilities
        for desc in ('IGST-CI@18%', 'FUEL SURCHARGE', 'FINANCE CHARGE', 'FOREX MARKUP FEE', 'ANNUAL MEMBERSHIP FEE'):
            _, key = normalize_merchant(desc)
            self.assertEqual(brand_category(key, desc), 'Bills & Utilities', desc)

    def test_icici_amortization_and_rule3_emi_track_in_emi_schedules(self):
        from .emi import emi_projection, emi_schedules
        from .parsing import parse_emi_details

        prin = parse_emi_details('Principal Amount Amortization - <03/12> - FLIPKART')
        intr = parse_emi_details('Interest Amount Amortization - <03/12> - FLIPKART')
        self.assertTrue(prin['is_emi'])
        self.assertTrue(intr['is_emi'])
        self.assertEqual(prin['component'], 'PRINCIPAL')
        self.assertEqual(intr['component'], 'INTEREST')
        self.assertEqual((prin['installment_num'], prin['total_installments']), (3, 12))
        self.assertEqual(prin['reference'], intr['reference'])
        self.assertTrue(bool(prin['reference']))

        bajaj = parse_emi_details('BAJAJ FINANCE EMI 04/12')
        self.assertTrue(bajaj['is_emi'])
        self.assertEqual((bajaj['installment_num'], bajaj['total_installments']), (4, 12))
        self.assertTrue(bool(bajaj['reference']))

        smart = parse_emi_details('SMARTEMI,PRIN NB:02,XXXXXXXXXX4321')
        self.assertTrue(smart['is_emi'])
        self.assertEqual((smart['component'], smart['installment_num'], smart['reference']), ('PRINCIPAL', 2, '4321'))

        # Reconcile statement containing ICICI amortization + GST charges -> tracked in EMI schedules and Fees & Charges
        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='ICICI Bank', last4='5544')
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED', statement_date=datetime.date(2026, 11, 20),
        )
        StatementLine.objects.bulk_create([
            StatementLine(statement=st, txn_date=datetime.date(2026, 11, 16),
                          description='Principal Amount Amortization - <03/12> - FLIPKART', amount=Decimal('4200.00')),
            StatementLine(statement=st, txn_date=datetime.date(2026, 11, 16),
                          description='Interest Amount Amortization - <03/12> - FLIPKART', amount=Decimal('310.00')),
            StatementLine(statement=st, txn_date=datetime.date(2026, 11, 16),
                          description='IGST-CI@18%', amount=Decimal('55.80')),
        ])
        reconcile(st)

        scheds = emi_schedules(self.group, today=datetime.date(2026, 11, 25))
        self.assertEqual(len(scheds), 1)
        self.assertEqual(scheds[0]['amount'], Decimal('4510.00'))
        self.assertEqual(scheds[0]['paid'], 3)
        self.assertEqual(scheds[0]['remaining'], 9)

        dec_plan = emi_projection(self.group, datetime.date(2026, 12, 1), datetime.date(2026, 12, 31),
                                  today=datetime.date(2026, 12, 1))
        self.assertEqual(len(dec_plan['items']), 1)
        self.assertEqual(dec_plan['items'][0]['amount'], Decimal('4510.00'))

        gst_exp = Expense.objects.get(group=self.group, amount=Decimal('55.80'))
        self.assertFalse(gst_exp.is_emi)
        self.assertEqual(gst_exp.category.name, 'Bills & Utilities')

    def test_failed_statement_preserves_pdf_blob_does_not_block_reupload_and_recovers(self):
        from .statements import find_duplicate, read_pdf, retry_failed_statements

        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        st = CardStatement.objects.create(group=self.group, payment_source=card)
        pdf_bytes = _pdf(pages=1)

        # Simulate initial PDF parse where AI fails and regex finds 0 lines -> FAILED but pdf_blob kept
        with mock.patch('expenses.statements.pdf_text', return_value='unparseable multi-line layout'):
            read_pdf(st, pdf_bytes)
        st.refresh_from_db()
        self.assertEqual(st.status, 'FAILED')
        self.assertTrue(bool(st.pdf_blob))

        # A FAILED statement must NOT block a new upload of the same PDF as DUPLICATE
        st2 = CardStatement(group=self.group, payment_source=card, pdf_sha256=st.pdf_sha256)
        self.assertIsNone(find_duplicate(st2))

        # Automatic retry recovers the FAILED statement once extraction succeeds
        with (
            mock.patch('expenses.ai.ai_available', return_value=True),
            mock.patch('expenses.statements.pdf_text', return_value=STATEMENT_TEXT),
        ):
            recovered = retry_failed_statements(self.group)
        self.assertEqual(recovered, 1)
        st.refresh_from_db()
        self.assertEqual(st.status, 'PARSED')
        self.assertIsNone(st.pdf_blob)
        self.assertEqual(st.added_count, 2)

    def test_owner_encrypted_pdf_with_empty_user_password_unlocks(self):
        import io
        from pypdf import PdfWriter
        from .statements import pdf_text

        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.encrypt(user_password='', owner_password='bank-owner-secret')
        buf = io.BytesIO()
        writer.write(buf)
        # Should NOT raise PdfPasswordRequired when user_password is empty
        extracted = pdf_text(buf.getvalue(), '')
        self.assertIsInstance(extracted, str)

    def test_source_save_immediately_unlocks_locked_statements_in_card_family(self):
        sibling_card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='8066')
        primary_card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        data = _pdf(password='SECRET123')
        st = CardStatement.objects.create(
            group=self.group, payment_source=sibling_card, status='NEEDS_PASSWORD',
            pdf_blob=crypto.encrypt_bytes(data),
        )

        self.client.force_login(self.user)
        with mock.patch('expenses.statements.pdf_text', side_effect=lambda b, pw='': STATEMENT_TEXT if pw == 'SECRET123' else (_ for _ in ()).throw(
            __import__('expenses.statements', fromlist=['PdfPasswordRequired']).PdfPasswordRequired()
        )):
            resp = self.client.post(reverse('expenses_source_edit', args=[primary_card.pk]), {
                'nickname': 'HDFC Regalia',
                'kind': 'CREDIT_CARD',
                'institution': 'HDFC Bank',
                'last4': '8066',
                'statement_password': 'SECRET123',
            })
        self.assertEqual(resp.status_code, 302)
        st.refresh_from_db()
        self.assertEqual(st.status, 'PARSED')

    def test_statement_summary_newline_layout_and_card_bill_classification(self):
        from .parsing import looks_like_card_statement

        self.assertEqual(
            classify('alerts@hdfcbank.net', 'Your HDFC Credit Card Bill - Nov 2026', 'Total Dues\nRs. 42,150.00\nPayment Due Date\n05 Dec 2026'),
            'STATEMENT',
        )
        self.assertTrue(looks_like_card_statement('SBI Card Monthly Statement', 'Please find attached PDF.', has_pdf=True))
        summary = parse_statement_summary(
            'alerts@hdfcbank.net',
            'HDFC Bank Credit Card Statement',
            'Card No: XXXX 8066\nTotal Dues\n₹ 42,150.00\nMinimum Dues\n₹ 2,110.00\nPayment Due Date\n05/12/2026',
        )
        self.assertEqual(summary.total_due, Decimal('42150.00'))
        self.assertEqual(summary.min_due, Decimal('2110.00'))
        self.assertEqual(summary.due_date, datetime.date(2026, 12, 5))
        self.assertEqual(summary.last4, '8066')

    def test_ai_categorize_day_default_rolling_window_catches_older_pending(self):
        today = datetime.date(2026, 11, 20)
        # Expense from 4 days ago (e.g. statement line or delayed alert) + yesterday's expense
        older = Expense.objects.create(
            group=self.group, amount=Decimal('750.00'), direction='DEBIT',
            txn_date=today - datetime.timedelta(days=4), merchant='Local Artisan Bakery',
            merchant_key='LOCALARTISANBAKERY', source='STATEMENT', category=None, category_source='NONE',
        )
        yesterday = Expense.objects.create(
            group=self.group, amount=Decimal('250.00'), direction='DEBIT',
            txn_date=today - datetime.timedelta(days=1), merchant='Corner Chai',
            merchant_key='CORNERCHAI', source='EMAIL', category=None, category_source='NONE',
        )
        with (
            mock.patch('expenses.management.commands.ai_categorize_day.timezone.localdate', return_value=today),
            mock.patch('expenses.ai.ai_available', return_value=True),
            mock.patch('expenses.ai.categorise', side_effect=lambda items, cats, examples: {
                it['id']: ('Eating Out', 0.92) for it in items
            }),
        ):
            call_command('ai_categorize_day', stdout=mock.MagicMock())

        older.refresh_from_db()
        yesterday.refresh_from_db()
        self.assertEqual((older.category.name, older.category_source), ('Eating Out', 'AI'))
        self.assertEqual((yesterday.category.name, yesterday.category_source), ('Eating Out', 'AI'))

    def test_link_propagates_emi_metadata_to_matched_alert(self):
        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='8066')
        alert = Expense.objects.create(
            group=self.group, amount=Decimal('45000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 10), merchant='Vijay Sales', merchant_key='VIJAYSALES',
            payment_source=card, source='EMAIL', is_emi=False,
        )
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED', statement_date=datetime.date(2026, 11, 20),
        )
        StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 11, 11),
            description='EMI VIJAY SALES INDIA PRI', amount=Decimal('45000.00'), is_credit=False,
        )
        reconcile(st)
        alert.refresh_from_db()
        self.assertTrue(alert.is_emi)
        self.assertEqual(alert.emi_component, 'PURCHASE')

    def test_gmail_message_parts_prefers_html_over_short_boilerplate_plain(self):
        from .gmail import message_parts

        plain_stub = 'This is a multi-part message in MIME format. Please view this email in HTML.'
        html_body = '<div><p>HDFC Bank Credit Card ending 8066</p><p>Total Amount Due: Rs 32,450.00</p></div>'
        msg = {
            'id': 'm_html',
            'payload': {
                'mimeType': 'multipart/alternative',
                'headers': [{'name': 'Subject', 'value': 'HDFC Credit Card Statement'}],
                'parts': [
                    {'mimeType': 'text/plain', 'body': {'data': base64.urlsafe_b64encode(plain_stub.encode()).decode()}},
                    {'mimeType': 'text/html', 'body': {'data': base64.urlsafe_b64encode(html_body.encode()).decode()}},
                ],
            },
        }
        _, body, _ = message_parts(msg)
        self.assertIn('32,450.00', body)
        self.assertIn('8066', body)

    def test_source_save_enforces_statement_unlock_lockout(self):
        from django.core.cache import cache
        from . import crypto
        from .views import _MAX_STATEMENT_UNLOCK_ATTEMPTS

        cache.clear()
        self.client.force_login(self.user)
        card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='4321',
        )
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='NEEDS_PASSWORD',
            pdf_blob=crypto.encrypt_bytes(b'%PDF-1.4 locked'),
        )
        url = reverse('expenses_source_edit', args=[card.pk])
        with mock.patch('expenses.views.retry_locked_statements', return_value=0) as retry_mock:
            for i in range(_MAX_STATEMENT_UNLOCK_ATTEMPTS):
                resp = self.client.post(url, {
                    'kind': 'CREDIT_CARD', 'institution': 'HDFC Bank', 'last4': '4321',
                    'statement_password': f'wrong{i}',
                })
                self.assertEqual(resp.status_code, 302)
            self.assertEqual(retry_mock.call_count, _MAX_STATEMENT_UNLOCK_ATTEMPTS)

            # Next attempt must be blocked without invoking retry_locked_statements
            resp = self.client.post(url, {
                'kind': 'CREDIT_CARD', 'institution': 'HDFC Bank', 'last4': '4321',
                'statement_password': 'wrong_again',
            }, follow=True)
            self.assertEqual(retry_mock.call_count, _MAX_STATEMENT_UNLOCK_ATTEMPTS)
            self.assertContains(resp, 'temporarily locked')
        cache.clear()
        st.delete()

    def test_ai_audit_expenses_hides_investments_when_requested(self):
        from .anomaly import ai_audit_expenses

        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')
        food_cat = ExpenseCategory.objects.get(group=self.group, name='Eating Out')
        inv_exp = Expense.objects.create(
            group=self.group, amount=Decimal('50000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 10), merchant='Zerodha', category=inv_cat,
        )
        food_exp = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 11), merchant='Swiggy', category=food_cat,
        )
        seen_ids = []

        def fake_detect(expenses, group=None, hide_investments=False):
            seen_ids.extend(e.pk for e in expenses)
            return {}

        with mock.patch('expenses.anomaly.ai_detect_anomalies_for_expenses', side_effect=fake_detect):
            ai_audit_expenses(self.group, limit=10, user=self.user, hide_investments=True)
        self.assertIn(food_exp.pk, seen_ids)
        self.assertNotIn(inv_exp.pk, seen_ids)

    def test_recent_unknown_tenure_emi_stays_visible_next_month_while_finished_drops(self):
        from .emi import emi_projection

        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='2555')
        # 1. Completed loan 3895 (6/6 on Nov 23)
        Expense.objects.create(
            group=self.group, amount=Decimal('13043.80'), direction='DEBIT', txn_date=datetime.date(2026, 11, 23),
            merchant='Loan ••3895 (Principal #6)', payment_source=card, is_emi=True,
            emi_component='PRINCIPAL', emi_installment_num=6, emi_total_installments=6, emi_reference='3895',
        )
        # 2. Active loan 9861 (4/12 on Nov 23)
        Expense.objects.create(
            group=self.group, amount=Decimal('3870.00'), direction='DEBIT', txn_date=datetime.date(2026, 11, 23),
            merchant='Loan ••9861 (Principal #4)', payment_source=card, is_emi=True,
            emi_component='PRINCIPAL', emi_installment_num=4, emi_total_installments=12, emi_reference='9861',
        )
        # 3. Brand-new loan 9640 (#1 on Nov 23, tenure unknown)
        Expense.objects.create(
            group=self.group, amount=Decimal('9237.00'), direction='DEBIT', txn_date=datetime.date(2026, 11, 23),
            merchant='Loan ••9640 (Principal #1)', payment_source=card, is_emi=True,
            emi_component='PRINCIPAL', emi_installment_num=1, emi_total_installments=None, emi_reference='9640',
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('917.00'), direction='DEBIT', txn_date=datetime.date(2026, 11, 23),
            merchant='Loan ••9640 (Interest #1)', payment_source=card, is_emi=True,
            emi_component='INTEREST', emi_installment_num=1, emi_total_installments=None, emi_reference='9640',
        )

        dec = emi_projection(
            self.group, datetime.date(2026, 12, 1), datetime.date(2026, 12, 31),
            today=datetime.date(2026, 12, 4),
        )
        # Only known-tenure 9861 is in projected `items`
        self.assertEqual([i['ref'] for i in dec['items']], ['9861'])
        # Both active 9861 and recent unknown-tenure 9640 appear in `cards`; completed 3895 does not
        card_refs = [c['ref'] for c in dec['cards']]
        self.assertIn('9861', card_refs)
        self.assertIn('9640', card_refs)
        self.assertNotIn('3895', card_refs)
        c9640 = next(c for c in dec['cards'] if c['ref'] == '9640')
        self.assertTrue(c9640['tenure_unknown'])
        self.assertEqual(c9640['monthly_amount'], Decimal('10154.00'))
        self.assertEqual(dec['effective_monthly_commitment'], Decimal('14024.00'))

        self.client.force_login(self.user)
        resp = self.client.get(reverse('expenses_home') + '?m=2026-12')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Loan ••9861')
        self.assertContains(resp, 'Loan ••9640')
        self.assertContains(resp, 'Set tenure')
        self.assertNotContains(resp, 'Loan ••3895')

    def test_custom_date_range_filter_and_rbac_security(self):
        food_cat = ExpenseCategory.objects.get(group=self.group, name='Eating Out')
        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')
        Expense.objects.create(
            group=self.group, amount=Decimal('400.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 10), merchant='Outside Early', category=food_cat,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('650.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 20), merchant='Nov Inside', category=food_cat,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('850.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 3), merchant='Dec Inside', category=food_cat,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('25000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='Zerodha SIP', category=inv_cat,
        )

        self.client.force_login(self.user)
        # Cross-month custom range
        resp = self.client.get(reverse('expenses_home') + '?from=2026-11-15&to=2026-12-04')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['is_custom_range'])
        self.assertEqual(resp.context['summary']['total'], Decimal('1500.00'))
        self.assertEqual(resp.context['summary']['transfers'], Decimal('25000.00'))
        self.assertEqual(resp.context['row_count'], 3)
        self.assertContains(resp, 'Nov Inside')
        self.assertContains(resp, 'Dec Inside')
        self.assertContains(resp, 'Zerodha SIP')
        self.assertNotContains(resp, 'Outside Early')
        self.assertIn('from=2026-11-15&amp;to=2026-12-04', resp.content.decode())

        # Inverted dates swap cleanly
        resp_inv = self.client.get(reverse('expenses_home') + '?from=2026-12-04&to=2026-11-15')
        self.assertEqual(resp_inv.status_code, 200)
        self.assertEqual(resp_inv.context['f_from'], '2026-11-15')
        self.assertEqual(resp_inv.context['f_to'], '2026-12-04')

        # Malformed / XSS date params safely fall back to month mode without reflection
        resp_bad = self.client.get(reverse('expenses_home'), {'from': '<script>alert(1)</script>', 'to': 'not-a-date'})
        self.assertEqual(resp_bad.status_code, 200)
        self.assertFalse(resp_bad.context['is_custom_range'])
        self.assertNotContains(resp_bad, '<script>alert(1)</script>')

        # RBAC: non-portfolio user must not see Investments in custom date range transfers or feed
        spouse = User.objects.create_user(
            username='spouse_range_test', password='x', group=self.group,
            user_type='ACCOUNT_HOLDER',
        )
        self.client.force_login(spouse)
        resp_sp = self.client.get(reverse('expenses_home') + '?from=2026-11-15&to=2026-12-04')
        self.assertEqual(resp_sp.status_code, 200)
        self.assertEqual(resp_sp.context['summary']['total'], Decimal('1500.00'))
        self.assertEqual(resp_sp.context['summary']['transfers'], Decimal('0.00'))
        self.assertEqual(resp_sp.context['row_count'], 2)
        self.assertNotContains(resp_sp, 'Zerodha SIP')

    def test_recurring_subscription_ai_prompt_hints_and_summary(self):
        from .ai.prompts import CATEGORISE_SYSTEM
        from .categories import categorise_expenses_with_ai

        self.assertIn('"Subscriptions"', CATEGORISE_SYSTEM)
        self.assertIn('recurring_hint', CATEGORISE_SYSTEM)

        # Prior month charge of same merchant + amount triggers recurring_hint
        Expense.objects.create(
            group=self.group, amount=Decimal('1274.40'), direction='DEBIT',
            txn_date=datetime.date(2026, 10, 3), merchant='Google Workspace Cybssi',
            merchant_raw='GOOGLE WORKSPACE CYBSSI MUMBAI', merchant_key='GOOGLEWORKSPACECYBSSI',
            category=ExpenseCategory.objects.get(group=self.group, name='Subscriptions'),
            category_source='USER',
        )
        nov_sub = Expense.objects.create(
            group=self.group, amount=Decimal('1274.40'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 3), merchant='Google Workspace Cybssi',
            merchant_raw='GOOGLE WORKSPACE CYBSSI MUMBAI', merchant_key='GOOGLEWORKSPACECYBSSI',
            category=None, category_source='NONE',
        )
        one_off = Expense.objects.create(
            group=self.group, amount=Decimal('250.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 5), merchant='Local Bakery',
            merchant_raw='UPI-LOCAL BAKERY', merchant_key='LOCALBAKERY',
            category=None, category_source='NONE',
        )

        captured_items = []

        def fake_cat(items, allowed, examples):
            captured_items.extend(items)
            return {nov_sub.pk: ('Subscriptions', 0.95), one_off.pk: ('Eating Out', 0.85)}

        with mock.patch('expenses.categories.ai.ai_available', return_value=True), \
             mock.patch('expenses.categories.ai.categorise', side_effect=fake_cat):
            updated = categorise_expenses_with_ai(self.group, [nov_sub, one_off])

        self.assertEqual(updated, 2)
        by_id = {it['id']: it for it in captured_items}
        self.assertIn('recurring_hint', by_id[nov_sub.pk])
        self.assertIn('1 other month', by_id[nov_sub.pk]['recurring_hint'])
        self.assertNotIn('recurring_hint', by_id[one_off.pk])

        # Verify subscription_summary resolves Google Workspace cleanly
        subs = subscription_summary(self.group, 2026, today=datetime.date(2026, 12, 4))
        svc_names = [s['name'] for s in subs['services']]
        self.assertIn('Google Workspace', svc_names)

    def test_parsing_rejects_savings_statements_and_boilerplate_merchants(self):
        from . import parsing

        # 1. Institution detection: "credited" / "credit" in Federal Bank email must not match CRED
        self.assertEqual(
            parsing.detect_institution('alerts@federal.bank.in', 'Your Account has been credited'),
            'Federal Bank',
        )
        self.assertEqual(
            parsing.detect_institution('estatement@suryodaybank.com', 'Monthly E-Statement'),
            'Suryoday Bank',
        )
        self.assertEqual(
            parsing.detect_institution('alerts@cred.club', 'CRED pay confirmation'),
            'CRED',
        )

        # 2. Savings / bank account e-statements without credit-card signals are ignored
        self.assertEqual(
            parsing.classify(
                'estatement@suryodaybank.com',
                'Monthly Account E-Statement for your Savings Account',
                'Please find attached your monthly savings account statement.',
            ),
            'IGNORED',
        )
        self.assertFalse(
            parsing.looks_like_card_statement(
                'Consolidated Account Statement for your Savings Account',
                'Your Federal Bank savings account e-statement is attached. Total credited Rs 10,000.',
                has_pdf=True,
            ),
        )
        # Genuine credit card statement still classifies as STATEMENT
        self.assertEqual(
            parsing.classify(
                'statements@hdfcbank.net',
                'Your HDFC Bank Credit Card Statement - Nov 2026',
                'Total Amount Due Rs. 24,500.00 Minimum Amount Due Rs. 1,225.00 Payment Due Date 15 Dec 2026',
            ),
            'STATEMENT',
        )

        # 3. Email footer boilerplate ("at every step", "at all times") is rejected as merchant
        body_footer = (
            'Dear Customer, Rs. 500.00 has been debited from account **1234 on 01-12-26. '
            'We are committed to protecting you at every step.'
        )
        self.assertEqual(parsing.parse_merchant(body_footer), ('', ''))
        body_refund_footer = (
            'Your refund of Rs. 299.00 has been processed. '
            'Keep your account safe at all times.'
        )
        self.assertEqual(parsing.parse_merchant(body_refund_footer), ('', ''))

        # 4. Masked VPAs keep distinct readable handles instead of collapsing into 'Vpa @' / 'VPA'
        disp1, key1 = parsing.normalize_merchant('VPA **********ika2@okaxis')
        disp2, key2 = parsing.normalize_merchant('VPA **********singh@okhdfcbank')
        self.assertEqual(disp1, 'UPI · ika2@okaxis')
        self.assertEqual(disp2, 'UPI · singh@okhdfcbank')
        self.assertNotEqual(key1, key2)
        self.assertNotEqual(key1, 'VPA')

    def test_quick_category_ajax_and_rbac(self):
        from .models import MerchantRule
        from tracker.models import AccountGroup

        food_cat = ExpenseCategory.objects.get(group=self.group, name='Eating Out')
        sub_cat = ExpenseCategory.objects.get(group=self.group, name='Subscriptions')
        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')

        e1 = Expense.objects.create(
            group=self.group, amount=Decimal('499.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Notion Labs',
            merchant_key='NOTIONLABS', category=None, category_source='NONE',
        )
        e2 = Expense.objects.create(
            group=self.group, amount=Decimal('499.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 11, 5), merchant='Notion Labs',
            merchant_key='NOTIONLABS', category=None, category_source='NONE',
        )

        self.client.force_login(self.user)
        resp = self.client.post(
            reverse('expense_quick_category', args=[e1.pk]),
            {'category': str(sub_cat.pk), 'remember': '1'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['category']['name'], 'Subscriptions')
        self.assertEqual(body['learned_count'], 1)
        e1.refresh_from_db()
        e2.refresh_from_db()
        self.assertEqual(e1.category, sub_cat)
        self.assertEqual(e2.category, sub_cat)
        self.assertTrue(MerchantRule.objects.filter(group=self.group, merchant_key='NOTIONLABS', category=sub_cat, source='USER').exists())

        # Clear category cleanly
        resp_clr = self.client.post(
            reverse('expense_quick_category', args=[e1.pk]),
            {'category': ''},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_clr.status_code, 200)
        self.assertIsNone(resp_clr.json()['category'])
        e1.refresh_from_db()
        self.assertIsNone(e1.category)

        # RBAC: non-portfolio user cannot assign Investments or touch an Investments expense
        spouse = User.objects.create_user(
            username='spouse_quickcat', password='x', group=self.group, user_type='ACCOUNT_HOLDER',
        )
        self.client.force_login(spouse)
        resp_inv = self.client.post(
            reverse('expense_quick_category', args=[e1.pk]),
            {'category': str(inv_cat.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_inv.status_code, 404)
        # Normal category works for spouse
        resp_ok = self.client.post(
            reverse('expense_quick_category', args=[e1.pk]),
            {'category': str(food_cat.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_ok.status_code, 200)

        # Cross-household isolation
        other_group = AccountGroup.objects.create(name='Other Household QuickCat')
        outsider = User.objects.create_user(username='outsider_qc', password='x', group=other_group, user_type='PRIMARY')
        self.client.force_login(outsider)
        resp_cross = self.client.post(
            reverse('expense_quick_category', args=[e1.pk]),
            {'category': str(food_cat.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_cross.status_code, 404)

    def test_bulk_actions_and_sort_modes(self):
        from tracker.models import AccountGroup

        food_cat = ExpenseCategory.objects.get(group=self.group, name='Eating Out')
        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')

        e_manual = Expense.objects.create(
            group=self.group, amount=Decimal('150.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='Chai Point',
            source='MANUAL', is_flagged=True, flag_reviewed=False,
        )
        e_email = Expense.objects.create(
            group=self.group, amount=Decimal('3200.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 1), merchant='Big Dinner',
            source='EMAIL', is_flagged=True, flag_reviewed=False,
        )
        other_group = AccountGroup.objects.create(name='Other Household Bulk')
        e_other = Expense.objects.create(
            group=other_group, amount=Decimal('999.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='Foreign Txn', source='MANUAL',
        )

        self.client.force_login(self.user)

        # Sort highest first / lowest first / invalid fallback
        resp_desc = self.client.get(reverse('expenses_home') + '?m=2026-12&sort=amount_desc')
        self.assertEqual(resp_desc.status_code, 200)
        items_desc = [e for d in resp_desc.context['days'] for e in d['items']]
        self.assertEqual([e.pk for e in items_desc[:2]], [e_email.pk, e_manual.pk])
        self.assertContains(resp_desc, 'Highest amount first')

        resp_asc = self.client.get(reverse('expenses_home') + '?m=2026-12&sort=amount_asc')
        items_asc = [e for d in resp_asc.context['days'] for e in d['items']]
        self.assertEqual([e.pk for e in items_asc[:2]], [e_manual.pk, e_email.pk])

        resp_bad = self.client.get(reverse('expenses_home'), {'m': '2026-12', 'sort': '<script>'})
        self.assertEqual(resp_bad.context['f_sort'], 'date')

        # Bulk categorise (must ignore e_other from other_group)
        resp_cat = self.client.post(reverse('expense_bulk_action'), {
            'action': 'categorise',
            'category': str(food_cat.pk),
            'ids': f'{e_manual.pk},{e_email.pk},{e_other.pk}',
        })
        self.assertEqual(resp_cat.status_code, 302)
        e_manual.refresh_from_db()
        e_email.refresh_from_db()
        e_other.refresh_from_db()
        self.assertEqual(e_manual.category, food_cat)
        self.assertEqual(e_email.category, food_cat)
        self.assertIsNone(e_other.category)

        # Bulk review
        self.client.post(reverse('expense_bulk_action'), {
            'action': 'review',
            'ids': f'{e_manual.pk},{e_email.pk}',
        })
        e_manual.refresh_from_db()
        e_email.refresh_from_db()
        self.assertTrue(e_manual.flag_reviewed)
        self.assertTrue(e_email.flag_reviewed)

        # RBAC: non-portfolio user blocked from bulk-moving to Investments
        spouse = User.objects.create_user(
            username='spouse_bulk', password='x', group=self.group, user_type='ACCOUNT_HOLDER',
        )
        self.client.force_login(spouse)
        resp_rbac = self.client.post(reverse('expense_bulk_action'), {
            'action': 'categorise',
            'category': str(inv_cat.pk),
            'ids': str(e_manual.pk),
        })
        self.assertEqual(resp_rbac.status_code, 404)

        # Bulk delete: manual hard-deleted, email soft-deleted, foreign untouched
        self.client.force_login(self.user)
        self.client.post(reverse('expense_bulk_action'), {
            'action': 'delete',
            'ids': f'{e_manual.pk},{e_email.pk},{e_other.pk}',
        })
        self.assertFalse(Expense.objects.filter(pk=e_manual.pk).exists())
        e_email.refresh_from_db()
        self.assertTrue(e_email.is_deleted)
        self.assertTrue(Expense.objects.filter(pk=e_other.pk, is_deleted=False).exists())

    def test_statement_dismiss_source_merge_delete_and_rule_edit(self):
        from .models import CardStatement, MerchantRule, PaymentSource, StatementLine
        from tracker.models import AccountGroup

        self.client.force_login(self.user)

        # 1. Statement dismiss: allowed for FAILED/NEEDS_PASSWORD/DUPLICATE, blocked for PARSED with lines
        card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='1383',
        )
        st_failed = CardStatement.objects.create(
            group=self.group, payment_source=card, status='FAILED',
        )
        st_dup = CardStatement.objects.create(
            group=self.group, payment_source=card, status='DUPLICATE',
        )
        st_parsed = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
        )
        StatementLine.objects.create(
            statement=st_parsed, txn_date=datetime.date(2026, 12, 1),
            description='TEST LINE', amount=Decimal('100.00'),
        )

        resp_list = self.client.get(reverse('expenses_statements'))
        self.assertEqual(resp_list.status_code, 200)
        self.assertEqual(resp_list.context['duplicate_count'], 1)
        self.assertEqual(resp_list.context['active_statements_count'], 2)

        self.client.post(reverse('expenses_statement_delete', args=[st_failed.pk]))
        self.assertFalse(CardStatement.objects.filter(pk=st_failed.pk).exists())
        self.client.post(reverse('expenses_statement_delete', args=[st_dup.pk]))
        self.assertFalse(CardStatement.objects.filter(pk=st_dup.pk).exists())

        # Parsed statement with lines is preserved
        self.client.post(reverse('expenses_statement_delete', args=[st_parsed.pk]))
        self.assertTrue(CardStatement.objects.filter(pk=st_parsed.pk).exists())

        # 2. PaymentSource delete (unused only) and atomic merge (same household only)
        unused_src = PaymentSource.objects.create(group=self.group, kind='BANK_ACCOUNT', institution='Test Bank', nickname='Unused Shell')
        dup_src = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='', last4='2555', nickname='Dup HDFC')
        dup_src.statement_password = 'secret-pdf-password'
        dup_src.save()
        target_src = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='2555', nickname='Main HDFC')
        exp_on_dup = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 3), merchant='Swiggy', payment_source=dup_src,
        )
        st_on_dup = CardStatement.objects.create(
            group=self.group, payment_source=dup_src, status='BODY_ONLY',
        )

        # Cannot delete source with linked expenses/statements
        self.client.post(reverse('expenses_source_delete', args=[dup_src.pk]))
        self.assertTrue(PaymentSource.objects.filter(pk=dup_src.pk).exists())

        # Can delete truly unused source
        self.client.post(reverse('expenses_source_delete', args=[unused_src.pk]))
        self.assertFalse(PaymentSource.objects.filter(pk=unused_src.pk).exists())

        # Cross-household merge blocked
        other_group = AccountGroup.objects.create(name='Other Household Merge')
        foreign_src = PaymentSource.objects.create(group=other_group, kind='CREDIT_CARD', institution='Axis', last4='9999')
        resp_bad_merge = self.client.post(reverse('expenses_source_merge', args=[dup_src.pk]), {'target_id': str(foreign_src.pk)})
        self.assertEqual(resp_bad_merge.status_code, 404)

        # Valid atomic merge moves expenses, statements, and password
        self.client.post(reverse('expenses_source_merge', args=[dup_src.pk]), {'target_id': str(target_src.pk)})
        self.assertFalse(PaymentSource.objects.filter(pk=dup_src.pk).exists())
        exp_on_dup.refresh_from_db()
        st_on_dup.refresh_from_db()
        target_src.refresh_from_db()
        self.assertEqual(exp_on_dup.payment_source, target_src)
        self.assertEqual(st_on_dup.payment_source, target_src)
        self.assertEqual(target_src.statement_password, 'secret-pdf-password')

        # 3. Rule inline edit + apply_past + RBAC
        food_cat = ExpenseCategory.objects.get(group=self.group, name='Eating Out')
        travel_cat = ExpenseCategory.objects.get(group=self.group, name='Travel')
        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')
        rule = MerchantRule.objects.create(
            group=self.group, merchant_key='UBERINDIA', merchant_label='Uber India',
            category=food_cat, source='AI',
        )
        past_ai = Expense.objects.create(
            group=self.group, amount=Decimal('320.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 1), merchant='Uber India',
            merchant_key='UBERINDIA', category=food_cat, category_source='AI',
        )
        past_user = Expense.objects.create(
            group=self.group, amount=Decimal('850.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='Uber India',
            merchant_key='UBERINDIA', category=food_cat, category_source='USER',
        )

        self.client.post(reverse('expenses_rule_edit', args=[rule.pk]), {
            'category': str(travel_cat.pk),
            'apply_past': '1',
        })
        rule.refresh_from_db()
        past_ai.refresh_from_db()
        past_user.refresh_from_db()
        self.assertEqual(rule.category, travel_cat)
        self.assertEqual(rule.source, 'USER')
        self.assertEqual(past_ai.category, travel_cat)
        self.assertEqual(past_user.category, food_cat)  # user-set past row preserved

        # RBAC: non-portfolio user cannot edit rule into Investments
        spouse = User.objects.create_user(
            username='spouse_rule_edit', password='x', group=self.group, user_type='ACCOUNT_HOLDER',
        )
        self.client.force_login(spouse)
        resp_rule_inv = self.client.post(reverse('expenses_rule_edit', args=[rule.pk]), {
            'category': str(inv_cat.pk),
        })
        self.assertEqual(resp_rule_inv.status_code, 404)

    def test_airtel_ebill_ingestion_dedupe_and_subscription(self):
        from . import parsing
        from .ingestion import build_expense, resolve_payment_source
        from .models import CardStatement, GmailAccount, PaymentSource
        from .statements import ingest_statement_email

        sender = 'ebill@airtel.com'
        subject = "Bill for your Airtel Mobile 88528XXXXX - December'26"
        body = 'Airtel bill December\n₹ 529.82\ndue on Dec 16'

        # Classified as TXN, NOT a credit card statement even when a PDF attachment is present
        self.assertEqual(parsing.classify(sender, subject, body), 'TXN')
        self.assertFalse(parsing.looks_like_card_statement(subject, body, has_pdf=True))

        parsed_bill = parsing.parse_transaction(sender, subject, body, datetime.date(2026, 12, 6))
        self.assertIsNotNone(parsed_bill)
        self.assertEqual(parsed_bill.amount, Decimal('529.82'))
        self.assertEqual(parsed_bill.direction, 'DEBIT')
        self.assertEqual(parsed_bill.merchant, 'Airtel')
        self.assertEqual(parsed_bill.txn_date, datetime.date(2026, 12, 6))

        exp1, created1 = build_expense(
            self.group, parsed_bill, source='EMAIL', member=self.user,
            message_id='airtel-bill-dec', subject=subject, dedupe_key='gm:airtel-bill-dec',
        )
        self.assertTrue(created1)

        # Subsequent Airtel payment receipt of same amount within 20 days deduplicates cleanly
        receipt_parsed = parsing.parse_transaction(
            'noreply@airtel.com',
            "Here's your Airtel payment receipt!",
            'Thank you for your payment of Rs. 529.82 via UPI',
            datetime.date(2026, 12, 15),
        )
        self.assertEqual(receipt_parsed.merchant, 'Airtel')
        exp2, created2 = build_expense(
            self.group, receipt_parsed, source='EMAIL', member=self.user,
            message_id='airtel-rcpt-dec', subject="Here's your Airtel payment receipt!",
            dedupe_key='gm:airtel-rcpt-dec',
        )
        self.assertFalse(created2)
        self.assertEqual(exp2.pk, exp1.pk)

        # Appears automatically in Subscriptions summary
        subs = subscription_summary(self.group, 2026, today=datetime.date(2026, 12, 7))
        self.assertIn('Airtel', [s['name'] for s in subs['services']])

        # resolve_payment_source reuses existing source with same (group, kind, last4)
        hdfc_card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='2555',
        )
        reused = resolve_payment_source(self.group, 'CREDIT_CARD', '', '2555', self.user)
        self.assertEqual(reused.pk, hdfc_card.pk)

        # BODY_ONLY smart-statement email enriches existing PARSED cycle instead of creating a DUPLICATE row
        acct = GmailAccount.objects.create(group=self.group, user=self.user, email='u@example.com')
        parsed_st = CardStatement.objects.create(
            group=self.group, payment_source=hdfc_card, status='PARSED',
            statement_date=datetime.date(2026, 11, 23), due_date=datetime.date(2026, 12, 13),
            line_count=10,
        )
        got = ingest_statement_email(
            self.group, acct, 'smart-stmt-nov',
            'alerts@hdfcbank.net',
            'Important : New smart statement for your HDFC Bank card XXXX-2555 is here',
            'Card ending 2555 Total Amount Due Rs. 1,52,510.00 Payment Due Date 13 Dec 2026',
            [], lambda _p: b'',
        )
        self.assertEqual(got.pk, parsed_st.pk)
        parsed_st.refresh_from_db()
        self.assertEqual(parsed_st.total_due, Decimal('152510.00'))
        self.assertEqual(CardStatement.objects.filter(group=self.group, status='DUPLICATE').count(), 0)

    def test_manual_subscriptions_crud_log_analytics_and_rbac(self):
        from django.utils import timezone
        from .models import ManualSubscription

        household_cat = ExpenseCategory.objects.get(group=self.group, name='Househelp')
        inv_cat = ExpenseCategory.objects.get(group=self.group, name='Investments')
        self.client.force_login(self.user)

        # Create manual subscription + auto-log into current month
        today = timezone.localdate()
        resp = self.client.post(reverse('expenses_subscription_add'), {
            'name': 'Car Cleaning',
            'amount': '1200',
            'category': str(household_cat.pk),
            'frequency': 'MONTHLY',
            'billing_day': '5',
            'start_date': today.replace(day=1).isoformat(),
            'log_current_month': '1',
        })
        self.assertEqual(resp.status_code, 302)
        sub = ManualSubscription.objects.get(group=self.group, name='Car Cleaning')
        self.assertEqual(sub.category, household_cat)
        self.assertEqual(sub.amount, Decimal('1200.00'))

        dkey = f'msub:{sub.pk}:{today.year:04d}-{today.month:02d}'
        self.assertEqual(Expense.objects.filter(group=self.group, dedupe_key=dkey).count(), 1)

        # Logging again for same month is idempotent (no double-counting!)
        self.client.post(reverse('expenses_subscription_log', args=[sub.pk]))
        self.assertEqual(Expense.objects.filter(group=self.group, dedupe_key=dkey).count(), 1)

        # Shows cleanly in subscription_summary without double-counting the logged month
        fy_start = today.year if today.month >= 4 else today.year - 1
        subs = subscription_summary(self.group, fy_start, today=today)
        car_svc = next(s for s in subs['services'] if s['name'] == 'Car Cleaning')
        self.assertTrue(car_svc['is_manual'])
        self.assertEqual(car_svc['total'], Decimal('1200.00'))

        # Year page renders manual subscription + modal cleanly
        yr_resp = self.client.get(reverse('expenses_year') + f'?fy={fy_start}')
        self.assertEqual(yr_resp.status_code, 200)
        self.assertContains(yr_resp, 'Car Cleaning')
        self.assertContains(yr_resp, 'Add Subscription')

        # Toggle pause/resume
        self.client.post(reverse('expenses_subscription_toggle', args=[sub.pk]))
        sub.refresh_from_db()
        self.assertFalse(sub.is_active)

        # RBAC: non-portfolio user cannot assign Investments to a manual subscription
        spouse = User.objects.create_user(
            username='spouse_msub', password='x', group=self.group, user_type='ACCOUNT_HOLDER',
        )
        self.client.force_login(spouse)
        resp_inv = self.client.post(reverse('expenses_subscription_add'), {
            'name': 'Hidden SIP',
            'amount': '5000',
            'category': str(inv_cat.pk),
            'frequency': 'MONTHLY',
            'billing_day': '1',
        })
        self.assertEqual(resp_inv.status_code, 302)
        self.assertFalse(ManualSubscription.objects.filter(group=self.group, name='Hidden SIP').exists())

        # Delete removes ManualSubscription while keeping logged ledger expense
        self.client.force_login(self.user)
        self.client.post(reverse('expenses_subscription_delete', args=[sub.pk]))
        self.assertFalse(ManualSubscription.objects.filter(pk=sub.pk).exists())
        self.assertTrue(Expense.objects.filter(group=self.group, dedupe_key=dkey).exists())

    def test_manual_subscription_online_automatch_link_and_cash_autolog(self):
        from django.utils import timezone
        from tracker.models import AccountGroup
        from .ingestion import build_expense
        from .models import ManualSubscription
        from .parsing import ParsedTransaction
        from .subscriptions import auto_log_due_subscriptions, pending_subscriptions_for_month

        household_cat = ExpenseCategory.objects.get(group=self.group, name='Househelp')
        rent_cat = ExpenseCategory.objects.get(group=self.group, name='Bills & Utilities')
        transfers_cat = ExpenseCategory.objects.get(group=self.group, name='Transfers')
        today = timezone.localdate()
        first_of_month = today.replace(day=1)

        # 1. Online subscription with VPA match_keyword auto-links incoming UPI alert & prevents double-counting
        maid_sub = ManualSubscription.objects.create(
            group=self.group, name='Maid', amount=Decimal('4000.00'),
            category=household_cat, frequency='MONTHLY', payment_mode='ONLINE',
            match_keyword='sita@okaxis', billing_day=1, start_date=first_of_month,
            created_by=self.user,
        )
        parsed_upi = ParsedTransaction(
            amount=Decimal('4000.00'), direction='DEBIT', txn_date=today,
            merchant='UPI · sita@okaxis', merchant_raw='VPA ******sita@okaxis',
            merchant_key='SITAOKAXIS', channel='UPI', instrument='BANK_ACCOUNT',
        )
        exp_maid, created = build_expense(
            self.group, parsed_upi, source='EMAIL', member=self.user,
            message_id='upi-maid-dec', dedupe_key='gm:upi-maid-dec',
        )
        self.assertTrue(created)
        self.assertEqual(exp_maid.manual_subscription, maid_sub)
        self.assertEqual(exp_maid.category, household_cat)

        # Clicking Log Cash on an already online-matched month must NOT duplicate
        self.client.force_login(self.user)
        self.client.post(reverse('expenses_subscription_log', args=[maid_sub.pk]))
        self.assertEqual(Expense.objects.filter(group=self.group, manual_subscription=maid_sub).count(), 1)

        # subscription_summary reports ONLINE status and single ₹4,000 total
        fy_start = today.year if today.month >= 4 else today.year - 1
        subs_data = subscription_summary(self.group, fy_start, today=today)
        maid_entry = next(s for s in subs_data['manual_subscriptions'] if s.pk == maid_sub.pk)
        self.assertEqual(maid_entry.current_month_status, 'ONLINE')
        maid_svc = next(s for s in subs_data['services'] if s['name'] == 'Maid')
        self.assertEqual(maid_svc['total'], Decimal('4000.00'))

        # 2. Online subscription without keyword: appears in pending with candidate -> 1-click link + learn_keyword
        maint_sub = ManualSubscription.objects.create(
            group=self.group, name='Society Maintenance', amount=Decimal('5500.00'),
            category=rent_cat, frequency='MONTHLY', payment_mode='ONLINE',
            billing_day=5, start_date=first_of_month, created_by=self.user,
        )
        maint_exp = Expense.objects.create(
            group=self.group, amount=Decimal('5500.00'), direction='DEBIT', txn_date=today,
            merchant='UPI · mygate@icici', merchant_raw='VPA mygate@icici', merchant_key='MYGATEICICI',
            category=transfers_cat, category_source='AI', source='EMAIL',
        )
        pending = pending_subscriptions_for_month(self.group, today.year, today.month)
        maint_pending = next(p for p in pending if p['sub'].pk == maint_sub.pk)
        self.assertIn(maint_exp, maint_pending['candidates'])

        resp_link = self.client.post(reverse('expenses_subscription_link', args=[maint_sub.pk]), {
            'expense_id': str(maint_exp.pk),
            'learn_keyword': '1',
        })
        self.assertEqual(resp_link.status_code, 302)
        maint_exp.refresh_from_db()
        maint_sub.refresh_from_db()
        self.assertEqual(maint_exp.manual_subscription, maint_sub)
        self.assertEqual(maint_exp.category, rent_cat)
        self.assertEqual(maint_sub.match_keyword, 'mygate@icici')
        self.assertEqual(pending_subscriptions_for_month(self.group, today.year, today.month), [])

        # Cross-household link blocked
        other_group = AccountGroup.objects.create(name='Other Sub Link')
        foreign_exp = Expense.objects.create(
            group=other_group, amount=Decimal('5500.00'), direction='DEBIT', txn_date=today, merchant='Foreign',
        )
        resp_foreign = self.client.post(reverse('expenses_subscription_link', args=[maint_sub.pk]), {
            'expense_id': str(foreign_exp.pk),
        })
        self.assertEqual(resp_foreign.status_code, 404)

        # 3. Cash subscription with auto_log=True logs automatically on/after billing_day (idempotent)
        car_sub = ManualSubscription.objects.create(
            group=self.group, name='Car Cleaning', amount=Decimal('1200.00'),
            category=household_cat, frequency='MONTHLY', payment_mode='CASH',
            auto_log=True, billing_day=10, start_date=datetime.date(2026, 12, 1),
            created_by=self.user,
        )
        # Before billing day (Dec 9): 0 logged
        self.assertEqual(auto_log_due_subscriptions(self.group, today=datetime.date(2026, 12, 9)), 0)
        # On billing day (Dec 10): 1 logged
        self.assertEqual(auto_log_due_subscriptions(self.group, today=datetime.date(2026, 12, 10)), 1)
        # Re-run on Dec 11: idempotent (0 new)
        self.assertEqual(auto_log_due_subscriptions(self.group, today=datetime.date(2026, 12, 11)), 0)
        self.assertEqual(Expense.objects.filter(group=self.group, manual_subscription=car_sub).count(), 1)

        # 4. Dedicated /expenses/subscriptions/ page + Monthly ?subs=1 filter
        sub_page = self.client.get(reverse('expenses_subscriptions'))
        self.assertEqual(sub_page.status_code, 200)
        self.assertContains(sub_page, 'Maid')
        self.assertContains(sub_page, 'Society Maintenance')

        home_subs = self.client.get(reverse('expenses_home') + f'?m={today.year:04d}-{today.month:02d}&subs=1')
        self.assertEqual(home_subs.status_code, 200)
        sub_items = [e for d in home_subs.context['days'] for e in d['items']]
        self.assertIn(exp_maid, sub_items)

        # 5. Linking an online txn replaces an existing manual cash placeholder for the same month (no double count)
        from .subscriptions import link_expense_to_subscription
        car_online = Expense.objects.create(
            group=self.group, amount=Decimal('1200.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 12), merchant='UPI · carwash@okaxis', source='EMAIL',
        )
        link_expense_to_subscription(car_sub, car_online, learn_keyword=True)
        self.assertEqual(Expense.objects.filter(group=self.group, manual_subscription=car_sub).count(), 1)
        self.assertEqual(Expense.objects.get(group=self.group, manual_subscription=car_sub).pk, car_online.pk)

        # 6. Airtel email saying "Monthly Bill ... Total Amount Due" must still classify as TXN, never CardStatement
        from . import parsing
        self.assertEqual(
            parsing.classify(
                'ebill@airtel.com',
                "Monthly Bill for your Airtel Mobile 88528XXXXX - December'26",
                'Total Amount Due Rs. 529.82 Payment Due Date 16 Dec 2026',
            ),
            'TXN',
        )
        self.assertFalse(
            parsing.looks_like_card_statement(
                "Monthly Bill for your Airtel Mobile 88528XXXXX - December'26",
                'Total Amount Due Rs. 529.82 Payment Due Date 16 Dec 2026',
                has_pdf=True,
            ),
        )

        # 7. statement_unlock with missing pdf_blob returns graceful redirect without crashing
        from .models import CardStatement, PaymentSource
        c_test = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='7788')
        st_no_blob = CardStatement.objects.create(
            group=self.group, payment_source=c_test, status='NEEDS_PASSWORD', pdf_blob=None,
        )
        resp_nb = self.client.post(reverse('expenses_statement_unlock', args=[st_no_blob.pk]), {'password': 'test'})
        self.assertEqual(resp_nb.status_code, 302)
        st_no_blob.refresh_from_db()
        self.assertEqual(st_no_blob.status, 'NEEDS_PASSWORD')


class ExpensesSecurityAndPerfRegressionTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        from .categories import ensure_default_categories
        cache.clear()
        self.group = AccountGroup.objects.create(name='SecPerf Group')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(
            username='secperf_primary', password='pw', group=self.group, user_type='PRIMARY',
        )
        self.non_pf_user = User.objects.create_user(
            username='secperf_member', password='pw', group=self.group, user_type='ACCOUNT_HOLDER',
        )
        ensure_default_categories(self.group)
        self.cats = categories_by_name(self.group)

    def test_brand_knowledge_not_polluted_by_tenant_learning_or_ai(self):
        from .categories import categorise_expenses_with_ai, learn_category
        from .models import BrandKnowledge

        exp = Expense.objects.create(
            group=self.group, amount=Decimal('450.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 1), merchant='Private Clinic SecretName',
            merchant_key='PRIVATECLINICSECRETNAME',
        )
        learn_category(exp, self.cats['Eating Out'], self.user, apply_to_similar=False)
        self.assertFalse(BrandKnowledge.objects.filter(merchant_key='PRIVATECLINICSECRETNAME').exists())

        exp2 = Expense.objects.create(
            group=self.group, amount=Decimal('990.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='Another Secret Corp',
            merchant_key='ANOTHERSECRETCORP',
        )
        with mock.patch('expenses.categories.ai.ai_available', return_value=True), \
             mock.patch('expenses.categories.ai.categorise', return_value={exp2.pk: ('Shopping', 0.95)}):
            categorise_expenses_with_ai(self.group, [exp2])
        self.assertFalse(BrandKnowledge.objects.filter(merchant_key='ANOTHERSECRETCORP').exists())
        self.assertTrue(MerchantRule.objects.filter(group=self.group, merchant_key='ANOTHERSECRETCORP').exists())

    def test_non_portfolio_user_cannot_relink_investments_via_subscription_or_emi(self):
        inv_cat = self.cats['Investments']
        food_cat = self.cats['Eating Out']
        inv_exp = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 3), merchant='Zerodha SIP',
            merchant_key='ZERODHASIP', category=inv_cat, category_source='RULE',
            is_emi=True, emi_reference='9999', emi_total_installments=None,
        )
        self.client.force_login(self.non_pf_user)
        resp = self.client.post(reverse('expenses_subscription_add'), {
            'name': 'Probe SIP',
            'amount': '5000.00',
            'category': str(food_cat.pk),
            'frequency': 'MONTHLY',
            'payment_mode': 'ONLINE',
            'match_keyword': 'zerodha',
            'billing_day': '3',
            'start_date': '2026-12-01',
        })
        self.assertEqual(resp.status_code, 302)
        inv_exp.refresh_from_db()
        self.assertIsNone(inv_exp.manual_subscription_id)
        self.assertEqual(inv_exp.category_id, inv_cat.pk)

        # Adding a visible EMI with the same emi_reference must not mutate hidden Investments sibling EMI
        resp_emi = self.client.post(reverse('expense_add'), {
            'amount': '1000.00',
            'direction': 'DEBIT',
            'txn_date': '2026-12-04',
            'merchant': 'Laptop EMI',
            'category': str(food_cat.pk),
            'is_emi': 'on',
            'emi_reference': '9999',
            'emi_total_installments': '12',
        })
        self.assertEqual(resp_emi.status_code, 302)
        inv_exp.refresh_from_db()
        self.assertIsNone(inv_exp.emi_total_installments)

    def test_parsing_redos_and_html_to_text_linear_time(self):
        import time
        from .parsing import html_to_text, parse_last4

        t0 = time.monotonic()
        res = parse_last4('card ' + 'x' * 5000 + '!')
        elapsed_last4 = time.monotonic() - t0
        self.assertEqual(res, '')
        self.assertLess(elapsed_last4, 0.2)
        self.assertEqual(parse_last4('Card ending XXXX 4321 debited'), '4321')

        t1 = time.monotonic()
        txt = html_to_text('<script>' * 2000 + '</script><style>body{color:red}</style><p>Paid Rs. 500</p>')
        elapsed_html = time.monotonic() - t1
        self.assertLess(elapsed_html, 0.2)
        self.assertIn('Paid Rs. 500', txt)
        self.assertNotIn('color:red', txt)

    def test_statement_upload_reuses_locked_statement_and_enforces_session_lockout(self):
        from django.core.cache import cache
        from django.core.files.uploadedfile import SimpleUploadedFile

        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='8811')
        pdf_bytes = b'%PDF-1.4\n%fake-encrypted-statement-bytes\n%%EOF'

        def fake_locked_read(statement, data, password=''):
            statement.status = 'NEEDS_PASSWORD'
            statement.save(update_fields=['status'])
            return statement

        self.client.force_login(self.user)
        with mock.patch('expenses.views.read_pdf', side_effect=fake_locked_read) as mocked_read:
            for i in range(5):
                f = SimpleUploadedFile('stmt.pdf', pdf_bytes, content_type='application/pdf')
                resp = self.client.post(reverse('expenses_statement_upload'), {
                    'payment_source': str(card.pk),
                    'pdf': f,
                    'password': f'wrong{i}',
                })
                self.assertEqual(resp.status_code, 302)
            # All 5 attempts reused a single CardStatement row
            self.assertEqual(CardStatement.objects.filter(group=self.group).count(), 1)
            self.assertEqual(mocked_read.call_count, 5)

            # Clearing cache must NOT bypass session-mirrored lockout
            cache.clear()
            f_blocked = SimpleUploadedFile('stmt.pdf', pdf_bytes, content_type='application/pdf')
            resp_blocked = self.client.post(reverse('expenses_statement_upload'), {
                'payment_source': str(card.pk),
                'pdf': f_blocked,
                'password': 'wrong_after_cache_clear',
            })
            self.assertEqual(resp_blocked.status_code, 302)
            self.assertEqual(mocked_read.call_count, 5)

    def test_emi_tenure_invalid_expense_id_and_ai_audit_concurrent_lock(self):
        from django.core.cache import cache

        self.client.force_login(self.user)
        resp = self.client.post(reverse('expense_set_emi_tenure'), {
            'expense_id': 'not-an-int',
            'total_installments': '12',
        })
        self.assertEqual(resp.status_code, 302)

        lock_key = f'exp_ai_audit_lock:{self.group.pk}'
        cache.set(lock_key, 1, timeout=60)
        try:
            with mock.patch('expenses.views.ledger.ai_audit_expenses') as mocked_audit:
                resp_audit = self.client.post(reverse('expenses_ai_audit'))
            self.assertEqual(resp_audit.status_code, 302)
            mocked_audit.assert_not_called()
        finally:
            cache.delete(lock_key)

    def test_expenses_query_counts_deferred_pdf_blob_and_single_evaluate(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone
        from .anomaly import ai_detect_anomalies_for_expenses
        from .models import ManualSubscription

        card = PaymentSource.objects.create(group=self.group, kind='CREDIT_CARD', institution='HDFC', last4='5544')
        today = timezone.localdate()
        for i in range(10):
            Expense.objects.create(
                group=self.group, amount=Decimal('300.00') + i * 10, direction='DEBIT',
                txn_date=today.replace(day=max(1, (i % 15) + 1)),
                merchant=f'Shop {i % 3}', merchant_key=f'SHOP{i % 3}',
                category=self.cats['Eating Out'], payment_source=card, member=self.user,
            )
        st = CardStatement.objects.create(
            group=self.group, payment_source=card, status='PARSED',
            statement_date=today - datetime.timedelta(days=5),
            due_date=today + datetime.timedelta(days=10),
            total_due=Decimal('5000.00'), is_paid=False,
            pdf_blob=b'B' * 512,
        )
        ManualSubscription.objects.create(
            group=self.group, name='Maid', amount=Decimal('3000.00'),
            category=self.cats['Subscriptions'], frequency='MONTHLY',
            payment_mode='CASH', billing_day=5, start_date=today.replace(day=1),
            created_by=self.user,
        )

        self.client.force_login(self.user)
        # Warmup once
        self.client.get(reverse('expenses_home'))
        with CaptureQueriesContext(connection) as ctx_home:
            resp_home = self.client.get(reverse('expenses_home'))
        self.assertEqual(resp_home.status_code, 200)
        self.assertLessEqual(len(ctx_home), 35)
        writes = [q['sql'] for q in ctx_home.captured_queries if not q['sql'].lstrip().upper().startswith('SELECT')]
        self.assertEqual(writes, [])

        self.client.get(reverse('expenses_subscriptions'))
        with CaptureQueriesContext(connection) as ctx_subs:
            resp_subs = self.client.get(reverse('expenses_subscriptions'))
        self.assertEqual(resp_subs.status_code, 200)
        self.assertLessEqual(len(ctx_subs), 15)

        with CaptureQueriesContext(connection) as ctx_detail:
            resp_detail = self.client.get(reverse('expenses_statement_detail', args=[st.pk]))
        self.assertEqual(resp_detail.status_code, 200)
        self.assertTrue(resp_detail.context['has_pdf_blob'])
        blob_selects = [
            q['sql'] for q in ctx_detail.captured_queries
            if '"pdf_blob"' in q['sql'] and 'IS NOT NULL' not in q['sql']
        ]
        self.assertEqual(blob_selects, [])

        # Verify ai_detect_anomalies_for_expenses evaluates each expense once
        exps = list(Expense.objects.filter(group=self.group)[:3])
        with mock.patch('expenses.anomaly.ai.ai_available', return_value=False), \
             mock.patch('expenses.anomaly.evaluate', return_value=['High amount']) as mocked_eval:
            ai_detect_anomalies_for_expenses(exps, group=self.group)
        self.assertEqual(mocked_eval.call_count, 3)

    def test_pdf_text_uses_pypdf_configuration_without_legacy_mutation(self):
        import io
        import pypdf
        from pypdf import PdfWriter, filters as pypdf_filters
        from .statements import pdf_text

        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buf = io.BytesIO()
        writer.write(buf)

        orig_legacy = getattr(pypdf_filters, 'ZLIB_MAX_OUTPUT_LENGTH', None)
        with mock.patch.object(pypdf, 'apply_configuration', wraps=pypdf.apply_configuration) as mocked_cfg:
            extracted = pdf_text(buf.getvalue(), '')
        self.assertIsInstance(extracted, str)
        mocked_cfg.assert_called_once_with(zlib_maximum_output_length=20 * 1024 * 1024)
        self.assertEqual(getattr(pypdf_filters, 'ZLIB_MAX_OUTPUT_LENGTH', None), orig_legacy)


class RuleOverrideAndConflictTests(ExpenseTestCase):
    """Tests for 1st-override USER priority, same-txn re-edit, 2nd-txn conflict pause, and credit isolation."""

    def test_first_override_beats_ai_rule_and_brand_knowledge_on_future_txns(self):
        from .categories import categorise_expense, learn_category_detailed

        # 1. Existing AI rule -> user edits txn1 once to Kids (apply_to_similar=False)
        MerchantRule.objects.create(
            group=self.group, merchant_key='FRESHCORNER', merchant_label='Fresh Corner',
            category=self.cats['Groceries'], source='AI',
        )
        txn1 = self.add('450', 'Fresh Corner', datetime.date(2026, 12, 1), 'Groceries', category_source='AI')
        txn2_past = self.add('300', 'Fresh Corner', datetime.date(2026, 12, 2), 'Groceries', category_source='AI')

        res = learn_category_detailed(txn1, self.cats['Kids'], self.user, apply_to_similar=False)
        self.assertEqual(res.refiled, 0)
        self.assertEqual(res.rule_status, 'learned')
        self.assertEqual(res.conflict_categories, [])

        # Past AI transaction stays untouched when apply_to_similar=False
        txn2_past.refresh_from_db()
        self.assertEqual(txn2_past.category, self.cats['Groceries'])

        # Rule promoted to active USER rule -> future txn3 gets Kids
        rule = MerchantRule.objects.get(group=self.group, merchant_key='FRESHCORNER')
        self.assertEqual(rule.source, 'USER')
        self.assertEqual(rule.category, self.cats['Kids'])
        self.assertFalse(rule.is_conflicted)
        self.assertEqual(rule.last_expense_id, txn1.pk)

        txn3 = Expense(
            group=self.group, amount=Decimal('600.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Fresh Corner', merchant_key='FRESHCORNER',
        )
        categorise_expense(txn3, self.cats)
        self.assertEqual(txn3.category, self.cats['Kids'])
        self.assertEqual(txn3.category_source, 'RULE')

        # 2. BrandKnowledge merchant (SWIGGY -> Eating Out): 1st user override to Groceries wins on future txns
        sw1 = self.add('550', 'Swiggy', datetime.date(2026, 12, 3), 'Eating Out', category_source='KEYWORD')
        sw_res = learn_category_detailed(sw1, self.cats['Groceries'], self.user, apply_to_similar=False)
        self.assertEqual(sw_res.rule_status, 'learned')

        sw2 = Expense(
            group=self.group, amount=Decimal('720.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 6), merchant='Swiggy', merchant_key='SWIGGY',
        )
        categorise_expense(sw2, self.cats)
        self.assertEqual(sw2.category, self.cats['Groceries'])
        self.assertEqual(sw2.category_source, 'RULE')

    def test_same_transaction_reedit_updates_without_false_conflict(self):
        from .categories import categorise_expense, learn_category_detailed

        txn1 = self.add('999', 'MultiMart', datetime.date(2026, 12, 1), None, category_source='NONE')
        r1 = learn_category_detailed(txn1, self.cats['Shopping'], self.user, apply_to_similar=False)
        self.assertEqual(r1.rule_status, 'learned')

        # User immediately fixes typo on the SAME txn1 -> Kids (NOT a conflict!)
        r2 = learn_category_detailed(txn1, self.cats['Kids'], self.user, apply_to_similar=False)
        self.assertEqual(r2.rule_status, 'updated')
        self.assertEqual(r2.conflict_categories, [])

        rule = MerchantRule.objects.get(group=self.group, merchant_key=txn1.merchant_key)
        self.assertFalse(rule.is_conflicted)
        self.assertEqual(rule.category, self.cats['Kids'])

        txn2 = Expense(
            group=self.group, amount=Decimal('450.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 4), merchant='MultiMart', merchant_key=txn1.merchant_key,
        )
        categorise_expense(txn2, self.cats)
        self.assertEqual(txn2.category, self.cats['Kids'])
        self.assertEqual(txn2.review_reason, '')

    def test_second_different_txn_override_marks_conflicted_and_blocks_blind_autocat(self):
        from .categories import _user_examples, categorise_expense, categorise_expenses_with_ai, learn_category_detailed

        # Use STARBUCKS (single-purpose BrandKnowledge entry, not a multi-category marketplace)
        # to verify conflict circuit-breaks BOTH BrandKnowledge & AI.
        txn1 = self.add('1500', 'Starbucks', datetime.date(2026, 12, 1), 'Eating Out', category_source='KEYWORD')
        r1 = learn_category_detailed(txn1, self.cats['Groceries'], self.user, apply_to_similar=False)
        self.assertEqual(r1.rule_status, 'learned')

        txn2 = self.add('2200', 'Starbucks', datetime.date(2026, 12, 2), 'Groceries', category_source='RULE')
        r2 = learn_category_detailed(txn2, self.cats['Kids'], self.user, apply_to_similar=False)
        self.assertEqual(r2.rule_status, 'conflicted')
        self.assertEqual(r2.conflict_categories, ['Groceries', 'Kids'])

        rule = MerchantRule.objects.get(group=self.group, merchant_key='STARBUCKS')
        self.assertTrue(rule.is_conflicted)
        self.assertEqual(rule.conflict_categories, ['Groceries', 'Kids'])

        # Future txn3 must NOT fall through to BrandKnowledge (Eating Out) or auto-assign Kids
        txn3 = Expense.objects.create(
            group=self.group, amount=Decimal('890.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Starbucks', merchant_key='STARBUCKS',
        )
        categorise_expense(txn3, self.cats)
        self.assertIsNone(txn3.category)
        self.assertEqual(txn3.category_source, 'NONE')
        self.assertEqual(txn3.review_reason, 'RULE_CONFLICT')
        self.assertTrue(txn3.needs_review)
        self.assertTrue(txn3.needs_triage)
        txn3.save(update_fields=['category', 'category_source', 'review_reason'])

        # AI batch categorizer must SKIP conflicted txn3 and not call AI or overwrite it
        with (
            mock.patch('expenses.categories.ai.ai_available', return_value=True),
            mock.patch('expenses.categories.ai.categorise', return_value={txn3.pk: ('Eating Out', 0.99)}) as mocked_ai,
        ):
            updated = categorise_expenses_with_ai(self.group, [txn3])
        self.assertEqual(updated, 0)
        mocked_ai.assert_not_called()
        txn3.refresh_from_db()
        self.assertIsNone(txn3.category)
        self.assertEqual(txn3.review_reason, 'RULE_CONFLICT')

        # Conflicted merchant excluded from few-shot examples
        examples = _user_examples(self.group)
        self.assertFalse(any(m.upper() == 'STARBUCKS' for m, _ in examples))

        # Explicit apply_to_similar=True resets conflict state
        r3 = learn_category_detailed(txn3, self.cats['Eating Out'], self.user, apply_to_similar=True)
        self.assertEqual(r3.rule_status, 'learned')
        rule.refresh_from_db()
        self.assertFalse(rule.is_conflicted)
        self.assertEqual(rule.conflict_categories, [])
        self.assertEqual(rule.category, self.cats['Eating Out'])
        txn3.refresh_from_db()
        self.assertEqual(txn3.review_reason, '')

    def test_credit_refund_neither_hijacked_by_nor_conflicts_debit_rule(self):
        from .categories import categorise_expense, learn_category_detailed

        debit = self.add('1200', 'Amazon', datetime.date(2026, 12, 1), None, category_source='NONE')
        learn_category_detailed(debit, self.cats['Shopping'], self.user, apply_to_similar=True)

        # Incoming CREDIT refund for Amazon must get Refunds, NOT Shopping
        refund = Expense(
            group=self.group, amount=Decimal('1200.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 3), merchant='Amazon',
            merchant_raw='Amazon Refund', merchant_key='AMAZON',
        )
        categorise_expense(refund, self.cats)
        self.assertEqual(refund.category, self.cats['Refunds'])
        refund.save()

        # User confirming Refunds on the CREDIT row must NOT conflict the DEBIT Shopping rule
        res = learn_category_detailed(refund, self.cats['Refunds'], self.user, apply_to_similar=False)
        self.assertEqual(res.rule_status, 'unchanged')
        rule = MerchantRule.objects.get(group=self.group, merchant_key='AMAZON')
        self.assertFalse(rule.is_conflicted)
        self.assertEqual(rule.category, self.cats['Shopping'])

    def test_bank_credit_containing_credited_not_misfiled_as_cc_payment(self):
        from .categories import categorise_expense

        bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='4689',
        )
        for subject, merchant in (
            ('Salary Credited to your account', 'Acme Corp'),
            ('Alert: NEFT Credit received', 'NEFT Credit'),
        ):
            credit = Expense(
                group=self.group, amount=Decimal('50000.00'), direction='CREDIT',
                txn_date=datetime.date(2026, 12, 5), merchant=merchant,
                merchant_raw=merchant, email_subject=subject, payment_source=bank,
            )
            categorise_expense(credit, self.cats)
            # Non-refund bank deposits (salary / generic NEFT) must file as Transfers — neither CC Payment nor Refunds
            self.assertEqual(credit.category, self.cats['Transfers'], subject)

        # Genuine refund cue on a bank credit still resolves to Refunds
        bank_refund = Expense(
            group=self.group, amount=Decimal('375.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Unknown merchant',
            merchant_raw='', email_subject='Amazon has added a Refund Voucher to Your Account',
            payment_source=bank,
        )
        categorise_expense(bank_refund, self.cats)
        self.assertEqual(bank_refund.category, self.cats['Refunds'])

        # Explicit CRED payment credit still resolves to Credit Card Payment
        cred_credit = Expense(
            group=self.group, amount=Decimal('25000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 6), merchant='CRED',
            merchant_raw='VPA *****club@axisb', email_subject='Payment received via CRED',
        )
        categorise_expense(cred_credit, self.cats)
        self.assertEqual(cred_credit.category, self.cats['Credit Card Payment'])

    def test_non_portfolio_user_cannot_learn_or_conflict_investments_rule(self):
        from .categories import learn_category_detailed

        spouse = User.objects.create_user(
            username='spouse_rule_guard', password='pw', group=self.group, user_type='ACCOUNT_HOLDER',
        )
        MerchantRule.objects.create(
            group=self.group, merchant_key='SECRETBROKER', merchant_label='Secret Broker',
            category=self.cats['Investments'], source='USER',
        )
        exp = self.add('1000', 'Secret Broker', datetime.date(2026, 12, 4), 'Shopping', category_source='NONE')
        res = learn_category_detailed(exp, self.cats['Shopping'], spouse, apply_to_similar=False)
        self.assertEqual(res.rule_status, 'skipped')
        rule = MerchantRule.objects.get(group=self.group, merchant_key='SECRETBROKER')
        self.assertEqual(rule.category, self.cats['Investments'])
        self.assertFalse(rule.is_conflicted)


class AmbiguousUpiTriageTests(ExpenseTestCase):
    """Tests ensuring unsure UPI outflows ask 'Expense or Transfer?' instead of silently hiding as Transfers."""

    def test_opaque_masked_upi_vpa_flagged_and_skipped_by_ai(self):
        from .categories import (
            categorise_expenses_with_ai,
            is_ambiguous_upi_debit,
            mark_ambiguous_upi_pending,
        )

        upi_exp = Expense.objects.create(
            group=self.group, amount=Decimal('10.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='UPI · 9371@ybl', merchant_raw='VPA ******9371@ybl',
            merchant_key='9371YBL', channel='UPI', source='EMAIL',
            category=None, category_source='NONE',
        )
        self.assertTrue(is_ambiguous_upi_debit(upi_exp))

        marked = mark_ambiguous_upi_pending(self.group)
        self.assertEqual(marked, 1)
        upi_exp.refresh_from_db()
        self.assertEqual(upi_exp.review_reason, 'UPI_AMBIGUOUS')
        self.assertTrue(upi_exp.is_upi_ambiguous)
        self.assertTrue(upi_exp.needs_review)
        self.assertIsNone(upi_exp.category)
        # Counts as spend safely until user explicitly marks Transfer
        self.assertTrue(upi_exp.is_spend)

        # AI categorizer must NOT send opaque VPA to Gemini or assign Transfers
        with (
            mock.patch('expenses.categories.ai.ai_available', return_value=True),
            mock.patch('expenses.categories.ai.categorise', return_value={upi_exp.pk: ('Transfers', 0.95)}) as mocked_ai,
        ):
            updated = categorise_expenses_with_ai(self.group, [upi_exp])
        self.assertEqual(updated, 0)
        mocked_ai.assert_not_called()
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='9371YBL').exists())

    def test_ai_transfers_or_low_confidence_on_unpaired_upi_sets_upi_ambiguous_not_transfers(self):
        from .categories import categorise_expenses_with_ai

        person_upi = Expense.objects.create(
            group=self.group, amount=Decimal('250.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='Rajesh Sharma', merchant_raw='Rajesh Sharma',
            merchant_key='RAJESHSHARMA', channel='UPI', source='EMAIL',
            category=None, category_source='NONE',
        )
        with (
            mock.patch('expenses.categories.ai.ai_available', return_value=True),
            mock.patch('expenses.categories.ai.categorise', return_value={person_upi.pk: ('Transfers', 0.9)}),
        ):
            updated = categorise_expenses_with_ai(self.group, [person_upi])

        self.assertEqual(updated, 0)
        person_upi.refresh_from_db()
        self.assertIsNone(person_upi.category)
        self.assertEqual(person_upi.category_source, 'NONE')
        self.assertEqual(person_upi.review_reason, 'UPI_AMBIGUOUS')
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='RAJESHSHARMA').exists())

    def test_ai_runner_needs_review_caps_confidence_and_supports_uncategorised(self):
        from .ai import CategoryBatch, CategoryChoice, categorise

        with (
            mock.patch('expenses.ai.runner.ai_available', return_value=True),
            mock.patch(
                'expenses.ai.runner.gateway.generate_structured',
                return_value=CategoryBatch(
                    results=[
                        CategoryChoice(id=10, category='Uncategorised', confidence=0.8, needs_review=True),
                        CategoryChoice(id=11, category='Transfers', confidence=0.9, needs_review=True),
                    ]
                ),
            ),
        ):
            res = categorise(
                [
                    {'id': 10, 'merchant': 'Mystery Person', 'direction': 'DEBIT', 'channel': 'UPI'},
                    {'id': 11, 'merchant': 'Another Person', 'direction': 'DEBIT', 'channel': 'UPI'},
                ],
                ['Groceries', 'Transfers'],
                [],
            )
        self.assertEqual(res[10], ('Uncategorised', 0.45))
        self.assertEqual(res[11], ('Transfers', 0.45))

    def test_anomaly_audit_does_not_wipe_review_reason_and_triage_clears_it(self):
        from .anomaly import ai_detect_anomalies_for_expenses
        from .categories import learn_category_detailed

        upi_exp = Expense.objects.create(
            group=self.group, amount=Decimal('10.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='UPI · 9371@ybl', merchant_raw='VPA ******9371@ybl',
            merchant_key='9371YBL', channel='UPI', source='EMAIL',
            review_reason='UPI_AMBIGUOUS',
        )
        with (
            mock.patch('expenses.anomaly.ai.ai_available', return_value=True),
            mock.patch('expenses.anomaly.ai.detect_anomalies', return_value={}),
        ):
            ai_detect_anomalies_for_expenses([upi_exp], group=self.group)

        upi_exp.refresh_from_db()
        self.assertEqual(upi_exp.review_reason, 'UPI_AMBIGUOUS')
        self.assertTrue(upi_exp.needs_review)

        # User resolves as Transfer (learn_rule=False leaves no rule; clears review_reason)
        res = learn_category_detailed(upi_exp, self.cats['Transfers'], self.user, learn_rule=False)
        self.assertEqual(res.rule_status, 'unchanged')
        upi_exp.refresh_from_db()
        self.assertEqual(upi_exp.category, self.cats['Transfers'])
        self.assertEqual(upi_exp.review_reason, '')
        self.assertFalse(upi_exp.needs_review)


class StreamlinedCategoryMigrationTests(TestCase):
    """Verify 0015 lossless 25->13 remapping, collision handling, custom category preservation, and AI rule cleanup."""

    def test_0014_forward_migration_is_lossless_and_collision_safe(self):
        import importlib
        from django.apps import apps as django_apps
        from tracker.models import AccountGroup
        from .models import BrandKnowledge, CategoryTemplate, KeywordKnowledge, ManualSubscription

        mig = importlib.import_module('expenses.migrations.0015_expenses_overhaul_data')

        grp = AccountGroup.objects.create(name='Migration Audit Group')
        # Seed legacy categories alongside a pre-existing 'Eating Out' (collision test) and custom 'Pets'
        legacy_food = ExpenseCategory.objects.create(group=grp, name='Food & Dining', kind='SPEND')
        existing_eat = ExpenseCategory.objects.create(group=grp, name='Eating Out', kind='SPEND')
        legacy_house = ExpenseCategory.objects.create(group=grp, name='Household & Services', kind='SPEND')
        legacy_rent = ExpenseCategory.objects.create(group=grp, name='Rent & Housing', kind='SPEND')
        legacy_trans = ExpenseCategory.objects.create(group=grp, name='Transport', kind='SPEND')
        legacy_edu = ExpenseCategory.objects.create(group=grp, name='Education', kind='SPEND')
        legacy_other = ExpenseCategory.objects.create(group=grp, name='Other', kind='SPEND')
        legacy_inc = ExpenseCategory.objects.create(group=grp, name='Income & Refunds', kind='INCOME')
        legacy_travel = ExpenseCategory.objects.create(group=grp, name='Travel', kind='SPEND')
        legacy_transfers = ExpenseCategory.objects.create(group=grp, name='Transfers', kind='TRANSFER')
        custom_pets = ExpenseCategory.objects.create(group=grp, name='Pets', kind='SPEND')

        e_food = Expense.objects.create(group=grp, amount=Decimal('500'), txn_date=datetime.date(2026, 12, 1), merchant='Zomato', category=legacy_food)
        e_eat = Expense.objects.create(group=grp, amount=Decimal('300'), txn_date=datetime.date(2026, 12, 1), merchant='Cafe', category=existing_eat)
        e_house = Expense.objects.create(group=grp, amount=Decimal('4000'), txn_date=datetime.date(2026, 12, 1), merchant='Maid', category=legacy_house)
        e_trans = Expense.objects.create(group=grp, amount=Decimal('200'), txn_date=datetime.date(2026, 12, 1), merchant='Uber', category=legacy_trans)
        e_edu = Expense.objects.create(group=grp, amount=Decimal('9000'), txn_date=datetime.date(2026, 12, 1), merchant='School', category=legacy_edu)
        e_other = Expense.objects.create(group=grp, amount=Decimal('700'), txn_date=datetime.date(2026, 12, 1), merchant='Misc', category=legacy_other)
        e_inc = Expense.objects.create(group=grp, amount=Decimal('205'), direction='CREDIT', txn_date=datetime.date(2026, 12, 1), merchant='Amazon', category=legacy_inc)
        e_pets = Expense.objects.create(group=grp, amount=Decimal('1100'), txn_date=datetime.date(2026, 12, 1), merchant='Vet', category=custom_pets)

        msub_maid = ManualSubscription.objects.create(group=grp, name='Maid', amount=Decimal('4000'), category=legacy_house)
        msub_rent = ManualSubscription.objects.create(group=grp, name='Maintenance', amount=Decimal('5500'), category=legacy_rent)

        r_food = MerchantRule.objects.create(group=grp, merchant_key='MYCAFE', merchant_label='My Cafe', category=legacy_food, source='USER')
        r_other = MerchantRule.objects.create(group=grp, merchant_key='MISCSTORE', merchant_label='Misc Store', category=legacy_other, source='AI')
        r_poison_cc = MerchantRule.objects.create(group=grp, merchant_key='CLUBAXISB', merchant_label='UPI · club@axisb', category=legacy_travel, source='AI')
        r_poison_upi = MerchantRule.objects.create(group=grp, merchant_key='9371YBL', merchant_label='UPI · 9371@ybl', category=legacy_transfers, source='AI')
        r_user_upi = MerchantRule.objects.create(group=grp, merchant_key='MOMOKAXIS', merchant_label='UPI · mom@okaxis', category=legacy_transfers, source='USER')

        # Also test stale BrandKnowledge/KeywordKnowledge rows
        BrandKnowledge.objects.update_or_create(
            merchant_key='IKEA', defaults={'display_name': 'IKEA', 'category_name': 'Household & Services', 'icon': 'chair', 'source': 'SEED'},
        )
        KeywordKnowledge.objects.update_or_create(
            keyword='ATM', defaults={'category_name': 'Cash Withdrawal', 'icon': 'local_atm', 'sort_order': 30},
        )

        mig.migrate_categories_and_rules_forward(django_apps, None)

        # Canonical 13 CategoryTemplate rows
        self.assertEqual(CategoryTemplate.objects.count(), 13)
        # Group has 13 canonical + 1 preserved custom 'Pets' = 14
        grp_cat_names = set(ExpenseCategory.objects.filter(group=grp).values_list('name', flat=True))
        self.assertEqual(len(grp_cat_names), 14)
        self.assertIn('Pets', grp_cat_names)
        self.assertNotIn('Food & Dining', grp_cat_names)
        self.assertNotIn('Other', grp_cat_names)
        self.assertNotIn('Income & Refunds', grp_cat_names)

        # Every expense remapped losslessly
        for exp_obj, expected_name in (
            (e_food, 'Eating Out'),
            (e_eat, 'Eating Out'),
            (e_house, 'Househelp'),
            (e_trans, 'Travel'),
            (e_edu, 'Kids'),
            (e_other, 'Shopping'),
            (e_inc, 'Refunds'),
            (e_pets, 'Pets'),
        ):
            exp_obj.refresh_from_db()
            self.assertEqual(exp_obj.category.name, expected_name)

        msub_maid.refresh_from_db()
        msub_rent.refresh_from_db()
        self.assertEqual(msub_maid.category.name, 'Househelp')
        self.assertEqual(msub_rent.category.name, 'Bills & Utilities')

        # Rules: USER food rule remapped, 'Other' rule deleted, poisoned AI rules deleted, USER UPI rule preserved
        r_food.refresh_from_db()
        self.assertEqual(r_food.category.name, 'Eating Out')
        self.assertFalse(MerchantRule.objects.filter(pk=r_other.pk).exists())
        self.assertFalse(MerchantRule.objects.filter(pk=r_poison_cc.pk).exists())
        self.assertFalse(MerchantRule.objects.filter(pk=r_poison_upi.pk).exists())
        self.assertTrue(MerchantRule.objects.filter(pk=r_user_upi.pk).exists())

        # BrandKnowledge & KeywordKnowledge updated cleanly
        self.assertEqual(BrandKnowledge.objects.get(merchant_key='IKEA').category_name, 'Shopping')
        self.assertEqual(BrandKnowledge.objects.get(merchant_key='CLUBAXISB').category_name, 'Credit Card Payment')
        self.assertEqual(BrandKnowledge.objects.get(merchant_key='FIRSTCRY').category_name, 'Kids')
        self.assertFalse(KeywordKnowledge.objects.filter(keyword='ATM').exists())
        self.assertEqual(KeywordKnowledge.objects.get(keyword='MAID').category_name, 'Househelp')


class IciciDetectionAndRedosTests(ExpenseTestCase):
    ICICI_SENDER = 'credit_cards@icicibank.com'
    ICICI_SUBJECT = 'Transaction alert for your ICICI Bank Credit Card'
    ICICI_EXACT_BODY = (
        'Dear Customer,Your ICICI Bank Credit Card XX6028 has been used for a transaction of '
        'INR 5,005.00 on Dec 28, 2026 at 05:07:37. Info: AMAZON PAY IN GROCERY.The Available '
        'Credit Limit on your card is INR 8,69,995.00 and Total Credit Limit is INR 8,75,000.00. '
        'The above limits are a total of the limits of all the Credit Cards issued to the primary '
        'card holder, including any supplementary cards.In case you have not done this transaction, '
        'to report it please call on 18002662 or SMS BLOCK space 6028 to 9215676766 from your '
        'registered mobile number and if you are outside India, call on 04071403333.In case you '
        'require any further information, you may call our Customer Care or write to us at '
        'customer.care@icicibank.com Contact your RM @ Express Relationship Banking 022-44400000.'
        'Never share your OTP, URN, CVV or passwords with anyone even if the person claims to be '
        'a bank employee.Sincerely,Team ICICI Bank'
    )
    ICICI_RECEIVED = datetime.datetime(
        2026, 12, 28, 17, 8, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)),
    )

    def test_exact_icici_xx6028_plain_and_html_detected_and_categorised_as_groceries(self):
        from .parsing import html_to_text
        from .sync import GMAIL_QUERY, ingest_email

        self.assertIn('"has been used for"', GMAIL_QUERY)

        html_body = (
            '<div><p>Dear Customer,</p>'
            '<p>Your ICICI Bank Credit Card XX6028 has been used for a transaction of INR 5,005.00 '
            'on Dec 28, 2026 at 05:07:37. Info: AMAZON PAY IN GROCERY.</p>'
            '<p>The Available Credit Limit on your card is INR 8,69,995.00 and Total Credit Limit '
            'is INR 8,75,000.00.</p>'
            '<p>In case you have not done this transaction, to report it please call on 18002662 '
            'or SMS BLOCK space 6028 to 9215676766 from your registered mobile number.</p>'
            '<p>In case you require any further information, you may call our Customer Care or '
            'write to us at customer.care@icicibank.com Contact your RM @ Express Relationship '
            'Banking 022-44400000.</p>'
            '<p>Never share your OTP, URN, CVV or passwords with anyone even if the person claims '
            'to be a bank employee.</p>'
            '<p>Sincerely,<br>Team ICICI Bank</p></div>'
        )
        variants = [
            ('plain', self.ICICI_EXACT_BODY),
            ('html', html_to_text(html_body)),
        ]
        for label, body in variants:
            self.assertEqual(classify(self.ICICI_SENDER, self.ICICI_SUBJECT, body), 'TXN', label)
            parsed = parse_transaction(self.ICICI_SENDER, self.ICICI_SUBJECT, body, self.ICICI_RECEIVED)
            self.assertIsNotNone(parsed, label)
            self.assertEqual(parsed.amount, Decimal('5005.00'), label)
            self.assertEqual(parsed.direction, 'DEBIT', label)
            self.assertEqual(parsed.txn_date, datetime.date(2026, 12, 28), label)
            self.assertEqual(parsed.txn_time, datetime.time(5, 7, 37), label)
            self.assertEqual(parsed.last4, '6028', label)
            self.assertEqual(parsed.instrument, 'CREDIT_CARD', label)
            self.assertEqual(parsed.institution, 'ICICI Bank', label)
            self.assertEqual(parsed.channel, 'CARD', label)
            self.assertEqual(parsed.merchant_raw, 'AMAZON PAY IN GROCERY', label)
            self.assertEqual(parsed.merchant, 'Amazon Fresh', label)
            self.assertEqual(parsed.merchant_key, 'AMAZONFRESH', label)
            self.assertEqual(
                brand_category(parsed.merchant_key, f'{parsed.merchant} {parsed.merchant_raw}'),
                'Groceries',
                label,
            )

        # End-to-end ingest_email creates the expected Groceries expense on ICICI Bank ••6028
        acct = GmailAccount.objects.create(group=self.group, user=self.user, email='icici_test@example.com')
        kind, exp = ingest_email(
            acct, 'msg_icici_6028', self.ICICI_SENDER, self.ICICI_SUBJECT,
            self.ICICI_EXACT_BODY, self.ICICI_RECEIVED,
        )
        self.assertEqual(kind, 'TXN')
        self.assertIsNotNone(exp)
        self.assertEqual(exp.amount, Decimal('5005.00'))
        self.assertEqual(exp.merchant, 'Amazon Fresh')
        self.assertEqual(exp.merchant_key, 'AMAZONFRESH')
        self.assertEqual(exp.category.name, 'Groceries')
        self.assertEqual(exp.channel, 'CARD')
        self.assertEqual(exp.payment_source.kind, 'CREDIT_CARD')
        self.assertEqual(exp.payment_source.institution, 'ICICI Bank')
        self.assertEqual(exp.payment_source.last4, '6028')

    def test_without_otp_and_no_pin_card_alerts_classify_as_txn_while_real_otp_stays_ignored(self):
        # Genuine card charge alerts that happen to mention OTP -> MUST classify as TXN
        txn_cases = [
            (
                'alerts@hdfcbank.net',
                'A charge just happened on your Credit Card without OTP',
                'Dear Customer, Rs 1,999.00 has been spent on your HDFC Bank Credit Card ending 8066 '
                'at OPENAI on 22-12-2026 without OTP.',
            ),
            (
                'alerts@hdfcbank.net',
                'This Credit Card transaction did not need OTP or PIN',
                'Dear Customer, Rs 500.00 has been spent on your HDFC Bank Credit Card ending 8066 '
                'at APPLE.COM/BILL on 27-11-2026. This transaction did not need OTP or PIN.',
            ),
            (
                'credit_cards@icicibank.com',
                'Alert',
                'Card XX6028 used for INR 450.00 at SWIGGY. Never share your OTP, URN, CVV or passwords with anyone.',
            ),
        ]
        for sender, subj, body in txn_cases:
            self.assertEqual(classify(sender, subj, body), 'TXN', subj)

        # Genuine OTP verification messages -> MUST remain IGNORED
        otp_cases = [
            ('alerts@hdfcbank.net', 'OTP', 'Your OTP for transaction of Rs 500.00 is 123456. Do not share.'),
            (
                'alerts@icicibank.com',
                'OTP For online Ecom Transaction',
                'Dear Customer, 654321 is your OTP for transaction of INR 5,005.00 on ICICI Bank Credit Card XX6028. '
                'Do not share this OTP.',
            ),
            (
                'alerts@axisbank.com',
                'One Time Password',
                'One Time Password (OTP) is 482910 for Rs. 1,200.00 at SWIGGY.',
            ),
            (
                'alerts@sbicard.com',
                'Transaction OTP',
                'Use OTP 991122 to complete your purchase of INR 2,000.00 on SBI Card XX1234.',
            ),
            (
                'alerts@hdfcbank.net',
                'Alert',
                'OTP: 123456 for transaction of Rs 500.00.',
            ),
        ]
        for sender, subj, body in otp_cases:
            self.assertEqual(classify(sender, subj, body), 'IGNORED', subj)

    def test_dotted_merchants_preserved_and_zero_space_sentence_stop_works(self):
        from .parsing import parse_merchant

        self.assertEqual(
            parse_merchant('Info: APPLE.COM/BILL.The Available Credit Limit is INR 50,000.00')[0],
            'APPLE.COM/BILL',
        )
        self.assertEqual(
            parse_merchant('Spent Rs 999.00 at CULT.FIT on 05-10-2026.')[0],
            'CULT.FIT',
        )
        self.assertEqual(
            parse_merchant('Spent Rs 999.00 at AMAZON.IN on 05-10-2026.')[0],
            'AMAZON.IN',
        )

    def test_is_statement_payment_description_unified_contract(self):
        from .parsing import is_statement_payment_description

        for desc in (
            'PAYMENT RECEIVED THANK YOU',
            'BPPY CC PAYMENT',
            'BBPS CC TRANSFER',
            'CRED.CLUB PAYMENT',
            'NEFT CR',
            'AUTOPAY PAYMENT 12345',
            'AUTODEBIT',
            'PAYMENT - HDFC',
            'CR - PAYMENT',
            'BILLPAY HDFC',
        ):
            self.assertTrue(is_statement_payment_description(desc), desc)

        for desc in (
            'REFUND - AMAZON',
            'CASHBACK CREDIT',
            'LATE PAYMENT FEE',
            'INTEREST CHARGES',
            'IGST-CI@18%',
            'AUTOPAY NETFLIX',
            'SWIGGY INSTAMART',
        ):
            self.assertFalse(is_statement_payment_description(desc), desc)

    def test_parsing_regexes_are_linear_time_under_redos_inputs(self):
        import time
        from . import parsing

        # Prime knowledge caches once so timing measures regex work, not initial DB cache load
        parsing.normalize_merchant('AMAZON')

        for n in (600, 1200, 6000):
            checks = [
                ('_REF_RE', lambda n=n: parsing._REF_RE.search('ref' + ' ' * n + '!')),
                ('_TXN_AMOUNT_RE', lambda n=n: parsing._TXN_AMOUNT_RE.search('debited' + ' ' * n + '!')),
                ('_AMOUNT_SUFFIX_RE', lambda n=n: parsing._AMOUNT_SUFFIX_RE.search('1,' * n + '!')),
                (
                    'EMI_LOAN_REF',
                    lambda n=n: parsing.parse_emi_details('loan emi has been debited loan' + ' ' * n + '!', is_email=True),
                ),
                (
                    'EMI_PRIN_INT',
                    lambda n=n: parsing.parse_emi_details('EMI' + ', ' * (n // 2) + 'PRIN NB:' + ' ' * n + '!'),
                ),
                (
                    '_LINE_RE_spaces',
                    lambda n=n: parsing._LINE_RE.match('15/11/2026 x' + ' ' * n + 'Cr' + ' ' * n + '!'),
                ),
                (
                    '_LINE_RE_tokens',
                    lambda n=n: parsing._LINE_RE.match('15/11/2026 ' + '1.00 ' * (n // 5) + '!'),
                ),
                (
                    'parse_statement_lines',
                    lambda n=n: parsing.parse_statement_lines('15/11/2026 x' + ' ' * n + 'Cr' + ' ' * n + '!'),
                ),
            ]
            for name, fn in checks:
                t0 = time.perf_counter()
                fn()
                elapsed_ms = (time.perf_counter() - t0) * 1000
                self.assertLess(elapsed_ms, 50.0, f'{name} took {elapsed_ms:.2f}ms at n={n}')

        merchant_redos_cases = [
            ('info_10k_spaces', lambda: parsing.parse_merchant('Info: ab' + ' ' * 10000 + 'X')),
            ('info_20x2k_lines', lambda: parsing.parse_merchant(('Info: ab ' + ' ' * 2000 + 'X\n') * 20)),
            ('at_4k_spaces', lambda: parsing.parse_merchant('at ab' + ' ' * 4000 + 'X')),
        ]
        for name, fn in merchant_redos_cases:
            t0 = time.perf_counter()
            fn()
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 50.0, f'{name} took {elapsed_ms:.2f}ms')


class ExpenseCronCommandTests(ExpenseTestCase):
    """Ensure scheduled expenses commands propagate failures via CommandError and handle triaged rows cleanly."""

    def test_sync_expenses_raises_on_account_error_after_processing_all(self):
        from io import StringIO
        from django.core.management.base import CommandError
        from .sync import SyncResult

        GmailAccount.objects.create(
            group=self.group, user=self.user, email='ok@example.com', is_active=True,
        )
        GmailAccount.objects.create(
            group=self.group, user=self.user, email='bad@example.com', is_active=True,
        )

        def fake_sync(acct, **kwargs):
            if acct.email == 'bad@example.com':
                return SyncResult(error='token expired', complete=False)
            return SyncResult(transactions=2, complete=True)

        out, err = StringIO(), StringIO()
        with (
            mock.patch('expenses.management.commands.sync_expenses.sync_account', side_effect=fake_sync),
            mock.patch('expenses.management.commands.sync_expenses.auto_log_due_subscriptions', return_value=0) as mock_auto,
        ):
            with self.assertRaises(CommandError):
                call_command('sync_expenses', stdout=out, stderr=err)
        mock_auto.assert_called_once()
        self.assertIn('ok@example.com: 2 transactions', out.getvalue())
        self.assertIn('bad@example.com: token expired', err.getvalue())

    def test_ai_categorize_day_reports_triaged_rows_without_false_failure_warning(self):
        from io import StringIO
        from django.core.management.base import CommandError

        Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20), merchant='UPI · abcd@okaxis',
            merchant_key='UPIABCD', source='EMAIL', category=None, category_source='NONE',
            review_reason='UPI_AMBIGUOUS',
        )
        out = StringIO()
        with (
            mock.patch('expenses.ai.ai_available', return_value=True),
            mock.patch('expenses.management.commands.ai_categorize_day.categorise_expenses_with_ai') as mock_ai,
        ):
            call_command('ai_categorize_day', all_pending=True, stdout=out)
        mock_ai.assert_not_called()
        self.assertIn('1 awaiting manual triage', out.getvalue())
        self.assertNotIn('failed', out.getvalue().lower())

        with mock.patch('expenses.ai.ai_available', return_value=True):
            with self.assertRaises(CommandError):
                call_command('ai_categorize_day', '--date', 'bad-date', stdout=StringIO(), stderr=StringIO())

    def test_send_expense_summary_raises_on_email_failure(self):
        from io import StringIO
        from django.core.management.base import CommandError

        GmailAccount.objects.create(
            group=self.group, user=self.user, email='owner@example.com', is_active=True,
        )
        self.user.email = 'owner@example.com'
        self.user.save(update_fields=['email'])
        with (
            mock.patch(
                'expenses.management.commands.send_expense_summary.send_html_email',
                side_effect=RuntimeError('SMTP error'),
            ),
        ):
            with self.assertRaises(CommandError):
                call_command('send_expense_summary', month='2026-11', stdout=StringIO(), stderr=StringIO())











