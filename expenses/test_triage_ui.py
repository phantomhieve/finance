"""Tests for Expenses UPI triage UX, rule-override/conflict UI, settings guards, and transfer leg collapsing."""
from __future__ import annotations

import datetime
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from tracker.models import AccountGroup, User

from .categories import SYSTEM_CATEGORIES, categories_by_name, ensure_default_categories
from .models import CardStatement, Expense, ExpenseCategory, ManualSubscription, MerchantRule, PaymentSource, StatementLine
from .views._common import _collapse_transfer_legs


class TriageAndRuleUITests(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name='Triage UI Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(
            username='primary_ui',
            email='primary_ui@example.com',
            password='pw',
            user_type='PRIMARY',
            group=self.group,
        )
        self.spouse = User.objects.create_user(
            username='spouse_ui',
            email='spouse_ui@example.com',
            password='pw',
            user_type='ACCOUNT_HOLDER',
            group=self.group,
        )
        ensure_default_categories(self.group)
        self.cats = categories_by_name(self.group)
        self.bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='4689', owner=self.user,
        )
        self.card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='2555', owner=self.user,
        )
        self.client.force_login(self.user)

    def test_triage_endpoint_transfer_and_expense_with_remember_flag(self):
        upi1 = Expense.objects.create(
            group=self.group,
            amount=Decimal('10.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='UPI · 9371@ybl',
            merchant_raw='9371@ybl',
            merchant_key='9371YBL',
            channel='UPI',
            payment_source=self.bank,
            category=None,
            category_source='NONE',
            review_reason='UPI_AMBIGUOUS',
        )
        upi2 = Expense.objects.create(
            group=self.group,
            amount=Decimal('250.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 24),
            merchant='UPI · 9371@ybl',
            merchant_raw='9371@ybl',
            merchant_key='9371YBL',
            channel='UPI',
            payment_source=self.bank,
            category=None,
            category_source='NONE',
            review_reason='UPI_AMBIGUOUS',
        )

        # GET rejected (@require_POST)
        self.assertEqual(self.client.get(reverse('expense_triage', args=[upi1.pk])).status_code, 405)

        # Invalid decision returns 400 JSON
        bad = self.client.post(
            reverse('expense_triage', args=[upi1.pk]),
            {'decision': 'bogus'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(bad.status_code, 400)

        # 1-tap Not an Expense (Transfer) WITHOUT remember -> resolves only this row, no rule persisted
        resp = self.client.post(
            reverse('expense_triage', args=[upi1.pk]),
            {'decision': 'transfer', 'remember': '0'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['decision'], 'transfer')
        self.assertEqual(body['category']['name'], 'Transfers')
        self.assertTrue(body['spend_changed'])
        self.assertEqual(body['review_reason'], '')
        self.assertFalse(body['needs_review'])

        upi1.refresh_from_db()
        upi2.refresh_from_db()
        self.assertEqual(upi1.category, self.cats['Transfers'])
        self.assertEqual(upi1.category_source, 'USER')
        self.assertEqual(upi1.review_reason, '')
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='9371YBL').exists())
        # Second row untouched because remember=0
        self.assertIsNone(upi2.category)
        self.assertEqual(upi2.review_reason, 'UPI_AMBIGUOUS')

        # Now resolve second row as Expense -> Groceries WITH remember=1 -> creates USER rule
        groc = self.cats['Groceries']
        resp2 = self.client.post(
            reverse('expense_triage', args=[upi2.pk]),
            {'decision': 'expense', 'category': str(groc.pk), 'remember': '1'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp2.status_code, 200)
        body2 = resp2.json()
        self.assertTrue(body2['ok'])
        self.assertEqual(body2['category']['name'], 'Groceries')
        self.assertEqual(body2['review_reason'], '')
        upi2.refresh_from_db()
        self.assertEqual(upi2.category, groc)
        self.assertEqual(upi2.review_reason, '')
        self.assertTrue(
            MerchantRule.objects.filter(
                group=self.group, merchant_key='9371YBL', category=groc, source='USER', is_conflicted=False,
            ).exists()
        )

    def test_triage_rbac_and_cross_tenant_isolation(self):
        inv_cat = self.cats['Investments']
        groc = self.cats['Groceries']
        upi = Expense.objects.create(
            group=self.group,
            amount=Decimal('500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='UPI · friend@okaxis',
            merchant_key='FRIENDOKAXIS',
            channel='UPI',
            review_reason='UPI_AMBIGUOUS',
        )
        inv_exp = Expense.objects.create(
            group=self.group,
            amount=Decimal('25000.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='Zerodha',
            merchant_key='ZERODHA',
            category=inv_cat,
            category_source='KEYWORD',
        )

        # ACCOUNT_HOLDER cannot assign Investments via /triage/ or touch an Investments expense
        self.client.force_login(self.spouse)
        r_inv_cat = self.client.post(
            reverse('expense_triage', args=[upi.pk]),
            {'decision': 'expense', 'category': str(inv_cat.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_inv_cat.status_code, 404)

        r_inv_exp = self.client.post(
            reverse('expense_triage', args=[inv_exp.pk]),
            {'decision': 'transfer'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_inv_exp.status_code, 404)

        # ACCOUNT_HOLDER can triage non-investment UPI row into Groceries
        r_ok = self.client.post(
            reverse('expense_triage', args=[upi.pk]),
            {'decision': 'expense', 'category': str(groc.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_ok.status_code, 200)

        # Cross-household isolation
        other_group = AccountGroup.objects.create(name='Other Triage Group')
        other_group.config.feature_expenses = True
        other_group.config.save()
        outsider = User.objects.create_user(
            username='outsider_triage', password='pw', user_type='PRIMARY', group=other_group,
        )
        self.client.force_login(outsider)
        r_cross = self.client.post(
            reverse('expense_triage', args=[upi.pk]),
            {'decision': 'transfer'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_cross.status_code, 404)

    def test_quick_category_learns_first_override_and_flags_second_conflict(self):
        groc = self.cats['Groceries']
        shop = self.cats['Shopping']
        eat = self.cats['Eating Out']

        # Pre-existing AI rule categorising merchant as Groceries
        MerchantRule.objects.create(
            group=self.group, merchant_key='BIGSTORE', merchant_label='Big Store',
            category=groc, source='AI',
        )
        e1 = Expense.objects.create(
            group=self.group, amount=Decimal('600.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Big Store', merchant_key='BIGSTORE',
            category=groc, category_source='AI',
        )
        e2 = Expense.objects.create(
            group=self.group, amount=Decimal('900.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 15), merchant='Big Store', merchant_key='BIGSTORE',
            category=shop, category_source='RULE',
        )

        # 1st user edit (even without remember checked) learns Shopping and overrides AI rule
        r1 = self.client.post(
            reverse('expense_quick_category', args=[e1.pk]),
            {'category': str(shop.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r1.status_code, 200)
        b1 = r1.json()
        self.assertTrue(b1['ok'])
        self.assertEqual(b1['rule_status'], 'learned')
        rule = MerchantRule.objects.get(group=self.group, merchant_key='BIGSTORE')
        self.assertEqual(rule.source, 'USER')
        self.assertEqual(rule.category, shop)
        self.assertFalse(rule.is_conflicted)

        # 2nd edit on a DIFFERENT transaction to Eating Out triggers conflict
        r2 = self.client.post(
            reverse('expense_quick_category', args=[e2.pk]),
            {'category': str(eat.pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r2.status_code, 200)
        b2 = r2.json()
        self.assertTrue(b2['ok'])
        self.assertEqual(b2['rule_status'], 'conflicted')
        self.assertIn('Shopping', b2['conflict_categories'])
        self.assertIn('Eating Out', b2['conflict_categories'])

        rule.refresh_from_db()
        self.assertTrue(rule.is_conflicted)

    def test_settings_conflicted_rule_reenable_and_investments_isolation(self):
        groc = self.cats['Groceries']
        shop = self.cats['Shopping']
        inv = self.cats['Investments']

        conflicted = MerchantRule.objects.create(
            group=self.group,
            merchant_key='MULTI',
            merchant_label='Multi Store',
            category=shop,
            source='USER',
            is_conflicted=True,
            conflict_categories=['Groceries', 'Shopping'],
        )
        inv_conflicted = MerchantRule.objects.create(
            group=self.group,
            merchant_key='MIXEDBROKER',
            merchant_label='Mixed Broker',
            category=shop,
            source='USER',
            is_conflicted=True,
            conflict_categories=['Investments', 'Shopping'],
        )
        past_row = Expense.objects.create(
            group=self.group,
            amount=Decimal('450.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 12),
            merchant='Multi Store',
            merchant_key='MULTI',
            category=None,
            category_source='NONE',
            review_reason='RULE_CONFLICT',
        )

        # PRIMARY sees both conflicted rules in settings with Paused badge & count
        resp = self.client.get(reverse('expenses_settings'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['conflicted_rules_count'], 2)
        self.assertContains(resp, 'Paused / Mixed')
        self.assertContains(resp, 'Multi Store')
        self.assertContains(resp, 'Mixed Broker')
        self.assertContains(resp, 'Re-enable')

        # ACCOUNT_HOLDER must NOT see, edit, or delete a rule mentioning Investments in conflict_categories
        self.client.force_login(self.spouse)
        resp_sp = self.client.get(reverse('expenses_settings'))
        self.assertEqual(resp_sp.status_code, 200)
        self.assertEqual(resp_sp.context['conflicted_rules_count'], 1)
        self.assertContains(resp_sp, 'Multi Store')
        self.assertNotContains(resp_sp, 'Mixed Broker')
        self.assertEqual(
            self.client.post(reverse('expenses_rule_edit', args=[inv_conflicted.pk]), {'category': str(groc.pk)}).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse('expenses_rule_delete', args=[inv_conflicted.pk])).status_code,
            404,
        )
        self.assertTrue(MerchantRule.objects.filter(pk=inv_conflicted.pk).exists())

        # PRIMARY re-enables conflicted rule and re-files past row (clearing review_reason)
        self.client.force_login(self.user)
        resp_re = self.client.post(
            reverse('expenses_rule_edit', args=[conflicted.pk]),
            {'category': str(groc.pk), 'apply_past': '1'},
        )
        self.assertEqual(resp_re.status_code, 302)
        conflicted.refresh_from_db()
        past_row.refresh_from_db()
        self.assertFalse(conflicted.is_conflicted)
        self.assertEqual(conflicted.conflict_categories, [])
        self.assertEqual(conflicted.category, groc)
        self.assertEqual(past_row.category, groc)
        self.assertEqual(past_row.review_reason, '')
        self.assertEqual(inv.name, 'Investments')

    def test_system_categories_protected_from_delete_and_rename(self):
        for name in SYSTEM_CATEGORIES:
            cat = self.cats[name]
            resp_del = self.client.post(reverse('expenses_category_delete', args=[cat.pk]))
            self.assertEqual(resp_del.status_code, 302)
            self.assertTrue(ExpenseCategory.objects.filter(pk=cat.pk).exists(), f'{name} must not be deleted')

            resp_ren = self.client.post(
                reverse('expenses_category_edit', args=[cat.pk]),
                {'name': f'Renamed {name}', 'kind': 'SPEND', 'icon': cat.icon, 'hue': cat.hue},
            )
            self.assertEqual(resp_ren.status_code, 302)
            cat.refresh_from_db()
            self.assertEqual(cat.name, name)
            self.assertEqual(cat.kind, 'TRANSFER')

            # Customizing icon/hue while keeping name & kind succeeds
            resp_icon = self.client.post(
                reverse('expenses_category_edit', args=[cat.pk]),
                {'name': name, 'kind': 'TRANSFER', 'icon': 'sync_alt', 'hue': 200},
            )
            self.assertEqual(resp_icon.status_code, 302)
            cat.refresh_from_db()
            self.assertEqual(cat.icon, 'sync_alt')
            self.assertEqual(cat.hue, 200)

        # Settings page renders System badge for protected categories
        resp = self.client.get(reverse('expenses_settings'))
        self.assertContains(resp, 'Protected system category')

    def test_collapse_transfer_legs_cashback_delta_paired_fk_and_duplicate_credits(self):
        cc_cat = self.cats['Credit Card Payment']
        start = datetime.date(2026, 12, 1)
        end = datetime.date(2026, 12, 31)

        # Scenario A: Explicit paired_expense with ₹20 CRED cashback delta (Dec 26 screenshot)
        debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('143858.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='CRED',
            merchant_raw='*****club@axisb',
            merchant_key='CRED',
            channel='UPI',
            payment_source=self.bank,
            category=cc_cat,
            category_source='MATCH',
        )
        credit_email = Expense.objects.create(
            group=self.group,
            amount=Decimal('143878.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='Credit Card Bill Payment',
            payment_source=self.card,
            category=cc_cat,
            category_source='MATCH',
            paired_expense=debit,
        )
        # Duplicate statement credit leg for the same payment (without paired_expense set)
        credit_dup = Expense.objects.create(
            group=self.group,
            amount=Decimal('143878.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 27),
            merchant='Credit Card Bill Payment',
            payment_source=self.card,
            category=cc_cat,
            category_source='KEYWORD',
        )

        collapsed = _collapse_transfer_legs([debit, credit_email, credit_dup], self.group, start, end)
        self.assertEqual([e.pk for e in collapsed], [debit.pk])
        self.assertEqual(collapsed[0].paired_source, self.card)
        self.assertEqual(collapsed[0].cashback_delta, Decimal('20.00'))

        # Scenario B: Fuzzy fallback when paired_expense is NOT set yet
        credit_email.paired_expense = None
        credit_email.save(update_fields=['paired_expense'])
        debit_fresh = Expense.objects.select_related('category', 'payment_source').get(pk=debit.pk)
        credit_fresh = Expense.objects.select_related('category', 'payment_source').get(pk=credit_email.pk)
        collapsed_fuzzy = _collapse_transfer_legs([debit_fresh, credit_fresh], self.group, start, end)
        self.assertEqual([e.pk for e in collapsed_fuzzy], [debit.pk])
        self.assertEqual(collapsed_fuzzy[0].paired_source, self.card)
        self.assertEqual(collapsed_fuzzy[0].cashback_delta, Decimal('20.00'))

    def test_home_renders_upi_triage_strip_cashback_and_muted_unpaired_cc_credit(self):
        cc_cat = self.cats['Credit Card Payment']
        ref_cat = self.cats['Refunds']

        # Ambiguous UPI row
        Expense.objects.create(
            group=self.group,
            amount=Decimal('10.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='UPI · 9371@ybl',
            merchant_key='9371YBL',
            channel='UPI',
            payment_source=self.bank,
            category=None,
            category_source='NONE',
            review_reason='UPI_AMBIGUOUS',
        )
        # Paired CC payment with ₹20 cashback
        cc_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('143858.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='CRED',
            merchant_key='CRED',
            channel='UPI',
            payment_source=self.bank,
            category=cc_cat,
            category_source='MATCH',
        )
        Expense.objects.create(
            group=self.group,
            amount=Decimal('143878.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='Credit Card Bill Payment',
            payment_source=self.card,
            category=cc_cat,
            category_source='MATCH',
            paired_expense=cc_debit,
        )
        # Standalone unpaired CC payment credit on another day -> must render muted, NOT green -₹
        Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 10),
            merchant='HDFC Bank',
            payment_source=self.card,
            category=cc_cat,
            category_source='KEYWORD',
        )
        # Genuine Amazon Refund credit -> renders green -₹205
        Expense.objects.create(
            group=self.group,
            amount=Decimal('205.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='Amazon',
            merchant_key='AMAZON',
            category=ref_cat,
            category_source='KEYWORD',
        )

        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 27)):
            resp = self.client.get(reverse('expenses_home') + '?m=2026-12')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['triage_count'], 1)
        self.assertEqual(resp.context['upi_triage_count'], 1)
        self.assertContains(resp, 'Needs Check')
        self.assertContains(resp, 'Is this an expense or a transfer?')
        self.assertContains(resp, 'Not an Expense')
        self.assertContains(resp, '+₹20 cashback')
        self.assertContains(resp, '→ HDFC ••2555')
        # Unpaired CC payment credit should NOT have green "-₹5,000" refund formatting
        self.assertNotContains(resp, '-₹5,000')
        # Genuine refund DOES have "-₹205"
        self.assertContains(resp, '-₹205')

        # ?triage=1 filters down to the 1 ambiguous UPI item
        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 27)):
            resp_triage = self.client.get(reverse('expenses_home') + '?m=2026-12&triage=1')
        self.assertEqual(resp_triage.status_code, 200)
        self.assertEqual(resp_triage.context['row_count'], 1)

    @mock.patch('expenses.ingestion.settle_internal_movements')
    @mock.patch('expenses.views.statements.reconcile', return_value=(1, 1))
    @mock.patch('expenses.categories.ai_categorise_pending', return_value=0)
    def test_statement_reconcile_triggers_settlement(self, _ai, _rec, settle_mock):
        st = CardStatement.objects.create(
            group=self.group,
            payment_source=self.card,
            statement_date=datetime.date(2026, 12, 20),
            status='PARSED',
        )
        resp = self.client.post(reverse('expenses_statement_reconcile', args=[st.pk]))
        self.assertEqual(resp.status_code, 302)
        settle_mock.assert_called_once()

    def test_collapse_transfer_legs_never_swallows_retail_spend_or_tiny_upi_debits(self):
        cc_cat = self.cats['Credit Card Payment']
        groc = self.cats['Groceries']
        start = datetime.date(2026, 12, 1)
        end = datetime.date(2026, 12, 31)

        # Case 1: Unpaired ₹60 CC credit must NOT collapse onto ₹10 UPI debit
        tiny_upi = Expense.objects.create(
            group=self.group,
            amount=Decimal('10.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='UPI · 9371@ybl',
            merchant_key='9371YBL',
            channel='UPI',
            payment_source=self.bank,
            category=None,
            category_source='NONE',
            review_reason='UPI_AMBIGUOUS',
        )
        small_cc_credit = Expense.objects.create(
            group=self.group,
            amount=Decimal('60.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 26),
            merchant='Credit Card Bill Payment',
            payment_source=self.card,
            category=cc_cat,
            category_source='KEYWORD',
        )
        res1 = _collapse_transfer_legs([tiny_upi, small_cc_credit], self.group, start, end)
        self.assertEqual({e.pk for e in res1}, {tiny_upi.pk, small_cc_credit.pk})
        self.assertFalse(hasattr(tiny_upi, 'paired_source'))

        # Case 2: Unpaired ₹5,000 CC credit must NOT collapse onto ₹4,800 Groceries UPI debit
        groc_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('4800.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='Local Mart',
            merchant_key='LOCALMART',
            channel='UPI',
            payment_source=self.bank,
            category=groc,
            category_source='AI',
        )
        cc_credit_5k = Expense.objects.create(
            group=self.group,
            amount=Decimal('5000.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 20),
            merchant='Credit Card Bill Payment',
            payment_source=self.card,
            category=cc_cat,
            category_source='KEYWORD',
        )
        res2 = _collapse_transfer_legs([groc_debit, cc_credit_5k], self.group, start, end)
        self.assertEqual({e.pk for e in res2}, {groc_debit.pk, cc_credit_5k.pk})

        # Case 3: Exact-amount CC credit must NOT collapse onto a known retail (Swiggy) / USER SPEND debit
        swiggy_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('1500.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 15),
            merchant='Swiggy',
            merchant_raw='SWIGGY',
            merchant_key='SWIGGY',
            channel='UPI',
            payment_source=self.bank,
            category=None,
            category_source='NONE',
        )
        cc_credit_1500 = Expense.objects.create(
            group=self.group,
            amount=Decimal('1500.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 15),
            merchant='Credit Card Bill Payment',
            payment_source=self.card,
            category=cc_cat,
            category_source='KEYWORD',
        )
        res3 = _collapse_transfer_legs([swiggy_debit, cc_credit_1500], self.group, start, end)
        self.assertEqual({e.pk for e in res3}, {swiggy_debit.pk, cc_credit_1500.pk})

    def test_rule_edit_rejects_income_and_preserves_credit_refunds_on_apply_past(self):
        shop = self.cats['Shopping']
        groc = self.cats['Groceries']
        refunds = self.cats['Refunds']

        rule = MerchantRule.objects.create(
            group=self.group,
            merchant_key='AMAZON',
            merchant_label='Amazon',
            category=shop,
            source='USER',
        )
        past_debit = Expense.objects.create(
            group=self.group,
            amount=Decimal('1200.00'),
            direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5),
            merchant='Amazon',
            merchant_key='AMAZON',
            category=shop,
            category_source='AI',
        )
        past_refund = Expense.objects.create(
            group=self.group,
            amount=Decimal('205.00'),
            direction='CREDIT',
            txn_date=datetime.date(2026, 12, 6),
            merchant='Amazon',
            merchant_key='AMAZON',
            category=refunds,
            category_source='KEYWORD',
        )

        # Settings rule editor select omits INCOME (Refunds)
        resp_get = self.client.get(reverse('expenses_settings'))
        self.assertEqual(resp_get.status_code, 200)
        html = resp_get.content.decode('utf-8')
        form_idx = html.index(f'id="ruleEditForm-{rule.pk}"')
        form_end = html.index('</form>', form_idx)
        self.assertNotIn(f'value="{refunds.pk}"', html[form_idx:form_end])

        # POSTing an INCOME category to rule_edit is rejected cleanly
        resp_bad = self.client.post(
            reverse('expenses_rule_edit', args=[rule.pk]),
            {'category': str(refunds.pk)},
        )
        self.assertEqual(resp_bad.status_code, 302)
        rule.refresh_from_db()
        self.assertEqual(rule.category, shop)

        # apply_past=1 re-files DEBIT rows only and leaves CREDIT refunds untouched
        resp_ok = self.client.post(
            reverse('expenses_rule_edit', args=[rule.pk]),
            {'category': str(groc.pk), 'apply_past': '1'},
        )
        self.assertEqual(resp_ok.status_code, 302)
        past_debit.refresh_from_db()
        past_refund.refresh_from_db()
        self.assertEqual(past_debit.category, groc)
        self.assertEqual(past_refund.category, refunds)

    def test_collapse_transfer_legs_amex_53000_user_transfers_manual_and_mistagged_source(self):
        """Exact Dec 28 Amex ₹53k scenario: collapse USER Transfers, MANUAL legs, and mis-tagged CC bank source."""
        amex = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='American Express', last4='2005', owner=self.user,
        )
        bogus_cc_4689 = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='4689', owner=self.user,
        )
        start = datetime.date(2026, 12, 1)
        end = datetime.date(2026, 12, 31)

        # Case 1: USER-categorized Transfers debit on HDFC 4689 + Credit Card Payment credit on Amex 2005
        d1 = Expense.objects.create(
            group=self.group, amount=Decimal('53000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 28), merchant='UPI · excc@hdfcbank',
            merchant_raw='VPA *************excc@hdfcbank', merchant_key='EXCCHDFCBANK',
            channel='UPI', payment_source=self.bank,
            category=self.cats['Transfers'], category_source='USER', source='EMAIL',
        )
        c1 = Expense.objects.create(
            group=self.group, amount=Decimal('53000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28), merchant='Credit Card Bill Payment',
            channel='CARD', payment_source=amex,
            category=self.cats['Credit Card Payment'], category_source='KEYWORD', source='EMAIL',
        )
        res1 = _collapse_transfer_legs([c1, d1], self.group, start, end)
        self.assertEqual([e.pk for e in res1], [d1.pk])
        self.assertEqual(res1[0].paired_source, amex)

        # Case 2: Mis-tagged CREDIT_CARD bank source (exact prod #536) + Amex 2005 credit (#537)
        d2 = Expense.objects.create(
            group=self.group, amount=Decimal('53000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 18), merchant='UPI · excc@hdfcbank',
            merchant_raw='VPA *************excc@hdfcbank', merchant_key='EXCCHDFCBANK',
            channel='UPI', payment_source=bogus_cc_4689,
            category=self.cats['Transfers'], category_source='USER', source='EMAIL',
        )
        c2 = Expense.objects.create(
            group=self.group, amount=Decimal('53000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 18), merchant='Credit Card Bill Payment',
            channel='CARD', payment_source=amex,
            category=self.cats['Credit Card Payment'], category_source='KEYWORD', source='EMAIL',
        )
        res2 = _collapse_transfer_legs([c2, d2], self.group, start, end)
        self.assertEqual([e.pk for e in res2], [d2.pk])
        self.assertEqual(res2[0].paired_source, amex)

        # Case 3: Both legs MANUAL
        d3 = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Amex bill',
            payment_source=self.bank, category=self.cats['Transfers'],
            category_source='USER', source='MANUAL',
        )
        c3 = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Credit Card Bill Payment',
            payment_source=amex, category=self.cats['Credit Card Payment'],
            category_source='USER', source='MANUAL',
        )
        res3 = _collapse_transfer_legs([c3, d3], self.group, start, end)
        self.assertEqual([e.pk for e in res3], [d3.pk])
        self.assertEqual(res3[0].paired_source, amex)

        # Guard: real CC SPEND on HDFC 2555 must NOT collapse with an unpaired Amex CC credit of same amount
        real_cc_spend = Expense.objects.create(
            group=self.group, amount=Decimal('9000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Croma',
            merchant_key='CROMA', channel='CARD', payment_source=self.card,
            category=self.cats['Shopping'], category_source='KEYWORD', source='EMAIL',
        )
        unpaired_amex_cr = Expense.objects.create(
            group=self.group, amount=Decimal('9000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Credit Card Bill Payment',
            channel='CARD', payment_source=amex,
            category=self.cats['Credit Card Payment'], category_source='KEYWORD', source='EMAIL',
        )
        res4 = _collapse_transfer_legs([unpaired_amex_cr, real_cc_spend], self.group, start, end)
        self.assertEqual({e.pk for e in res4}, {real_cc_spend.pk, unpaired_amex_cr.pk})

    def test_amex_53000_manual_add_edit_quick_cat_and_triage_immediately_pair_and_collapse_in_feed(self):
        """Adding, editing, quick-categorising, or triaging one leg immediately pairs & collapses in feed."""
        amex = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='American Express', last4='2005', owner=self.user,
        )

        # 1. Manual add of Transfers debit ₹53,000 when Amex credit ₹53,000 already exists
        amex_cr1 = Expense.objects.create(
            group=self.group, amount=Decimal('53000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28), merchant='Credit Card Bill Payment',
            channel='CARD', payment_source=amex,
            category=self.cats['Credit Card Payment'], category_source='KEYWORD', source='EMAIL',
        )
        r_add = self.client.post(reverse('expense_add'), {
            'amount': '53000.00',
            'direction': 'DEBIT',
            'txn_date': '2026-12-28',
            'merchant': 'UPI · excc@hdfcbank',
            'category': str(self.cats['Transfers'].pk),
            'payment_source': str(self.bank.pk),
        })
        self.assertEqual(r_add.status_code, 302)
        manual_deb = Expense.objects.get(group=self.group, direction='DEBIT', amount=Decimal('53000.00'))
        amex_cr1.refresh_from_db()
        self.assertEqual(amex_cr1.paired_expense_id, manual_deb.pk)
        self.assertEqual(manual_deb.category.name, 'Credit Card Payment')
        self.assertEqual(manual_deb.category_source, 'MATCH')
        self.assertFalse(manual_deb.is_flagged)

        with mock.patch('expenses.views.ledger.timezone.localdate', return_value=datetime.date(2026, 12, 28)):
            home = self.client.get(reverse('expenses_home') + '?m=2026-12')
        self.assertEqual(home.status_code, 200)
        self.assertEqual(home.context['row_count'], 1)
        self.assertContains(home, 'HDFC ••4689 → American Express ••2005')
        self.assertNotContains(home, '>Credited<')

        # 2. Inline quick-category moving an existing debit to Transfers immediately settles with Amex credit
        amex_cr2 = Expense.objects.create(
            group=self.group, amount=Decimal('21000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 20), merchant='Credit Card Bill Payment',
            channel='CARD', payment_source=amex,
            category=self.cats['Credit Card Payment'], category_source='KEYWORD', source='EMAIL',
        )
        deb2 = Expense.objects.create(
            group=self.group, amount=Decimal('21000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 20), merchant='UPI · excc@hdfcbank',
            merchant_raw='VPA *************excc@hdfcbank', merchant_key='EXCCHDFCBANK',
            channel='UPI', payment_source=self.bank,
            category=None, category_source='NONE', review_reason='UPI_AMBIGUOUS',
            is_flagged=True, flag_reviewed=False, flag_reasons=['Large payment'],
            source='EMAIL',
        )
        r_qc = self.client.post(
            reverse('expense_quick_category', args=[deb2.pk]),
            {'category': str(self.cats['Transfers'].pk)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_qc.status_code, 200)
        qc_body = r_qc.json()
        self.assertTrue(qc_body['ok'])
        self.assertTrue(qc_body['settled'])
        self.assertEqual(qc_body['category']['name'], 'Credit Card Payment')
        self.assertEqual(qc_body['review_reason'], '')
        self.assertFalse(qc_body['needs_review'])
        amex_cr2.refresh_from_db()
        deb2.refresh_from_db()
        self.assertEqual(amex_cr2.paired_expense_id, deb2.pk)
        self.assertFalse(deb2.is_flagged)

        # 3. 1-tap UPI triage ('transfer') immediately settles with matching Amex credit
        amex_cr3 = Expense.objects.create(
            group=self.group, amount=Decimal('17500.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 12), merchant='Credit Card Bill Payment',
            channel='CARD', payment_source=amex,
            category=self.cats['Credit Card Payment'], category_source='KEYWORD', source='EMAIL',
        )
        deb3 = Expense.objects.create(
            group=self.group, amount=Decimal('17500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 12), merchant='UPI · 8899@hdfcbank',
            merchant_raw='VPA ********8899@hdfcbank', merchant_key='8899HDFCBANK',
            channel='UPI', payment_source=self.bank,
            category=None, category_source='NONE', review_reason='UPI_AMBIGUOUS',
            is_flagged=True, flag_reviewed=False, flag_reasons=['Large payment'],
            source='EMAIL',
        )
        r_tr = self.client.post(
            reverse('expense_triage', args=[deb3.pk]),
            {'decision': 'transfer', 'remember': '0'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_tr.status_code, 200)
        tr_body = r_tr.json()
        self.assertTrue(tr_body['ok'])
        self.assertTrue(tr_body['settled'])
        self.assertEqual(tr_body['category']['name'], 'Credit Card Payment')
        self.assertFalse(tr_body['needs_review'])
        amex_cr3.refresh_from_db()
        deb3.refresh_from_db()
        self.assertEqual(amex_cr3.paired_expense_id, deb3.pk)
        self.assertFalse(deb3.is_flagged)

        # 4. expense_edit moving a debit to Transfers immediately pairs with a manual Amex credit
        amex_cr4 = Expense.objects.create(
            group=self.group, amount=Decimal('11200.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Credit Card Bill Payment',
            channel='CARD', payment_source=amex,
            category=self.cats['Credit Card Payment'], category_source='USER', source='MANUAL',
        )
        deb4 = Expense.objects.create(
            group=self.group, amount=Decimal('11200.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Bank Transfer',
            channel='IMPS', payment_source=self.bank,
            category=self.cats['Shopping'], category_source='AI', source='EMAIL',
        )
        r_edit = self.client.post(reverse('expense_edit', args=[deb4.pk]), {
            'amount': '11200.00',
            'direction': 'DEBIT',
            'txn_date': '2026-12-05',
            'merchant': 'Bank Transfer',
            'category': str(self.cats['Transfers'].pk),
            'payment_source': str(self.bank.pk),
        })
        self.assertEqual(r_edit.status_code, 302)
        amex_cr4.refresh_from_db()
        deb4.refresh_from_db()
        self.assertEqual(amex_cr4.paired_expense_id, deb4.pk)
        self.assertEqual(deb4.category.name, 'Credit Card Payment')
        self.assertEqual(deb4.category_source, 'MATCH')

    def test_account_holder_bulk_action_cannot_unlink_hidden_investment_pair(self):
        """Security #3a: bulk categorise with raw IDs must not clear paired_expense on hidden Investments rows."""
        visible_debit = Expense.objects.create(
            group=self.group, amount=Decimal('1200.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Transfer Out',
            category=self.cats['Transfers'], payment_source=self.bank, source='MANUAL',
        )
        visible_pair = Expense.objects.create(
            group=self.group, amount=Decimal('1200.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Transfer In',
            category=self.cats['Transfers'], payment_source=self.card, paired_expense=visible_debit,
        )
        hidden_inv = Expense.objects.create(
            group=self.group, amount=Decimal('50000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 11), merchant='Zerodha', merchant_key='ZERODHA',
            category=self.cats['Investments'], payment_source=self.bank, source='EMAIL',
        )
        inv_pair = Expense.objects.create(
            group=self.group, amount=Decimal('50000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 11), merchant='Zerodha Credit',
            category=self.cats['Transfers'], payment_source=self.card, paired_expense=hidden_inv,
        )

        self.client.force_login(self.spouse)
        resp = self.client.post(reverse('expense_bulk_action'), {
            'action': 'categorise',
            'category': str(self.cats['Shopping'].pk),
            'ids': f'{visible_debit.pk},{hidden_inv.pk}',
        })
        self.assertEqual(resp.status_code, 302)
        visible_pair.refresh_from_db()
        inv_pair.refresh_from_db()
        hidden_inv.refresh_from_db()
        self.assertIsNone(visible_pair.paired_expense_id)
        self.assertEqual(inv_pair.paired_expense_id, hidden_inv.pk)
        self.assertEqual(hidden_inv.category.name, 'Investments')

    def test_account_holder_subscription_summary_hides_linked_investment_amounts(self):
        """Security #3b: subscription_summary(hide_investments=True) must exclude Investments-categorised linked debits."""
        from .analytics import subscription_summary

        sub = ManualSubscription.objects.create(
            group=self.group, name='Monthly Plan', amount=Decimal('1000.00'),
            category=self.cats['Subscriptions'], frequency='MONTHLY',
            payment_mode='ONLINE', start_date=datetime.date(2026, 4, 1), is_active=True,
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('25000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Zerodha SIP', merchant_key='ZERODHA',
            category=self.cats['Investments'], manual_subscription=sub, source='EMAIL',
        )

        hidden_summary = subscription_summary(
            self.group, 2026, today=datetime.date(2026, 12, 15), hide_investments=True,
        )
        hidden_sub = next(s for s in hidden_summary['manual_subscriptions'] if s.pk == sub.pk)
        self.assertIsNone(hidden_sub.latest_linked_amount)
        self.assertIsNone(hidden_sub.current_month_amount)
        self.assertEqual(hidden_sub.current_month_status, 'PENDING')

        primary_summary = subscription_summary(
            self.group, 2026, today=datetime.date(2026, 12, 15), hide_investments=False,
        )
        primary_sub = next(s for s in primary_summary['manual_subscriptions'] if s.pk == sub.pk)
        self.assertEqual(primary_sub.latest_linked_amount, Decimal('25000.00'))

    def test_account_holder_settings_counts_and_source_merge_hide_investments(self):
        """Security #3c: PaymentSource counts & source_merge flash omit hidden Investments while still moving them in DB."""
        src_old = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='Old Bank', last4='1111', owner=self.user,
        )
        src_new = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='New Bank', last4='2222', owner=self.user,
        )
        vis_exp = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Swiggy', merchant_key='SWIGGY',
            category=self.cats['Eating Out'], payment_source=src_old, source='EMAIL',
        )
        inv_exp = Expense.objects.create(
            group=self.group, amount=Decimal('75000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 6), merchant='Zerodha', merchant_key='ZERODHA',
            category=self.cats['Investments'], payment_source=src_old, source='EMAIL',
        )

        self.client.force_login(self.spouse)
        resp_settings = self.client.get(reverse('expenses_settings'))
        self.assertEqual(resp_settings.status_code, 200)
        old_in_ctx = next(s for s in resp_settings.context['sources'] if s.pk == src_old.pk)
        self.assertEqual(old_in_ctx.n, 1)

        resp_merge = self.client.post(
            reverse('expenses_source_merge', args=[src_old.pk]),
            {'target_id': str(src_new.pk)},
            follow=True,
        )
        self.assertEqual(resp_merge.status_code, 200)
        msgs = [str(m) for m in resp_merge.context['messages']]
        self.assertTrue(any('1 transaction' in m for m in msgs), msgs)
        self.assertFalse(any('2 transactions' in m for m in msgs), msgs)
        # Both rows moved safely in DB so Investments are never orphaned
        vis_exp.refresh_from_db()
        inv_exp.refresh_from_db()
        self.assertEqual(vis_exp.payment_source_id, src_new.pk)
        self.assertEqual(inv_exp.payment_source_id, src_new.pk)

    def test_account_holder_statements_mask_investment_counts_and_unmatched_lines(self):
        """Security #3d: statements list/detail/reconcile/resolve hide both linked & unmatched Investment lines."""
        st = CardStatement.objects.create(
            group=self.group, payment_source=self.card,
            statement_date=datetime.date(2026, 12, 20), status='PARSED',
            line_count=3, matched_count=2, added_count=0, review_count=1,
        )
        vis_exp = Expense.objects.create(
            group=self.group, amount=Decimal('800.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Swiggy', merchant_key='SWIGGY',
            category=self.cats['Eating Out'], payment_source=self.card, source='EMAIL',
        )
        inv_exp = Expense.objects.create(
            group=self.group, amount=Decimal('40000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 11), merchant='Zerodha', merchant_key='ZERODHA',
            category=self.cats['Investments'], payment_source=self.card, source='EMAIL',
        )
        StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 12, 10), description='SWIGGY ORDER',
            amount=Decimal('800.00'), matched_expense=vis_exp, match_method='RULE',
        )
        StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 12, 11), description='ZERODHA BROKING',
            amount=Decimal('40000.00'), matched_expense=inv_exp, match_method='RULE',
        )
        unmatched_inv_line = StatementLine.objects.create(
            statement=st, txn_date=datetime.date(2026, 12, 12), description='GROWW MUTUAL FUND',
            amount=Decimal('15000.00'), needs_review=True,
        )

        self.client.force_login(self.spouse)
        resp_list = self.client.get(reverse('expenses_statements'))
        self.assertEqual(resp_list.status_code, 200)
        st_in_list = next(s for s in resp_list.context['statements'] if s.pk == st.pk)
        self.assertEqual(st_in_list.line_count, 1)
        self.assertEqual(st_in_list.matched_count, 1)
        self.assertEqual(st_in_list.review_count, 0)

        resp_detail = self.client.get(reverse('expenses_statement_detail', args=[st.pk]))
        self.assertEqual(resp_detail.status_code, 200)
        self.assertEqual(len(resp_detail.context['lines']), 1)
        self.assertEqual(resp_detail.context['statement'].matched_count, 1)
        self.assertEqual(resp_detail.context['statement'].review_count, 0)
        self.assertNotContains(resp_detail, 'ZERODHA')
        self.assertNotContains(resp_detail, 'GROWW')

        # Resolving unmatched investment line must 404 for ACCOUNT_HOLDER
        resp_resolve = self.client.post(
            reverse('expenses_statement_line_resolve', args=[unmatched_inv_line.pk]),
            {'action': 'add'},
        )
        self.assertEqual(resp_resolve.status_code, 404)

        # Reconcile flash message must report masked visible counts (not raw 2 matched / 1 review)
        with (
            mock.patch('expenses.views.statements.reconcile', return_value=(2, 0)),
            mock.patch('expenses.views.statements.run_post_statement_pipeline', return_value={}),
        ):
            resp_rec = self.client.post(
                reverse('expenses_statement_reconcile', args=[st.pk]), follow=True,
            )
        msgs = [str(m) for m in resp_rec.context['messages']]
        self.assertTrue(any('1 matched' in m for m in msgs), msgs)
        self.assertFalse(any('2 matched' in m or 'confirmation' in m for m in msgs), msgs)

    def test_anomaly_evaluate_hides_investments_oracle(self):
        """Security #3e: evaluate(hide_investments=True) ignores prior Investments rows for new-merchant & duplicate rules."""
        from .anomaly import evaluate

        Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), merchant='Acme Broker', merchant_key='ACMEBROKER',
            category=self.cats['Investments'], payment_source=self.bank, source='EMAIL',
        )
        new_spend = Expense.objects.create(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 11), merchant='Acme Broker', merchant_key='ACMEBROKER',
            category=self.cats['Shopping'], payment_source=self.bank, source='EMAIL',
        )

        # For PRIMARY (hide_investments=False), prior Investments row suppresses "First-ever payment" and triggers duplicate
        reasons_primary = evaluate(new_spend, hide_investments=False)
        self.assertTrue(any('double charge' in r for r in reasons_primary), reasons_primary)
        self.assertFalse(any('First-ever payment' in r for r in reasons_primary), reasons_primary)

        # For ACCOUNT_HOLDER (hide_investments=True), prior Investments row is invisible: no duplicate oracle, treated as first-ever
        reasons_hidden = evaluate(new_spend, hide_investments=True)
        self.assertFalse(any('double charge' in r for r in reasons_hidden), reasons_hidden)
        self.assertTrue(any('First-ever payment' in r for r in reasons_hidden), reasons_hidden)



