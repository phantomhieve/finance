"""Targeted regression tests for statement de-duplication, shell absorption, and PDF view flows."""
from __future__ import annotations

import datetime
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from tracker.models import AccountGroup, User

from . import crypto
from .analytics import INVESTMENT_CATEGORY
from .categories import categories_by_name, ensure_default_categories
from .models import CardStatement, Expense, PaymentSource, StatementLine
from .parsing import ParsedLine
from .statements import _absorb_shells, find_duplicate, reconcile_refunds


@override_settings(SECRET_KEY='test-only-statements-secret-key-0123456789')
class StatementCleanupRegressionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.group = AccountGroup.objects.create(name='Statements Cleanup Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(
            username='primary_stmt_clean',
            email='primary_stmt_clean@example.com',
            password='pw',
            user_type='PRIMARY',
            group=self.group,
        )
        ensure_default_categories(self.group)
        self.cats = categories_by_name(self.group)
        self.card = PaymentSource.objects.create(
            group=self.group,
            kind='CREDIT_CARD',
            institution='HDFC Bank',
            last4='4321',
            owner=self.user,
        )

    def tearDown(self):
        cache.clear()

    def test_find_duplicate_batches_candidate_lines_in_single_query(self):
        """Line-overlap deduplication must fetch all candidate statement lines in one batched query."""
        target = None
        for idx in range(6):
            st = CardStatement.objects.create(
                group=self.group,
                payment_source=self.card,
                status='PARSED',
                statement_date=datetime.date(2026, 2, 1) + datetime.timedelta(days=idx),
            )
            base_amt = Decimal('1000.00') if idx == 5 else Decimal(f'{200 + idx * 50}.00')
            StatementLine.objects.bulk_create([
                StatementLine(
                    statement=st,
                    txn_date=datetime.date(2026, 3, 1 + offset),
                    description=f'MERCHANT {idx}-{offset}',
                    amount=base_amt + Decimal(offset),
                    is_credit=False,
                )
                for offset in range(5)
            ])
            if idx == 5:
                target = st

        incoming = CardStatement(group=self.group, payment_source=self.card)
        incoming_lines = [
            ParsedLine(
                txn_date=datetime.date(2026, 3, 1 + offset),
                description=f'MERCHANT 5-{offset}',
                amount=Decimal('1000.00') + Decimal(offset),
                is_credit=False,
            )
            for offset in range(5)
        ]

        # 1: card_family_ids, 2: distinct candidate statements, 3: single batched StatementLine fetch
        with self.assertNumQueries(3):
            match = find_duplicate(incoming, lines=incoming_lines)
        self.assertEqual(match, target)

        non_matching_lines = [
            ParsedLine(
                txn_date=datetime.date(2026, 3, 1 + offset),
                description=f'UNSEEN {offset}',
                amount=Decimal('9999.00') + Decimal(offset),
                is_credit=False,
            )
            for offset in range(5)
        ]
        with self.assertNumQueries(3):
            self.assertIsNone(find_duplicate(incoming, lines=non_matching_lines))

    def test_absorb_shells_uses_single_aggregate_query_for_bounds(self):
        """_absorb_shells should derive min/max txn_date in one aggregate query and retire matching shells."""
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            status='PARSED',
        )
        StatementLine.objects.bulk_create([
            StatementLine(statement=st, txn_date=datetime.date(2026, 3, 2), description='A', amount=Decimal('100.00')),
            StatementLine(statement=st, txn_date=datetime.date(2026, 3, 15), description='B', amount=Decimal('250.00')),
            StatementLine(statement=st, txn_date=datetime.date(2026, 3, 10), description='C', amount=Decimal('150.00')),
        ])
        shell = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            status='BODY_ONLY',
            statement_date=datetime.date(2026, 3, 15),
            is_paid=True,
            paid_at=datetime.date(2026, 3, 25),
            paid_amount=Decimal('500.00'),
        )

        with CaptureQueriesContext(connection) as ctx:
            _absorb_shells(st)

        line_queries = [q['sql'] for q in ctx.captured_queries if 'expenses_statementline' in q['sql'].lower()]
        self.assertEqual(len(line_queries), 1, line_queries)
        self.assertIn('MIN(', line_queries[0].upper())
        self.assertIn('MAX(', line_queries[0].upper())

        st.refresh_from_db()
        shell.refresh_from_db()
        self.assertEqual(st.period_start, datetime.date(2026, 3, 2))
        self.assertEqual(st.period_end, datetime.date(2026, 3, 15))
        self.assertEqual(st.statement_date, datetime.date(2026, 3, 15))
        self.assertTrue(st.is_paid)
        self.assertEqual(st.paid_amount, Decimal('500.00'))
        self.assertEqual(shell.status, 'DUPLICATE')
        self.assertEqual(shell.duplicate_of_id, st.pk)

        # Statement with no dates and no lines exits cleanly without setting dates.
        empty_st = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            status='PARSED',
        )
        _absorb_shells(empty_st)
        empty_st.refresh_from_db()
        self.assertIsNone(empty_st.period_start)
        self.assertIsNone(empty_st.period_end)

    def test_reconcile_refunds_excludes_investment_category(self):
        inv_cat = self.cats[INVESTMENT_CATEGORY]
        Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 3, 5),
            merchant='Zerodha Coin',
            merchant_key='ZERODHACOIN',
            category=inv_cat,
            payment_source=self.card,
        )
        credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 3, 7),
            merchant='Zerodha Coin',
            merchant_key='ZERODHACOIN',
            category=inv_cat,
            payment_source=self.card,
        )
        self.assertEqual(reconcile_refunds(self.group), 0)
        credit.refresh_from_db()
        self.assertIsNone(credit.refund_of_id)

    def test_statement_upload_and_unlock_shared_pdf_processing(self):
        """Verify _process_statement_pdf behavior across upload, duplicate redirect, and unlock."""
        self.client.force_login(self.user)
        pdf_bytes = b'%PDF-1.4\n%sample-statement\n%%EOF'

        # 1. Initial upload with no password -> NEEDS_PASSWORD does NOT record unlock failure.
        def fake_needs_pw(statement, data, password=''):
            statement.status = 'NEEDS_PASSWORD'
            statement.pdf_blob = crypto.encrypt_bytes(data)
            statement.save(update_fields=['status', 'pdf_blob'])
            return statement

        with mock.patch('expenses.views.statements.read_pdf', side_effect=fake_needs_pw):
            resp = self.client.post(reverse('expenses_statement_upload'), {
                'payment_source': str(self.card.pk),
                'pdf': SimpleUploadedFile('stmt.pdf', pdf_bytes, content_type='application/pdf'),
                'password': '',
            })
        self.assertEqual(resp.status_code, 302)
        st = CardStatement.objects.get(group=self.group)
        self.assertEqual(st.status, 'NEEDS_PASSWORD')
        self.assertFalse(self.client.session.get('_stmt_unlock_attempts'))

        # 2. Unlock with valid password + save_password=1 -> PARSED, saves password, runs pipeline.
        def fake_parsed(statement, data, password=''):
            statement.status = 'PARSED'
            statement.line_count = 3
            statement.matched_count = 1
            statement.added_count = 2
            statement.save(update_fields=['status', 'line_count', 'matched_count', 'added_count'])
            return statement

        with (
            mock.patch('expenses.views.statements.read_pdf', side_effect=fake_parsed) as mocked_read,
            mock.patch('expenses.views.statements.run_post_statement_pipeline', return_value={}) as mocked_pipe,
        ):
            resp_unlock = self.client.post(reverse('expenses_statement_unlock', args=[st.pk]), {
                'password': 'SecretPdfPassword!',
                'save_password': '1',
            })
        self.assertRedirects(resp_unlock, reverse('expenses_statement_detail', args=[st.pk]), fetch_redirect_response=False)
        mocked_read.assert_called_once()
        mocked_pipe.assert_called_once_with(self.group, statement=st, has_new_expenses=True)
        self.card.refresh_from_db()
        self.assertEqual(self.card.statement_password, 'SecretPdfPassword!')

        # 3. Uploading a duplicate PDF redirects to the original statement without running pipeline.
        def fake_duplicate(statement, data, password=''):
            statement.status = 'DUPLICATE'
            statement.duplicate_of = st
            statement.save(update_fields=['status', 'duplicate_of'])
            return statement

        with (
            mock.patch('expenses.views.statements.read_pdf', side_effect=fake_duplicate),
            mock.patch('expenses.views.statements.run_post_statement_pipeline', return_value={}) as mocked_pipe,
        ):
            resp_dup = self.client.post(reverse('expenses_statement_upload'), {
                'payment_source': str(self.card.pk),
                'pdf': SimpleUploadedFile('dup.pdf', b'%PDF-1.4\n%dup\n%%EOF', content_type='application/pdf'),
                'password': 'NewPasswordShouldNotSave!',
                'save_password': '1',
            })
        self.assertRedirects(resp_dup, reverse('expenses_statement_detail', args=[st.pk]), fetch_redirect_response=False)
        mocked_pipe.assert_not_called()
        self.card.refresh_from_db()
        self.assertEqual(self.card.statement_password, 'SecretPdfPassword!')
