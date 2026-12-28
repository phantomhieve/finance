"""Tests for expenses AI prompts, surgical PII masking, deduplication, failover, anomaly context, and sync merge."""
from __future__ import annotations

import datetime
import json
import time
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from pftracker.ai_gateway import AINode, AIGateway, TaskProfile, TaskType, ai_config
from pftracker.ai_gateway.registry import NodeRegistry, ProviderRegistry
from pftracker.ai_gateway.sanitizer import detect_prompt_injection, mask_pii
from tracker.models import AccountGroup, User

from .ai.prompts import (
    ANOMALY_SYSTEM,
    CATEGORISE_SYSTEM,
    EXTRACT_SYSTEM,
    MATCH_SYSTEM,
    MONTHLY_NOTE_SYSTEM,
    STATEMENT_SYSTEM,
    build_extract_prompt,
    build_match_prompt,
    build_statement_prompt,
)
from .ai.runner import _canonical_categorise_key, categorise, monthly_commentary
from .ai.schemas import AnomalyBatchResult, AnomalyItem, CategoryBatch, CategoryChoice, ExtractedTxn, MonthlyNote
from .anomaly import ai_detect_anomalies_for_expenses
from .models import Expense, ExpenseCategory, GmailAccount, PaymentSource
from .sync import ingest_email


class SurgicalMaskingPromptTests(SimpleTestCase):
    """Ensure prompt builders mask cards/accounts/PII without corrupting JSON, IDs, dates, or amounts >= ₹1L."""

    def test_build_match_prompt_preserves_large_ids_and_amounts_while_masking_pii(self):
        items = [
            {
                "line_id": 123456,
                "date": "2026-12-05",
                "description": "AMZN MKTP Card 4111-2222-3333-4444 phone +91 9876543210",
                "amount": "150000.00",
                "direction": "DEBIT",
                "candidates": [
                    {
                        "expense_id": 654321,
                        "date": "2026-12-04",
                        "merchant": "Amazon",
                        "raw": "A/c 123456789012 PAN ABCDE1234F",
                        "amount": "150000.00",
                        "currency": "INR",
                        "channel": "CARD",
                        "recorded_from": "EMAIL",
                    }
                ],
            }
        ]
        prompt = build_match_prompt(items)
        prefix = "Statement lines with candidates:\n"
        self.assertTrue(prompt.startswith(prefix))
        parsed = json.loads(prompt[len(prefix):])
        self.assertEqual(parsed[0]["line_id"], 123456)
        self.assertEqual(parsed[0]["amount"], "150000.00")
        self.assertEqual(parsed[0]["candidates"][0]["expense_id"], 654321)
        self.assertEqual(parsed[0]["candidates"][0]["amount"], "150000.00")
        self.assertNotIn("4111-2222-3333-4444", parsed[0]["description"])
        self.assertIn("4444", parsed[0]["description"])
        self.assertNotIn("9876543210", parsed[0]["description"])
        self.assertIn("[PHONE_REDACTED]", parsed[0]["description"])
        self.assertNotIn("123456789012", parsed[0]["candidates"][0]["raw"])
        self.assertIn("9012", parsed[0]["candidates"][0]["raw"])
        self.assertNotIn("ABCDE1234F", parsed[0]["candidates"][0]["raw"])

    def test_build_statement_prompt_preserves_lakh_amounts_and_compact_dates(self):
        raw = (
            "Card No: 4111 2222 3333 4444\n"
            "051226 VIJAY SALES MUMBAI 125000.00\n"
            "061226 BLINK COMMERCE 1450.50\n"
            "A/c 987654321098\n"
        )
        prompt = build_statement_prompt(raw)
        self.assertIn("125000.00", prompt)
        self.assertIn("051226", prompt)
        self.assertNotIn("4111 2222 3333 4444", prompt)
        self.assertIn("4444", prompt)
        self.assertNotIn("987654321098", prompt)
        self.assertIn("1098", prompt)

    def test_build_extract_prompt_masks_account_preserving_last4_and_lakh_amount(self):
        prompt = build_extract_prompt(
            "HDFC Bank Alert",
            "A/c 12345678 debited by Rs 150000.00 towards VIJAY SALES on 05-12-2026.",
        )
        self.assertIn("Subject: HDFC Bank Alert", prompt)
        self.assertNotIn("12345678", prompt)
        self.assertIn("XXXX5678", prompt)
        self.assertIn("150000.00", prompt)

    def test_decimal_lakh_amounts_immediately_after_card_or_account_not_corrupted(self):
        samples = (
            "HDFC Bank Credit Card 150000.00",
            "Paid via Credit Card 125000.50 on 05-12-2026",
            "Account 150000.00 debited",
            "Account 150000000.00 debited",
        )
        for sample in samples:
            st_out = build_statement_prompt(sample)
            self.assertEqual(st_out, sample, f"Statement prompt corrupted: {sample!r} -> {st_out!r}")
            pii_out = mask_pii(sample)
            self.assertEqual(pii_out, sample, f"mask_pii corrupted: {sample!r} -> {pii_out!r}")

        # Sentence-ending account numbers (dot NOT followed by a digit) must still be masked!
        end_acct = build_extract_prompt("Alert", "Debited from A/c 123456789012.")
        self.assertNotIn("123456789012", end_acct)
        self.assertIn("XXXXXXXX9012.", end_acct)
        self.assertIn("[ACCOUNT_REDACTED].", mask_pii("Debited from A/c 123456789012."))

    def test_sanitizer_and_prompt_masking_are_linear_on_adversarial_inputs(self):
        adversarial_payloads = [
            "account" + " " * 6000 + "x",
            "a/c" + " " * 12000 + "x",
            "otp" + " " * 12000 + "x",
            "verification code" + " " * 12000 + "x",
            "<" + " " * 12000 + "x",
            "< / " * 3000,
            "user@" + "a." * 3000 + "!",
            "a." * 6000 + "!",
            "a@" * 3000,
            "card" + " " * 12000 + "x",
        ]
        for payload in adversarial_payloads:
            t0 = time.perf_counter()
            mask_pii(payload)
            detect_prompt_injection(payload)
            build_statement_prompt(payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 50.0, f"Potential ReDoS ({elapsed_ms:.1f}ms) on payload prefix {payload[:24]!r}")


