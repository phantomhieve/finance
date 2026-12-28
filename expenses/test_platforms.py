"""Tests for canonical Indian commerce/quick-commerce folding, multi-category override safety, AI guards, and 0017 backfill."""
from __future__ import annotations

import datetime
import importlib
from decimal import Decimal
from unittest import mock

from django.apps import apps as django_apps
from django.test import TestCase

from tracker.models import AccountGroup, User

from .categories import (
    _compact_subject,
    _user_examples,
    categories_by_name,
    categorise_expense,
    categorise_expenses_with_ai,
    learn_category_detailed,
)
from .knowledge import MULTI_CATEGORY_PLATFORM_KEYS, invalidate_caches
from .models import BrandKnowledge, Expense, MerchantRule, PaymentSource
from .parsing import brand_category, canonical_merchant_key, normalize_merchant


class PlatformCanonicalFoldingTests(TestCase):
    def setUp(self):
        invalidate_caches()

    def test_blinkit_zepto_meesho_amazon_and_siblings_fold_canonically(self):
        cases = [
            # Blinkit
            ('UPI-BLINK COMMERCE PRIVATE LI', 'Blinkit', 'BLINKIT', 'Groceries'),
            ('UPI-BLINKIT COMMERCE PRIVATE', 'Blinkit', 'BLINKIT', 'Groceries'),
            ('UPI-Blinkit', 'Blinkit', 'BLINKIT', 'Groceries'),
            ('EMI UPI-BLINKIT', 'Blinkit', 'BLINKIT', 'Groceries'),
            ('GROFERS INDIA PVT LTD', 'Blinkit', 'BLINKIT', 'Groceries'),
            ('RZP*BLINK COMMERCE', 'Blinkit', 'BLINKIT', 'Groceries'),
            ('HANDS ON TRADES PVT LTD', 'Blinkit', 'BLINKIT', 'Groceries'),
            ('blinkit@hdfcbank', 'Blinkit', 'BLINKIT', 'Groceries'),
            # Zepto
            ('UPI-Zepto', 'Zepto', 'ZEPTO', 'Groceries'),
            ('EMI UPI-ZEPTONOW', 'Zepto', 'ZEPTO', 'Groceries'),
            ('KIRANAKART TECHNOLOGIES PVT LTD', 'Zepto', 'ZEPTO', 'Groceries'),
            ('UPI-KIRANAKART TECHNOLOGIES PRIVA', 'Zepto', 'ZEPTO', 'Groceries'),
            ('GEDDIT CONVENIENCE PVT LTD', 'Zepto', 'ZEPTO', 'Groceries'),
            ('ZEPTO MARKETPLACE', 'Zepto', 'ZEPTO', 'Groceries'),
            ('kiranakart@hdfcbank', 'Zepto', 'ZEPTO', 'Groceries'),
            # Meesho
            ('Meesho technologies Pvt Ltd', 'Meesho', 'MEESHO', 'Shopping'),
            ('UPI-MEESHO TECHNOLOGIES PRIVA', 'Meesho', 'MEESHO', 'Shopping'),
            ('UPI-Meesho', 'Meesho', 'MEESHO', 'Shopping'),
            ('FASHNEAR TECHNOLOGIES PRIVATE LI', 'Meesho', 'MEESHO', 'Shopping'),
            ('PAYU*FASHNEAR', 'Meesho', 'MEESHO', 'Shopping'),
            ('fashnear@axisbank', 'Meesho', 'MEESHO', 'Shopping'),
            # Amazon retail
            ('UPI-Amazon India', 'Amazon', 'AMAZON', 'Shopping'),
            ('Amazon Pay Wallet', 'Amazon', 'AMAZON', 'Shopping'),
            ('AMAZON PAY INDIA', 'Amazon', 'AMAZON', 'Shopping'),
            ('AMZN MKTP IN', 'Amazon', 'AMAZON', 'Shopping'),
            ('AMZN*1234', 'Amazon', 'AMAZON', 'Shopping'),
            ('PAYU*AMZN', 'Amazon', 'AMAZON', 'Shopping'),
            ('ASSPL INDIA', 'Amazon', 'AMAZON', 'Shopping'),
            ('CLOUDTAIL INDIA PVT LTD', 'Amazon', 'AMAZON', 'Shopping'),
            ('APPARIO RETAIL PRIVATE LIMITED', 'Amazon', 'AMAZON', 'Shopping'),
            ('CLICKTECH RETAIL PRIVATE LI', 'Amazon', 'AMAZON', 'Shopping'),
            ('COCOBLU RETAIL PVT LTD', 'Amazon', 'AMAZON', 'Shopping'),
            ('RK WORLD INFOCOM PVT LTD', 'Amazon', 'AMAZON', 'Shopping'),
            ('amazonpay@apl', 'Amazon', 'AMAZON', 'Shopping'),
            # Amazon distinct sub-brands
            ('AMAZON PRIME', 'Amazon Prime', 'AMAZONPRIME', 'Subscriptions'),
            ('AMAZON PRIME VIDEO', 'Amazon Prime', 'AMAZONPRIME', 'Subscriptions'),
            ('AMZN PRIME MEMBERSHIP', 'Amazon Prime', 'AMAZONPRIME', 'Subscriptions'),
            ('PRIME VIDEO', 'Prime Video', 'PRIMEVIDEO', 'Subscriptions'),
            ('AMAZON WEB SERVICES', 'AWS', 'AWS', 'Subscriptions'),
            ('AWS EMEA', 'AWS', 'AWS', 'Subscriptions'),
            ('AWS INDIA CLOUD', 'AWS', 'AWS', 'Subscriptions'),
            ('AMAZON FRESH BLR', 'Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
            ('AMZN FRESH', 'Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
            ('AMAZON PAY IN GROCERY', 'Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
            ('AMAZON PAY INDIA GROCERY', 'Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
            ('AMAZON PAY GROCERY', 'Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
            ('AMAZON GROCERY', 'Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
            ('AMZN GROCERY', 'Amazon Fresh', 'AMAZONFRESH', 'Groceries'),
            ('SHREE SAI GROCERY', 'Shree Sai Grocery', 'SHREESAIGROCERY', 'Groceries'),
            ('LOCAL GROCERIES HUB', 'Local Groceries Hub', 'LOCALGROCERIESHUB', 'Groceries'),
            # Swiggy vs Instamart vs Swiggy One
            ('SWIGGY*INSTAMART', 'Swiggy Instamart', 'SWIGGYINSTAMART', 'Groceries'),
            ('INSTAMART', 'Swiggy Instamart', 'SWIGGYINSTAMART', 'Groceries'),
            ('SCOOTSY LOGISTICS PVT LTD', 'Swiggy Instamart', 'SWIGGYINSTAMART', 'Groceries'),
            ('BUNDL TECHNOLOGIES INSTAMART', 'Swiggy Instamart', 'SWIGGYINSTAMART', 'Groceries'),
            ('BUNDL TECHNOLOGIES PVT LTD', 'Swiggy', 'SWIGGY', 'Eating Out'),
            ('UPI-SWIGGY', 'Swiggy', 'SWIGGY', 'Eating Out'),
            ('SWIGGY ONE', 'Swiggy One', 'SWIGGYONE', 'Subscriptions'),
            # Siblings
            ('BBNOW ORDER', 'BigBasket', 'BIGBASKET', 'Groceries'),
            ('BBDAILY MILK', 'BigBasket', 'BIGBASKET', 'Groceries'),
            ('SUPERMARKET GROCERY SUPPLIES', 'BigBasket', 'BIGBASKET', 'Groceries'),
            ('INNOVATIVE RETAIL CONCEPTS', 'BigBasket', 'BIGBASKET', 'Groceries'),
            ('AVENUE SUPERMARTS LTD', 'DMart', 'DMART', 'Groceries'),
            ('DMART READY', 'DMart', 'DMART', 'Groceries'),
            ('FKRT*ORDER', 'Flipkart', 'FLIPKART', 'Shopping'),
            ('EKART LOGISTICS', 'Flipkart', 'FLIPKART', 'Shopping'),
            ('FLIPKART MINUTES', 'Flipkart Minutes', 'FLIPKARTMINUTES', 'Groceries'),
            ('FSN E-COMMERCE VENTURES', 'Nykaa', 'NYKAA', 'Shopping'),
            ('BRAINBEES SOLUTIONS LTD', 'FirstCry', 'FIRSTCRY', 'Kids'),
            ('COUNTRY DELIGHT', 'Country Delight', 'COUNTRYDELIGHT', 'Groceries'),
            ('DELIGHTFUL GOURMET PVT LTD', 'Licious', 'LICIOUS', 'Groceries'),
            ('ROPPEN TRANSPORTATION', 'Rapido', 'RAPIDO', 'Travel'),
        ]
        for raw, exp_disp, exp_key, exp_cat in cases:
            disp, key = normalize_merchant(raw)
            self.assertEqual((disp, key), (exp_disp, exp_key), raw)
            self.assertEqual(brand_category(key, f'{disp} {raw}'), exp_cat, raw)

    def test_whole_word_and_collision_guards(self):
        # Prod sentinel: AMZAD QURESHI must never collide with AMZN or AMAZON
        disp, key = normalize_merchant('UPI-AMZAD QURESHI')
        self.assertEqual(key, 'AMZADQURESHI')
        self.assertIsNone(brand_category(key, f'{disp} UPI-AMZAD QURESHI'))

        # No false hits on substrings of common English/retail words
        for raw, forbidden_key in (
            ('BLINK FITNESS STUDIO', 'BLINKIT'),
            ('LAWS AND ORDER BOOKS', 'AWS'),
            ('BUNDLE OF JOY TOYS', 'SWIGGY'),
            ('SUREKART TRADERS', 'FLIPKART'),
            ('Ramesh PV', 'RAMESH'),
            ('UPI-DELICIOUS BAKERY', 'LICIOUS'),
            ('DELICIOUS FOODS', 'LICIOUS'),
            ('UPI-FOODMART', 'DMART'),
            ('GOODMART SUPERMARKET', 'DMART'),
            ('WORLDMART', 'DMART'),
            ('LANDMART', 'DMART'),
            ('MICROMAX INDIA PVT LTD', 'CROMA'),
        ):
            _, key = normalize_merchant(raw)
            self.assertNotEqual(key, forbidden_key, raw)

        # Genuine whole-word LICIOUS / DMART / CROMA still match canonically
        self.assertEqual(normalize_merchant('UPI-LICIOUS'), ('Licious', 'LICIOUS'))
        self.assertEqual(normalize_merchant('DMART BLR'), ('DMart', 'DMART'))
        self.assertEqual(normalize_merchant('CROMA RETAIL'), ('Croma', 'CROMA'))

    def test_canonical_merchant_key_helper(self):
        self.assertEqual(canonical_merchant_key('BLINKCOMMERCELI'), 'BLINKIT')
        self.assertEqual(canonical_merchant_key('Blink Commerce Private Li'), 'BLINKIT')
        self.assertEqual(canonical_merchant_key('GROFERS'), 'BLINKIT')
        self.assertEqual(canonical_merchant_key('KIRANAKART'), 'ZEPTO')
        self.assertEqual(canonical_merchant_key('ZEPTONOW'), 'ZEPTO')
        self.assertEqual(canonical_merchant_key('FASHNEAR'), 'MEESHO')
        self.assertEqual(canonical_merchant_key('AMAZONPAY'), 'AMAZON')
        self.assertEqual(canonical_merchant_key('AMZN'), 'AMAZON')
        self.assertEqual(canonical_merchant_key('AMAZONPRIME'), 'AMAZONPRIME')
        self.assertEqual(canonical_merchant_key('AMAZONFRESH'), 'AMAZONFRESH')
        self.assertEqual(canonical_merchant_key('AMAZONWEBSERVICES'), 'AWS')
        self.assertEqual(canonical_merchant_key('INSTAMART'), 'SWIGGYINSTAMART')
        self.assertEqual(canonical_merchant_key('BBNOW'), 'BIGBASKET')
        self.assertEqual(canonical_merchant_key('FKRT'), 'FLIPKART')
        # Unknown/numeric keys preserved untouched
        self.assertEqual(canonical_merchant_key('AMZADQURESHI'), 'AMZADQURESHI')
        self.assertEqual(canonical_merchant_key('9371YBL'), '9371YBL')
        self.assertEqual(canonical_merchant_key('   '), '')


class MultiCategoryOverrideAndPrecedenceTests(TestCase):
    def setUp(self):
        patcher = mock.patch('expenses.ai.ai_available', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.group = AccountGroup.objects.create(name='Platform Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(
            username='plat_primary', password='pw-123456', user_type='PRIMARY',
            group=self.group, email='plat@example.com',
        )
        invalidate_caches()
        self.cats = categories_by_name(self.group)
        self.card = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='4422', owner=self.user,
        )
        self.bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='8811', owner=self.user,
        )

    def test_single_txn_override_on_multi_category_platform_never_hijacks_or_conflicts(self):
        for raw, expected_key, default_cat, override1, override2 in (
            ('UPI-Blinkit', 'BLINKIT', 'Groceries', 'Kids', 'Shopping'),
            ('UPI-Zepto', 'ZEPTO', 'Groceries', 'Kids', 'Eating Out'),
            ('UPI-Meesho', 'MEESHO', 'Shopping', 'Kids', 'Househelp'),
            ('UPI-Amazon India', 'AMAZON', 'Shopping', 'Groceries', 'Kids'),
        ):
            disp, key = normalize_merchant(raw)
            self.assertEqual(key, expected_key)
            self.assertIn(key, MULTI_CATEGORY_PLATFORM_KEYS)

            e1 = Expense(
                group=self.group, amount=Decimal('850.00'), direction='DEBIT',
                txn_date=datetime.date(2026, 12, 1), merchant=disp, merchant_raw=raw, merchant_key=key,
            )
            categorise_expense(e1, self.cats)
            self.assertEqual(e1.category.name, default_cat)
            e1.save()

            # Move ONE order to override1 (apply_to_similar=False)
            res1 = learn_category_detailed(e1, self.cats[override1], self.user, apply_to_similar=False)
            self.assertEqual(res1.rule_status, 'txn_only')
            self.assertEqual(res1.refiled, 0)
            self.assertEqual(res1.conflict_categories, [])
            e1.refresh_from_db()
            self.assertEqual(e1.category.name, override1)
            self.assertEqual(e1.category_source, 'USER')
            self.assertEqual(e1.merchant, disp)
            self.assertEqual(e1.merchant_key, key)
            self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key=key).exists())

            # Next order MUST still default cleanly to default_cat (NOT hijacked to override1!)
            e2 = Expense(
                group=self.group, amount=Decimal('420.00'), direction='DEBIT',
                txn_date=datetime.date(2026, 12, 3), merchant=disp, merchant_raw=raw, merchant_key=key,
            )
            categorise_expense(e2, self.cats)
            self.assertEqual(e2.category.name, default_cat)
            self.assertEqual(e2.category_source, 'KEYWORD')
            self.assertEqual(e2.review_reason, '')
            e2.save()

            # Moving a 2nd order to override2 STILL never locks the platform into RULE_CONFLICT
            res2 = learn_category_detailed(e2, self.cats[override2], self.user, apply_to_similar=False)
            self.assertEqual(res2.rule_status, 'txn_only')
            self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key=key).exists())

            e3 = Expense(
                group=self.group, amount=Decimal('510.00'), direction='DEBIT',
                txn_date=datetime.date(2026, 12, 5), merchant=disp, merchant_raw=raw, merchant_key=key,
            )
            categorise_expense(e3, self.cats)
            self.assertEqual(e3.category.name, default_cat)
            self.assertEqual(e3.review_reason, '')

    def test_explicit_apply_to_similar_creates_user_rule_and_subsequent_single_edit_preserves_it(self):
        e1 = Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 1), merchant='Blinkit', merchant_key='BLINKIT',
            category=self.cats['Groceries'], category_source='KEYWORD',
        )
        e2 = Expense.objects.create(
            group=self.group, amount=Decimal('600.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='Blinkit', merchant_key='BLINKIT',
            category=self.cats['Groceries'], category_source='KEYWORD',
        )

        # User explicitly checks "apply_to_similar=True" to change household default to Shopping
        res = learn_category_detailed(e1, self.cats['Shopping'], self.user, apply_to_similar=True)
        self.assertEqual(res.rule_status, 'learned')
        self.assertEqual(res.refiled, 1)
        e2.refresh_from_db()
        self.assertEqual(e2.category.name, 'Shopping')
        self.assertEqual(e2.category_source, 'RULE')

        # Future order follows explicit USER rule (Shopping)
        e3 = Expense(
            group=self.group, amount=Decimal('350.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 4), merchant='Blinkit', merchant_key='BLINKIT',
        )
        categorise_expense(e3, self.cats)
        self.assertEqual(e3.category.name, 'Shopping')
        self.assertEqual(e3.category_source, 'RULE')
        e3.save()

        # Subsequent single-order override to Kids (apply_to_similar=False) leaves explicit USER rule intact
        res_one = learn_category_detailed(e3, self.cats['Kids'], self.user, apply_to_similar=False)
        self.assertEqual(res_one.rule_status, 'txn_only')
        rule = MerchantRule.objects.get(group=self.group, merchant_key='BLINKIT')
        self.assertEqual(rule.category.name, 'Shopping')
        self.assertFalse(rule.is_conflicted)

    def test_stale_ai_rule_on_platform_ignored_in_favor_of_brand_default(self):
        MerchantRule.objects.create(
            group=self.group, merchant_key='BLINKIT', merchant_label='Blinkit',
            category=self.cats['Shopping'], source='AI',
        )
        e = Expense(
            group=self.group, amount=Decimal('310.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 6), merchant='Blinkit', merchant_key='BLINKIT',
        )
        categorise_expense(e, self.cats)
        self.assertEqual(e.category.name, 'Groceries')
        self.assertEqual(e.category_source, 'KEYWORD')

    def test_debit_cc_bill_payment_via_amazon_pay_vs_card_spend_at_amazon_pay(self):
        # Bank/UPI debit paying Credit Card bill through Amazon Pay -> Credit Card Payment
        cc_bill = Expense(
            group=self.group, amount=Decimal('15000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 7), merchant='Amazon',
            merchant_raw='Amazon Pay Credit Card Bill Payment', merchant_key='AMAZON',
            payment_source=self.bank,
        )
        categorise_expense(cc_bill, self.cats)
        self.assertEqual(cc_bill.category.name, 'Credit Card Payment')

        # Swiping a Credit Card AT Amazon Pay -> Shopping (NOT Credit Card Payment!)
        card_spend = Expense(
            group=self.group, amount=Decimal('1200.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 8), merchant='Amazon',
            merchant_raw='Amazon Pay', merchant_key='AMAZON',
            email_subject='HDFC Credit Card txn alert',
            payment_source=self.card,
        )
        categorise_expense(card_spend, self.cats)
        self.assertEqual(card_spend.category.name, 'Shopping')

    def test_credit_retail_refund_on_credit_card_gets_refunds_not_cc_payment(self):
        for disp, raw, mkey in (
            ('Meesho', 'UPI-Meesho +', 'MEESHO'),
            ('Amazon', 'Amazon Pay Wallet', 'AMAZON'),
            ('Blinkit', 'UPI-Blinkit', 'BLINKIT'),
            ('Zepto', 'UPI-Zepto', 'ZEPTO'),
        ):
            credit = Expense(
                group=self.group, amount=Decimal('499.00'), direction='CREDIT',
                txn_date=datetime.date(2026, 12, 9), merchant=disp, merchant_raw=raw,
                merchant_key=mkey, payment_source=self.card,
            )
            categorise_expense(credit, self.cats)
            self.assertEqual(credit.category.name, 'Refunds', raw)

        # Genuine generic CC payment credit on a CREDIT_CARD still resolves to Credit Card Payment
        cc_pay = Expense(
            group=self.group, amount=Decimal('25000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 10), merchant='', merchant_raw='NEFT CREDIT',
            merchant_key='NEFTCREDIT', payment_source=self.card,
        )
        categorise_expense(cc_pay, self.cats)
        self.assertEqual(cc_pay.category.name, 'Credit Card Payment')


class AIHardeningCategoriesTests(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name='AI Hardening Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.user = User.objects.create_user(
            username='ai_hard_user', password='pw-123456', user_type='PRIMARY',
            group=self.group,
        )
        invalidate_caches()
        self.cats = categories_by_name(self.group)

    def test_user_examples_filters_platforms_vpas_transfers_gateways_and_mixed_merchants(self):
        # 1. Single-txn override on Blinkit (no explicit MerchantRule) -> MUST NOT enter _user_examples
        Expense.objects.create(
            group=self.group, amount=Decimal('500.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 1), merchant='Blinkit', merchant_key='BLINKIT',
            category=self.cats['Kids'], category_source='USER',
        )
        # 2. Transfer / Masked VPA / Bare gateway USER rows -> MUST NOT enter _user_examples
        Expense.objects.create(
            group=self.group, amount=Decimal('1000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='UPI · 9371@ybl', merchant_key='9371YBL',
            category=self.cats['Transfers'], category_source='USER',
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('800.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), merchant='Razorpay', merchant_key='RAZORPAY',
            category=self.cats['Bills & Utilities'], category_source='USER',
        )
        MerchantRule.objects.create(
            group=self.group, merchant_key='CLUBVPA', merchant_label='ramesh@okaxis',
            category=self.cats['Househelp'], source='USER',
        )
        MerchantRule.objects.create(
            group=self.group, merchant_key='LOCALTRANSFER', merchant_label='Own Account',
            category=self.cats['Transfers'], source='USER',
        )
        # 3. Merchant with >1 distinct USER category (without MerchantRule) -> MUST NOT enter _user_examples
        Expense.objects.create(
            group=self.group, amount=Decimal('400.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 3), merchant='Corner Mart', merchant_key='CORNERMART',
            category=self.cats['Groceries'], category_source='USER',
        )
        Expense.objects.create(
            group=self.group, amount=Decimal('600.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 4), merchant='Corner Mart', merchant_key='CORNERMART',
            category=self.cats['Kids'], category_source='USER',
        )
        # 4. Legitimate single-purpose SPEND merchant -> MUST enter _user_examples
        Expense.objects.create(
            group=self.group, amount=Decimal('750.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Namma Bakery', merchant_key='NAMMABAKERY',
            category=self.cats['Eating Out'], category_source='USER',
        )

        examples = _user_examples(self.group)
        merchants = [m for m, _ in examples]
        self.assertIn('Namma Bakery', merchants)
        self.assertNotIn('Blinkit', merchants)
        self.assertNotIn('UPI · 9371@ybl', merchants)
        self.assertNotIn('Razorpay', merchants)
        self.assertNotIn('ramesh@okaxis', merchants)
        self.assertNotIn('Own Account', merchants)
        self.assertNotIn('Corner Mart', merchants)

    def test_ai_rule_caching_blocks_gateways_platforms_and_sub_085_confidence_and_passes_context(self):
        rzp1 = Expense.objects.create(
            group=self.group, amount=Decimal('5000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 5), merchant='Razorpay', merchant_raw='RAZORPAY',
            merchant_key='RAZORPAY', channel='CARD', source='EMAIL',
            email_subject='Alert: School Tuition Payment via Razorpay',
        )
        rzp2 = Expense.objects.create(
            group=self.group, amount=Decimal('1200.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 6), merchant='Razorpay', merchant_raw='RAZORPAY',
            merchant_key='RAZORPAY', channel='CARD', source='EMAIL',
            email_subject='Alert : Update on your HDFC Bank Credit Card',
        )
        mid_conf = Expense.objects.create(
            group=self.group, amount=Decimal('450.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 7), merchant='Nova Craft', merchant_key='NOVACRAFT',
            channel='CARD', source='MANUAL', notes='Birthday return gift for Aarav',
        )
        hi_conf = Expense.objects.create(
            group=self.group, amount=Decimal('900.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 8), merchant='Green Leaf Bistro', merchant_key='GREENLEAFBISTRO',
            channel='CARD', source='EMAIL',
        )

        captured_items = []

        def fake_ai(items, allowed, examples):
            captured_items.extend(items)
            return {
                rzp1.pk: ('Kids', 0.92),
                rzp2.pk: ('Bills & Utilities', 0.91),
                mid_conf.pk: ('Shopping', 0.80),  # < 0.85 -> must NOT cache AI rule
                hi_conf.pk: ('Eating Out', 0.90),  # >= 0.85 -> MUST cache AI rule
            }

        with (
            mock.patch('expenses.categories.ai.ai_available', return_value=True),
            mock.patch('expenses.categories.ai.categorise', side_effect=fake_ai),
        ):
            updated = categorise_expenses_with_ai(self.group, [rzp1, rzp2, mid_conf, hi_conf])

        self.assertEqual(updated, 4)
        # Bare gateway rows were NOT collapsed together!
        by_id = {it['id']: it for it in captured_items}
        self.assertEqual(len(by_id), 4)
        self.assertEqual(by_id[rzp1.pk].get('subject'), 'School Tuition Payment via Razorpay')
        self.assertNotIn('subject', by_id[rzp2.pk])  # generic HDFC alert boilerplate stripped
        self.assertEqual(by_id[mid_conf.pk].get('notes'), 'Birthday return gift for Aarav')

        # AI rule caching guards
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='RAZORPAY').exists())
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='NOVACRAFT').exists())
        rule = MerchantRule.objects.get(group=self.group, merchant_key='GREENLEAFBISTRO')
        self.assertEqual(rule.source, 'AI')
        self.assertEqual(rule.category.name, 'Eating Out')

    def test_compact_subject_helper(self):
        self.assertEqual(_compact_subject('Alert : Update on your HDFC Bank Credit Card'), '')
        self.assertEqual(_compact_subject('Transaction alert on your ICICI Bank Credit Card'), '')
        self.assertEqual(_compact_subject('Alert: Amazon Prime Annual Renewal'), 'Amazon Prime Annual Renewal')


class Migration0017PlatformBackfillTests(TestCase):
    def setUp(self):
        self.group = AccountGroup.objects.create(name='Backfill Household')
        self.group.config.feature_expenses = True
        self.group.config.save()
        self.cats = categories_by_name(self.group)
        self.mod = importlib.import_module('expenses.migrations.0017_platform_canonical_folding_data')

    def test_migration_0017_folds_prod_descriptors_safely_and_is_idempotent(self):
        # Seed dirty prod-like state
        BrandKnowledge.objects.update_or_create(
            merchant_key='BLINKCOMMERCELI',
            defaults={
                'display_name': 'Blink Commerce Li',
                'category_name': 'Groceries',
                'icon': 'shopping_basket',
                'source': 'AI',
                'confidence': 0.9,
            },
        )
        MerchantRule.objects.create(
            group=self.group, merchant_key='BLINKCOMMERCELI', merchant_label='Blink Commerce Li',
            category=self.cats['Groceries'], source='AI',
        )
        MerchantRule.objects.create(
            group=self.group, merchant_key='MYNTRA', merchant_label='Myntra',
            category=self.cats['Shopping'], source='AI',
        )
        # Collision scenario: USER rules on BOTH GROFERS and BLINKIT
        MerchantRule.objects.create(
            group=self.group, merchant_key='GROFERS', merchant_label='Grofers',
            category=self.cats['Groceries'], source='USER', hits=3,
        )
        MerchantRule.objects.create(
            group=self.group, merchant_key='BLINKIT', merchant_label='Blinkit',
            category=self.cats['Groceries'], source='USER', hits=2,
        )
        # Clean alias USER rule: KIRANAKART -> ZEPTO
        MerchantRule.objects.create(
            group=self.group, merchant_key='KIRANAKART', merchant_label='Kiranakart',
            category=self.cats['Shopping'], source='USER', hits=4,
        )

        # Prod-like Expense rows
        e_blink_ai = Expense.objects.create(
            group=self.group, amount=Decimal('420.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 1), source='EMAIL',
            merchant='Blink Commerce Li', merchant_raw='UPI-BLINK COMMERCE PRIVATE LI',
            merchant_key='BLINKCOMMERCELI', category=self.cats['Groceries'], category_source='AI',
        )
        e_blink_user = Expense.objects.create(
            group=self.group, amount=Decimal('900.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 2), source='EMAIL',
            merchant='Blink Commerce Li', merchant_raw='UPI-BLINK COMMERCE PRIVATE LI',
            merchant_key='BLINKCOMMERCELI', category=self.cats['Kids'], category_source='USER',
        )
        e_amz_pay_cr = Expense.objects.create(
            group=self.group, amount=Decimal('350.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 3), source='EMAIL',
            merchant='Amazon', merchant_raw='Amazon Pay Wallet',
            merchant_key='AMAZONPAY', category=self.cats['Shopping'], category_source='KEYWORD',
        )
        e_meesho_cr = Expense.objects.create(
            group=self.group, amount=Decimal('299.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 4), source='STATEMENT',
            merchant='Meesho', merchant_raw='UPI-Meesho +',
            merchant_key='MEESHO', category=self.cats['Shopping'], category_source='KEYWORD',
        )
        e_amz_ref_user = Expense.objects.create(
            group=self.group, amount=Decimal('1200.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 5), source='EMAIL',
            merchant='Amazon (Refund)', merchant_raw='all times',
            merchant_key='AMAZON', category=self.cats['Refunds'], category_source='USER',
        )
        e_sentinel = Expense.objects.create(
            group=self.group, amount=Decimal('150.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 6), source='EMAIL',
            merchant='Amzad Qureshi', merchant_raw='UPI-AMZAD QURESHI',
            merchant_key='AMZADQURESHI', category=None, category_source='NONE',
        )
        e_aws_wrong = Expense.objects.create(
            group=self.group, amount=Decimal('2400.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 7), source='EMAIL',
            merchant='Amazon', merchant_raw='AMAZON WEB SERVICES',
            merchant_key='AMAZON', category=self.cats['Shopping'], category_source='KEYWORD',
        )
        # Historical Amazon Pay CC bill payments (category=None or legacy Shopping) must NOT be folded into retail Amazon
        e_amz_cc_none = Expense.objects.create(
            group=self.group, amount=Decimal('18000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 8), source='EMAIL',
            merchant='Amazon Pay', merchant_raw='AMAZON PAY CREDIT CARD BILL PAYMENT',
            merchant_key='AMAZONPAY', category=None, category_source='NONE',
        )
        e_amz_cc_legacy = Expense.objects.create(
            group=self.group, amount=Decimal('14000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 9), source='EMAIL',
            merchant='Amazon Pay', merchant_raw='UPI-AMAZONPAY CC BILL',
            merchant_key='AMAZONPAY', category=self.cats['Shopping'], category_source='KEYWORD',
        )
        # Substring false-positive sentinels (DELICIOUS, FOODMART, MICROMAX) must NOT fold in 0017
        e_delicious = Expense.objects.create(
            group=self.group, amount=Decimal('250.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), source='EMAIL',
            merchant='Delicious Bakery', merchant_raw='UPI-DELICIOUS BAKERY',
            merchant_key='DELICIOUSBAKERY', category=self.cats['Eating Out'], category_source='KEYWORD',
        )
        e_foodmart = Expense.objects.create(
            group=self.group, amount=Decimal('320.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), source='EMAIL',
            merchant='Foodmart', merchant_raw='UPI-FOODMART',
            merchant_key='FOODMART', category=self.cats['Groceries'], category_source='KEYWORD',
        )
        e_micromax = Expense.objects.create(
            group=self.group, amount=Decimal('4999.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), source='EMAIL',
            merchant='Micromax', merchant_raw='MICROMAX INDIA PVT LTD',
            merchant_key='MICROMAX', category=self.cats['Shopping'], category_source='AI',
        )

        # Execute forward migration TWICE to guarantee idempotency
        self.mod.fold_canonical_platforms_forward(django_apps, None)
        self.mod.fold_canonical_platforms_forward(django_apps, None)

        # BrandKnowledge cleaned up & seeded
        self.assertFalse(BrandKnowledge.objects.filter(merchant_key='BLINKCOMMERCELI').exists())
        self.assertTrue(BrandKnowledge.objects.filter(merchant_key='BLINKCOMMERCE', source='SEED').exists())
        self.assertTrue(BrandKnowledge.objects.filter(merchant_key='KIRANAKART', source='SEED').exists())
        self.assertTrue(BrandKnowledge.objects.filter(merchant_key='FASHNEAR', source='SEED').exists())

        # MerchantRules cleaned up & collision-safely merged
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='BLINKCOMMERCELI').exists())
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='MYNTRA').exists())
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='GROFERS').exists())
        blink_rule = MerchantRule.objects.get(group=self.group, merchant_key='BLINKIT')
        self.assertEqual(blink_rule.hits, 5)  # 2 + 3 merged
        zepto_rule = MerchantRule.objects.get(group=self.group, merchant_key='ZEPTO')
        self.assertEqual(zepto_rule.merchant_label, 'Zepto')
        self.assertEqual(zepto_rule.category.name, 'Shopping')

        # Expense rows verified
        for obj in (
            e_blink_ai, e_blink_user, e_amz_pay_cr, e_meesho_cr, e_amz_ref_user,
            e_sentinel, e_aws_wrong, e_amz_cc_none, e_amz_cc_legacy,
            e_delicious, e_foodmart, e_micromax,
        ):
            obj.refresh_from_db()

        self.assertEqual((e_blink_ai.merchant, e_blink_ai.merchant_key), ('Blinkit', 'BLINKIT'))
        self.assertEqual(e_blink_ai.category.name, 'Groceries')

        # USER category strictly preserved even while merchant_key folds to BLINKIT!
        self.assertEqual((e_blink_user.merchant, e_blink_user.merchant_key), ('Blinkit', 'BLINKIT'))
        self.assertEqual((e_blink_user.category.name, e_blink_user.category_source), ('Kids', 'USER'))

        # Legacy retail CREDIT rows fixed to Refunds
        self.assertEqual((e_amz_pay_cr.merchant_key, e_amz_pay_cr.category.name), ('AMAZON', 'Refunds'))
        self.assertEqual(e_meesho_cr.category.name, 'Refunds')

        # Refund label & USER category untouched
        self.assertEqual((e_amz_ref_user.merchant, e_amz_ref_user.category.name, e_amz_ref_user.category_source),
                         ('Amazon (Refund)', 'Refunds', 'USER'))

        # Sentinel untouched
        self.assertEqual((e_sentinel.merchant, e_sentinel.merchant_key, e_sentinel.category),
                         ('Amzad Qureshi', 'AMZADQURESHI', None))

        # AWS rescued from Shopping -> Subscriptions
        self.assertEqual((e_aws_wrong.merchant, e_aws_wrong.merchant_key, e_aws_wrong.category.name),
                         ('AWS', 'AWS', 'Subscriptions'))

        # Historical Amazon Pay CC bill payments untouched (NOT folded to retail Amazon Shopping)
        self.assertEqual((e_amz_cc_none.merchant, e_amz_cc_none.merchant_key, e_amz_cc_none.category),
                         ('Amazon Pay', 'AMAZONPAY', None))
        self.assertEqual((e_amz_cc_legacy.merchant, e_amz_cc_legacy.merchant_key),
                         ('Amazon Pay', 'AMAZONPAY'))

        # Substring false-positive sentinels untouched
        self.assertEqual((e_delicious.merchant, e_delicious.merchant_key), ('Delicious Bakery', 'DELICIOUSBAKERY'))
        self.assertEqual((e_foodmart.merchant, e_foodmart.merchant_key), ('Foodmart', 'FOODMART'))
        self.assertEqual((e_micromax.merchant, e_micromax.merchant_key), ('Micromax', 'MICROMAX'))

    def test_migration_0017_repairs_amex_excc_and_bogus_credit_card_source_idempotently(self):
        real_bank_4689 = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='4689', is_auto=True,
        )
        bogus_cc_4689 = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='HDFC Bank', last4='4689', is_auto=True,
        )
        amex_2005 = PaymentSource.objects.create(
            group=self.group, kind='CREDIT_CARD', institution='American Express', last4='2005', is_auto=True,
        )
        MerchantRule.objects.create(
            group=self.group, merchant_key='EXCCHDFCBANK', merchant_label='UPI · excc@hdfcbank',
            category=self.cats['Transfers'], source='AI',
        )
        debit = Expense.objects.create(
            group=self.group, amount=Decimal('53000.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 28), source='EMAIL', channel='UPI',
            merchant='UPI · excc@hdfcbank', merchant_raw='VPA *************excc@hdfcbank',
            merchant_key='EXCCHDFCBANK', payment_source=bogus_cc_4689,
            category=self.cats['Transfers'], category_source='USER',
            is_flagged=True, flag_reviewed=False, flag_reasons=['High-value first-time payment'],
        )
        credit = Expense.objects.create(
            group=self.group, amount=Decimal('53000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28), source='EMAIL', channel='CARD',
            merchant='Credit Card Bill Payment', merchant_raw='', merchant_key='',
            payment_source=amex_2005, category=self.cats['Credit Card Payment'],
            category_source='KEYWORD', paired_expense=None,
        )

        # Execute twice to verify strict idempotency
        self.mod.fold_canonical_platforms_forward(django_apps, None)
        self.mod.fold_canonical_platforms_forward(django_apps, None)

        debit.refresh_from_db()
        credit.refresh_from_db()

        self.assertFalse(PaymentSource.objects.filter(pk=bogus_cc_4689.pk).exists())
        self.assertEqual(debit.payment_source_id, real_bank_4689.pk)
        self.assertEqual((debit.merchant, debit.merchant_key), ('Credit Card Bill', 'CREDITCARDPAYMENT'))
        self.assertEqual((debit.category.name, debit.category_source), ('Credit Card Payment', 'MATCH'))
        self.assertFalse(debit.is_flagged)
        self.assertEqual(debit.flag_reasons, [])
        self.assertEqual(credit.paired_expense_id, debit.pk)
        self.assertEqual(credit.category_source, 'MATCH')
        self.assertFalse(MerchantRule.objects.filter(group=self.group, merchant_key='EXCCHDFCBANK').exists())
        self.assertTrue(BrandKnowledge.objects.filter(merchant_key='EXCCHDFCBANK', source='SEED').exists())

    def test_migration_0017_repairs_misfiled_bank_account_credit_refunds_idempotently(self):
        hdfc_0824 = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='HDFC Bank', last4='0824', is_auto=True,
        )
        navi_bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='Navi', last4='', is_auto=True,
        )
        amz_bank = PaymentSource.objects.create(
            group=self.group, kind='BANK_ACCOUNT', institution='Amazon Pay', last4='', is_auto=True,
        )

        # 1. Exact prod bug row: Atul Kumar Khetan ₹60,000 on HDFC ••0824 stuck on Refunds (KEYWORD) -> Transfers
        huf_credit = Expense.objects.create(
            group=self.group, amount=Decimal('60000.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 28), source='EMAIL', channel='OTHER',
            merchant='Atul Kumar Khetan', merchant_raw='ATUL KUMAR KHETAN',
            merchant_key='ATULKUMARKHETAN', payment_source=hdfc_0824,
            category=self.cats['Refunds'], category_source='KEYWORD',
            email_subject='❗ New Deposit Alert: Check your A/c balance now!',
        )
        # 2. Investment return misfiled via old 'return' substring: Grip Broking ₹12 -> Transfers
        grip_kw = Expense.objects.create(
            group=self.group, amount=Decimal('12.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 21), source='EMAIL', channel='OTHER',
            merchant='Grip Broking', merchant_raw='Grip Broking Private Limited',
            merchant_key='GRIPBROKING', payment_source=navi_bank,
            category=self.cats['Refunds'], category_source='KEYWORD',
            email_subject="Congratulations! Your returns for investment in Navi Finserv Ltd May'27 are here",
        )
        # 3. Genuine Amazon Pay Refund Voucher (explicit 'Refund' in subject) -> MUST stay Refunds
        amz_voucher = Expense.objects.create(
            group=self.group, amount=Decimal('375.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 11), source='EMAIL', channel='OTHER',
            merchant='Unknown merchant', merchant_raw='', merchant_key='',
            payment_source=amz_bank, category=self.cats['Refunds'], category_source='KEYWORD',
            email_subject='Amazon has added a Refund Voucher to Your Account',
        )
        # 4. Known SPEND brand bank credit (Meesho without refund word in subject) -> MUST stay Refunds
        meesho_bank = Expense.objects.create(
            group=self.group, amount=Decimal('499.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 14), source='EMAIL', channel='IMPS',
            merchant='Meesho', merchant_raw='MEESHO TECHNOLOGIES', merchant_key='MEESHO',
            payment_source=hdfc_0824, category=self.cats['Refunds'], category_source='KEYWORD',
            email_subject='HDFC Bank Deposit Alert',
        )
        # 5. Linked refund_of bank credit (even with unknown merchant & no keywords) -> MUST stay Refunds
        orig_debit = Expense.objects.create(
            group=self.group, amount=Decimal('850.00'), direction='DEBIT',
            txn_date=datetime.date(2026, 12, 10), source='EMAIL',
            merchant='Local Tailors', merchant_key='LOCALTAILORS',
            payment_source=hdfc_0824, category=self.cats['Shopping'], category_source='USER',
        )
        linked_refund = Expense.objects.create(
            group=self.group, amount=Decimal('850.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 12, 12), source='EMAIL',
            merchant='Local Tailors', merchant_key='LOCALTAILORS',
            payment_source=hdfc_0824, category=self.cats['Refunds'], category_source='KEYWORD',
            email_subject='New Deposit Alert', refund_of=orig_debit,
        )
        # 6. USER-marked Refunds on bank credit -> MUST be preserved untouched
        user_marked = Expense.objects.create(
            group=self.group, amount=Decimal('11.00'), direction='CREDIT',
            txn_date=datetime.date(2026, 11, 20), source='EMAIL',
            merchant='Grip Broking', merchant_raw='Grip Broking Private Limited',
            merchant_key='GRIPBROKING', payment_source=navi_bank,
            category=self.cats['Refunds'], category_source='USER',
            email_subject="Congratulations! Your returns for investment in Navi Finserv Ltd May'27 are here",
        )

        # Run twice to guarantee strict idempotency
        self.mod.fold_canonical_platforms_forward(django_apps, None)
        self.mod.fold_canonical_platforms_forward(django_apps, None)

        for obj in (huf_credit, grip_kw, amz_voucher, meesho_bank, linked_refund, user_marked):
            obj.refresh_from_db()

        self.assertEqual((huf_credit.category.name, huf_credit.category_source), ('Transfers', 'KEYWORD'))
        self.assertEqual((grip_kw.category.name, grip_kw.category_source), ('Transfers', 'KEYWORD'))
        self.assertEqual((amz_voucher.category.name, amz_voucher.category_source), ('Refunds', 'KEYWORD'))
        self.assertEqual((meesho_bank.category.name, meesho_bank.category_source), ('Refunds', 'KEYWORD'))
        self.assertEqual((linked_refund.category.name, linked_refund.category_source), ('Refunds', 'KEYWORD'))
        self.assertEqual((user_marked.category.name, user_marked.category_source), ('Refunds', 'USER'))


class Migration0018AmazonGroceryTests(TestCase):
    def test_migration_0018_seeds_amazon_grocery_brands_and_keywords_idempotently(self):
        import importlib
        from django.apps import apps as django_apps
        from .models import KeywordKnowledge

        mig = importlib.import_module('expenses.migrations.0018_icici_amazon_grocery_knowledge')

        # Simulate stale AI brand and missing keywords before migration
        BrandKnowledge.objects.update_or_create(
            merchant_key='AMAZONPAYGROCERY',
            defaults={
                'display_name': 'Amazon',
                'category_name': 'Shopping',
                'icon': 'package_2',
                'source': 'AI',
                'confidence': 0.8,
            },
        )
        KeywordKnowledge.objects.filter(keyword__in=('GROCERY', 'GROCERIES')).delete()

        # Run twice to verify strict idempotency
        mig.seed_amazon_grocery_knowledge(django_apps, None)
        mig.seed_amazon_grocery_knowledge(django_apps, None)

        for key in ('AMAZONPAYGROCERY', 'AMAZONPAYGROCERIES', 'AMAZONGROCERY', 'AMAZONGROCERIES', 'AMZNGROCERY'):
            bk = BrandKnowledge.objects.get(merchant_key=key)
            self.assertEqual((bk.display_name, bk.category_name, bk.source), ('Amazon Fresh', 'Groceries', 'SEED'))

        for kw in ('GROCERY', 'GROCERIES'):
            kk = KeywordKnowledge.objects.get(keyword=kw)
            self.assertEqual(kk.category_name, 'Groceries')

        # Regular Amazon Pay remains Shopping while Amazon Pay In Grocery resolves to Amazon Fresh / Groceries
        disp, key = normalize_merchant('AMAZON PAY IN GROCERY')
        self.assertEqual((disp, key), ('Amazon Fresh', 'AMAZONFRESH'))
        self.assertEqual(brand_category(key, f'{disp} AMAZON PAY IN GROCERY'), 'Groceries')

        disp_pay, key_pay = normalize_merchant('AMAZON PAY')
        self.assertEqual((disp_pay, key_pay), ('Amazon', 'AMAZON'))
        self.assertEqual(brand_category(key_pay, f'{disp_pay} AMAZON PAY'), 'Shopping')