class CategoriseDeduplicationTests(SimpleTestCase):
    """Ensure context-aware deduplication never collapses unrelated or unknown-merchant items."""

    def test_unknown_merchants_never_collapse(self):
        items = [
            {"id": 101, "merchant": "Unknown merchant", "raw": "", "amount": 500.0, "direction": "DEBIT", "channel": "CARD"},
            {"id": 102, "merchant": "Unknown merchant", "raw": "", "amount": 2500.0, "direction": "DEBIT", "channel": "CARD"},
            {"id": 103, "merchant": "(unknown)", "raw": "UPI/111/ALPHA SHOP", "amount": 300.0, "direction": "DEBIT", "channel": "UPI"},
            {"id": 104, "merchant": "(unknown)", "raw": "UPI/222/BETA CLINIC", "amount": 900.0, "direction": "DEBIT", "channel": "UPI"},
        ]
        keys = [_canonical_categorise_key(it) for it in items]
        self.assertEqual(len(set(keys)), 4)

    @mock.patch("expenses.ai.runner.gateway.generate_structured")
    @mock.patch("expenses.ai.runner.ai_available", return_value=True)
    def test_same_display_merchant_with_different_context_stays_separate(self, mock_avail, mock_gen):
        items = [
            {
                "id": 1,
                "merchant": "Amazon",
                "raw": "AMAZON FRESH",
                "subject": "Your Amazon Fresh grocery order",
                "amount": 1200.0,
                "direction": "DEBIT",
                "channel": "CARD",
            },
            {
                "id": 2,
                "merchant": "Amazon",
                "raw": "AMAZON PRIME",
                "subject": "Your Amazon Prime membership renewal",
                "amount": 1499.0,
                "direction": "DEBIT",
                "channel": "CARD",
            },
            {
                "id": 3,
                "merchant": "Amazon",
                "raw": "AMAZON FRESH",
                "subject": "Your Amazon Fresh grocery order",
                "amount": 850.0,
                "direction": "DEBIT",
                "channel": "CARD",
            },
            {
                "id": 4,
                "merchant": "Unknown merchant",
                "raw": "",
                "amount": 400.0,
                "direction": "DEBIT",
                "channel": "CARD",
            },
            {
                "id": 5,
                "merchant": "Unknown merchant",
                "raw": "",
                "amount": 900.0,
                "direction": "DEBIT",
                "channel": "CARD",
            },
        ]
        mock_gen.return_value = CategoryBatch(
            results=[
                CategoryChoice(id=1, category="Groceries", confidence=0.95),
                CategoryChoice(id=2, category="Subscriptions", confidence=0.96),
                CategoryChoice(id=4, category="Shopping", confidence=0.60),
                CategoryChoice(id=5, category="Eating Out", confidence=0.62),
            ]
        )
        out = categorise(items, ["Groceries", "Subscriptions", "Shopping", "Eating Out"], [])
        # Items 1 & 3 share identical context and dedupe together; 2, 4, 5 stay distinct -> 4 reps sent
        sent_prompt = mock_gen.call_args.kwargs["prompt"]
        self.assertIn('"id":1', sent_prompt)
        self.assertIn('"id":2', sent_prompt)
        self.assertNotIn('"id":3', sent_prompt)
        self.assertIn('"id":4', sent_prompt)
        self.assertIn('"id":5', sent_prompt)
        self.assertEqual(out[1], ("Groceries", 0.95))
        self.assertEqual(out[3], ("Groceries", 0.95))
        self.assertEqual(out[2], ("Subscriptions", 0.96))
        self.assertEqual(out[4], ("Shopping", 0.60))
        self.assertEqual(out[5], ("Eating Out", 0.62))


class GatewayFailoverAndConfigTests(SimpleTestCase):
    """Verify MONTHLY_EXPENSE_NOTE failover translation, domain overrides, GEMINI_TIMEOUT, and PHONE_PATTERN."""

    @mock.patch("expenses.ai.runner.gateway.generate_structured")
    @mock.patch("expenses.ai.runner.ai_available", return_value=True)
    def test_monthly_commentary_defers_model_resolution_to_gateway_by_default(self, mock_avail, mock_gen):
        mock_gen.return_value = MonthlyNote(headline="Steady month", observations=["Groceries stable"])
        res = monthly_commentary({"total_spend": 50000})
        self.assertEqual(res, {"headline": "Steady month", "observations": ["Groceries stable"]})
        kwargs = mock_gen.call_args.kwargs
        self.assertEqual(kwargs["task"], TaskProfile.MONTHLY_EXPENSE_NOTE)
        self.assertIsNone(kwargs["model"])
        self.assertNotIn("thinking_level", kwargs)

    def test_monthly_commentary_cross_provider_failover_translates_to_shakti_model(self):
        gw = AIGateway()
        gw._initialized = True
        mock_gemini = mock.MagicMock()
        mock_shakti = mock.MagicMock()
        mock_gemini.generate_structured.side_effect = RuntimeError("503 Gemini down")
        mock_shakti.generate_structured.return_value = MonthlyNote(
            headline="Fallback summary", observations=["Worked on Shakti"]
        )

        orig_gemini = ProviderRegistry.get("gemini")
        orig_openai = ProviderRegistry.get("openai_compatible")
        ProviderRegistry.register("gemini", mock_gemini)
        ProviderRegistry.register("openai_compatible", mock_shakti)
        try:
            gw.node_registry.register(
                AINode(
                    id="gemini-cloud",
                    provider="gemini",
                    priority=1,
                    api_keys=["gk1"],
                    default_model="gemini-3.8-flash",
                )
            )
            gw.node_registry.register(
                AINode(
                    id="shakti-primary",
                    provider="openai_compatible",
                    priority=2,
                    api_keys=["sk1"],
                    default_model="deepseek-r1",
                    model_overrides={TaskType.FAST: "deepseek-r1"},
                )
            )
            with (
                self.settings(DEBUG=False),
                mock.patch("expenses.ai.runner.gateway", gw),
                mock.patch("expenses.ai.runner.ai_available", return_value=True),
            ):
                note = monthly_commentary({"total_spend": 42000})
            self.assertEqual(note["headline"], "Fallback summary")
            shakti_kwargs = mock_shakti.generate_structured.call_args.kwargs
            # Must translate gemini-3.8-flash -> deepseek-r1 instead of pinning Gemini's model name
            self.assertEqual(shakti_kwargs["model"], "deepseek-r1")
        finally:
            if orig_gemini:
                ProviderRegistry.register("gemini", orig_gemini)
            if orig_openai:
                ProviderRegistry.register("openai_compatible", orig_openai)

    def test_expenses_gemini_model_applies_to_digest_profiles_in_prod(self):
        with self.settings(EXPENSES_GEMINI_MODEL="gemini-custom-digest"):
            for prof in (TaskProfile.MONTHLY_EXPENSE_NOTE, TaskProfile.WEEKLY_BRIEF):
                prod_cfg = ai_config.resolve(prof, is_debug=False)
                self.assertEqual(prod_cfg.model, "gemini-custom-digest")
                dev_cfg = ai_config.resolve(prof, is_debug=True)
                self.assertEqual(dev_cfg.model, "gemini-3.8-flash")

    def test_gemini_timeout_env_var_and_fallback(self):
        reg = NodeRegistry()
        with (
            self.settings(GEMINI_API_KEY="test-key", SHAKTI_API_KEY="", SHAKTI_API_KEYS="", AI_NODES=""),
            mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key", "GEMINI_TIMEOUT": "120", "SHAKTI_API_KEY": "", "AI_NODES": ""}, clear=False),
        ):
            reg.load_from_environment()
            self.assertEqual(reg.get("gemini-cloud").timeout, 120.0)

        with (
            self.settings(GEMINI_API_KEY="test-key", SHAKTI_API_KEY="", SHAKTI_API_KEYS="", AI_NODES=""),
            mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key", "GEMINI_TIMEOUT": "not-a-number", "SHAKTI_API_KEY": "", "AI_NODES": ""}, clear=False),
        ):
            reg.load_from_environment()
            self.assertEqual(reg.get("gemini-cloud").timeout, 60.0)

    def test_phone_pattern_does_not_corrupt_long_numeric_utrs(self):
        utr_text = "UPI/P2M/129876543210/ZEPTO and mobile +91 9876543210 and 8765432109@ybl"
        masked = mask_pii(utr_text)
        # 12-digit UTR ending in 9876543210 must NOT be partially corrupted
        self.assertIn("129876543210", masked)
        # Standalone mobile numbers must still be redacted
        self.assertEqual(masked.count("[PHONE_REDACTED]"), 2)
        self.assertNotIn("+91 9876543210", masked)
        self.assertNotIn("8765432109@ybl", masked)


class PromptContentContractTests(SimpleTestCase):
    """Verify upgraded prompt guidance covers Indian legal entities, taxonomy, and edge cases."""

    def test_categorise_system_covers_legal_entities_gateways_and_examples(self):
        for expected in (
            "Blink Commerce",
            "BLINKCOMMERCELI",
            "Kiranakart",
            "Fashnear",
            "Cloudtail",
            "Appario",
            "Amazon Fresh",
            "Bundl Technologies",
            "Scootsy",
            "Eternal Limited",
            "Innovative Retail",
            "Brainbees",
            "RAZORPAY",
            "multi-category",
            "subject",
            "notes",
            "0.85-1.00",
            "Google Gemini",
            "Perplexity",
            "1,800/mo to ₹6,000/mo",
            "recurring_hint",
        ):
            self.assertIn(expected, CATEGORISE_SYSTEM)

    def test_other_expense_prompts_cover_key_domain_rules(self):
        self.assertIn("currency", EXTRACT_SYSTEM)
        self.assertIn("available balance", EXTRACT_SYSTEM.lower())
        self.assertIn("mandate", EXTRACT_SYSTEM.lower())

        self.assertIn("POSITIVE number", STATEMENT_SYSTEM)
        self.assertIn("future EMI amortization schedules", STATEMENT_SYSTEM)

        self.assertIn("BLINK COMMERCE", MATCH_SYSTEM)
        self.assertIn("KIRANAKART", MATCH_SYSTEM)
        self.assertIn("FASHNEAR", MATCH_SYSTEM)
        self.assertIn("1-to-1 uniqueness", MATCH_SYSTEM)

        self.assertIn("previous_month_spend", MONTHLY_NOTE_SYSTEM)
        self.assertIn("flagged_count", MONTHLY_NOTE_SYSTEM)

        self.assertIn("13-Category Taxonomy", ANOMALY_SYSTEM)
        self.assertIn('category_source == "USER"', ANOMALY_SYSTEM)
        self.assertIn("plan tier upgrades", ANOMALY_SYSTEM)
        self.assertIn("Return ONLY suspicious transactions", ANOMALY_SYSTEM)
        self.assertNotIn("severity", AnomalyItem.model_fields)


class AnomalyContextAndSyncMergeTests(TestCase):
    """Verify anomaly AI receives category_source & 180d medians, and sync merges AI merchant without wiping regex fields."""

    def setUp(self):
        self.group = AccountGroup.objects.create(name="AI Prompts Test Group")
        self.user = User.objects.create_user(
            username="ai_prompt_user", password="pw", group=self.group, user_type="PRIMARY",
        )
        self.cat_groceries = ExpenseCategory.objects.create(group=self.group, name="Groceries", kind="SPEND")
        self.cat_kids = ExpenseCategory.objects.create(group=self.group, name="Kids", kind="SPEND")
        self.cat_invest = ExpenseCategory.objects.create(group=self.group, name="Investments", kind="TRANSFER")
        self.card = PaymentSource.objects.create(
            group=self.group, kind="CREDIT_CARD", institution="HDFC Bank", last4="4422", owner=self.user,
        )

    def test_ai_detect_anomalies_sends_category_source_and_scoped_medians(self):
        # 5 historical Groceries txns -> median ₹600
        for idx, amt in enumerate(("400", "500", "600", "700", "800"), start=1):
            Expense.objects.create(
                group=self.group,
                amount=Decimal(amt),
                direction="DEBIT",
                txn_date=datetime.date(2026, 11, idx),
                merchant="Zepto",
                merchant_key="ZEPTO",
                category=self.cat_groceries,
                category_source="KEYWORD",
                payment_source=self.card,
            )
        # 5 historical Investments txns (NOT in batch -> must NEVER leak into category_medians)
        for idx in range(1, 6):
            Expense.objects.create(
                group=self.group,
                amount=Decimal("25000"),
                direction="DEBIT",
                txn_date=datetime.date(2026, 11, idx),
                merchant="Zerodha",
                merchant_key="ZERODHA",
                category=self.cat_invest,
                category_source="KEYWORD",
            )
        # User explicitly overrode one Blinkit order to Kids
        target_kids = Expense.objects.create(
            group=self.group,
            amount=Decimal("1400"),
            direction="DEBIT",
            txn_date=datetime.date(2026, 12, 10),
            merchant="Blinkit",
            merchant_key="BLINKIT",
            category=self.cat_kids,
            category_source="USER",
            payment_source=self.card,
        )
        target_groc = Expense.objects.create(
            group=self.group,
            amount=Decimal("650"),
            direction="DEBIT",
            txn_date=datetime.date(2026, 12, 11),
            merchant="Blinkit",
            merchant_key="BLINKIT",
            category=self.cat_groceries,
            category_source="KEYWORD",
            payment_source=self.card,
        )

        captured: dict = {}

        def fake_detect(items, context):
            captured["items"] = items
            captured["context"] = context
            return {}

        with (
            mock.patch("expenses.anomaly.ai.ai_available", return_value=True),
            mock.patch("expenses.anomaly.ai.detect_anomalies", side_effect=fake_detect),
        ):
            ai_detect_anomalies_for_expenses([target_kids, target_groc], group=self.group)

        by_id = {it["id"]: it for it in captured["items"]}
        self.assertEqual(by_id[target_kids.pk]["category_source"], "USER")
        self.assertEqual(by_id[target_groc.pk]["category_source"], "KEYWORD")
        medians = captured["context"].get("category_medians", {})
        self.assertIn("Groceries", medians)
        self.assertEqual(medians["Groceries"], 600.0)
        # Kids has <5 history rows, Investments wasn't in batch -> neither appears
        self.assertNotIn("Kids", medians)
        self.assertNotIn("Investments", medians)

    def test_sync_merges_ai_merchant_without_discarding_regex_fields(self):
        acct = GmailAccount.objects.create(group=self.group, user=self.user, email="alerts@example.com")
        received_at = timezone.make_aware(datetime.datetime(2026, 12, 15, 14, 30, 0))
        # Realistic alert where regex parses amount, bank, last4, ref, time, channel=AUTO_DEBIT, but misses merchant
        subject = "HDFC Bank: Auto-debit alert"
        body = (
            "Rs. 1,499.00 has been debited from HDFC Bank A/c XX4689 on 15-12-2026 at 14:25:10 "
            "via Standing Instruction Ref No SI9988776655."
        )
        ai_txn = ExtractedTxn(
            is_transaction=True,
            amount=1499.0,
            currency="INR",
            direction="DEBIT",
            date="2026-12-15",
            merchant="Netflix India",
            instrument="BANK_ACCOUNT",
            last4="4689",
        )
        with mock.patch("expenses.sync.ai.extract_transaction", return_value=ai_txn):
            kind, exp = ingest_email(
                acct, "msg-merge-1", "alerts@hdfcbank.net", subject, body, received_at,
            )

        self.assertEqual(kind, "TXN")
        self.assertIsNotNone(exp)
        self.assertEqual(exp.merchant, "Netflix")
        self.assertEqual(exp.merchant_key, "NETFLIX")
        # Regex-extracted fields must be preserved (NOT wiped by AI fallback!)
        self.assertEqual(exp.channel, "AUTO_DEBIT")
        self.assertEqual(exp.reference, "SI9988776655")
        self.assertEqual(exp.txn_time, datetime.time(14, 25, 10))
        self.assertIsNotNone(exp.payment_source)
        self.assertEqual(exp.payment_source.institution, "HDFC Bank")
        self.assertEqual(exp.payment_source.last4, "4689")

    def test_anomaly_batch_result_deserializes_legacy_severity_gracefully(self):
        raw = '{"anomalies":[{"id":1,"is_suspicious":true,"reasons":["Double charge"],"severity":"HIGH"}]}'
        parsed = AnomalyBatchResult.model_validate_json(raw)
        self.assertEqual(len(parsed.anomalies), 1)
        self.assertEqual(parsed.anomalies[0].id, 1)
        self.assertTrue(parsed.anomalies[0].is_suspicious)
