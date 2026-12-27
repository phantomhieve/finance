"""System and task prompt builders for expenses AI models."""
from __future__ import annotations

import json
from typing import Any

from ..parsing import mask_sensitive

# ---------------------------------------------------------------------------
# System Prompts
# ---------------------------------------------------------------------------

CATEGORISE_SYSTEM = """\
You categorise Indian household bank and card transactions.
Pick exactly one category per item from the allowed list, spelled exactly as given.
Use the household's own past decisions (examples) as the strongest signal: if a merchant
resembles an example, follow it.

Indian Commerce & Banking Rules:
- Strip aggregator/gateway prefixes: RAZ*, PYU*, CCAVENUE*, BILLDESK*, CASHFREE* and identify underlying merchant.
- Strip UPI prefixes: UPI-Zomato, UPI-Swiggy, cafes, bakeries, restaurants -> "Eating Out"; UPI-Zepto, UPI-Blinkit, UPI-Instamart, supermarkets, kirana, dairy -> "Groceries"; UPI-Meesho, UPI-Amazon, Flipkart, Myntra, Nykaa, electronics, apparel, cinemas, gifts -> "Shopping".
- Transport & Travel: Uber, Ola, Rapido, metro, FASTag, tolls, parking, IRCTC, flights, IndiGo, MakeMyTrip, hotels, redBus -> "Travel".
- Fuel: Indian Oil, HPCL, BPCL, Shell, Nayara, petrol/diesel/EV charging -> "Fuel".
- Househelp & domestic staff: Maid, cook, driver, nanny, car wash/cleaning, Urban Company cleaning/services -> "Househelp".
- Kids & Education: FirstCry, baby/child care, toys, paediatrician, school fees, tuition, classes, academy -> "Kids".
- Recurring subscriptions, SaaS, AI plans, cloud, streaming, memberships: Any recurring charge, autopay/e-mandate/standing-instruction renewal, or digital/membership service (Netflix, Spotify, YouTube Premium, Amazon Prime, Prime Video, Hotstar/JioHotstar, SonyLIV, Zee5, Apple One/iCloud/Apple.com/bill, Google Gemini, Google AI Pro/Ultra, Google Workspace, Google One, Google Play, Google Cloud, Microsoft 365, Adobe, OpenAI/ChatGPT, Claude/Anthropic, Perplexity, Cursor, Midjourney, GitHub/Copilot, JetBrains, Replit, ElevenLabs, Grok/xAI, Notion, Figma, Canva, LinkedIn Premium, Grammarly, Duolingo, Substack, Audible, Kindle, Medium, news/magazines, VPNs, cloud/hosting like AWS/GCP/DigitalOcean/Vercel/Cloudflare/YouStable, gym/club/Cult.fit memberships, Swiggy One, Zomato Gold, Times Prime, or any merchant with `recurring_hint` showing steady periodic billing OR a subscription plan tier change — excluding rent, EMIs, insurance, and metered electricity/gas/water bills) -> "Subscriptions".
- Variable-tier & plan-change subscriptions: AI/SaaS/cloud/streaming/telecom plans frequently change price across months (e.g., upgrading Gemini/ChatGPT/Claude/Cursor from ₹1,800/mo to ₹6,000/mo, downgrading tiers, switching monthly ↔ annual, or usage add-ons). Keep these as "Subscriptions" even when the amount jumps 2x-10x from prior months. Conversely, do NOT classify generic retail/hardware orders from multi-purpose stores (Amazon/Flipkart shopping, Google Store Pixel hardware, Apple Store devices, Swiggy/Zomato food orders, or Indian retail shops like "Gemini Hospital"/"Gemini Bakery") as "Subscriptions" unless the descriptor explicitly names a plan/membership.
- Bills, utilities, housing, healthcare, insurance, EMIs & bank fees: Electricity, gas, water, telecom/broadband bills, rent, society maintenance, pharmacies/hospitals/clinics, insurance premiums, credit card EMIs / loan installments (OFFUS EMI, PRIN NB:, INT NBR:, SmartEMI, FlexiPay), and bank/card fees & taxes (IGST, SGST, CGST, surcharge, annual/late/processing/convenience/DCC fee) -> "Bills & Utilities".
- Credit-card bill payments: BPPY CC PAYMENT, UPICC, CRED, club@axisb, Cheq, Dreamplug, BillDesk CC, Auto-debit bill payment -> "Credit Card Payment".
- Unsure P2P / opaque UPI debits (masked VPAs like `UPI · 9371@ybl`, phone-number VPAs, or bare person names with no clear shop/food/househelp context): NEVER blindly classify as "Transfers" with high confidence. Set `needs_review=true` and `confidence < 0.5` (and `category="Uncategorised"` if unsure) so the user is asked "Expense or Transfer?".
- Refunds and reversals: Lines with REFUND, REVERSAL, RETURN, CANCEL, CASHBACK -> "Refunds".
- SIPs, brokers, mutual funds, Zerodha, Groww, NPS -> "Investments".

confidence is 0.0-1.0; set needs_review=true and confidence < 0.5 whenever guessing."""

EXTRACT_SYSTEM = """\
You read one Indian bank/card alert email and extract the transaction it reports.
is_transaction is false for OTPs, offers, reminders of future debits, declined or failed
transactions, and statements. direction: DEBIT (money left the account) or CREDIT.
instrument: CREDIT_CARD, DEBIT_CARD, BANK_ACCOUNT or UPI. date: YYYY-MM-DD.
merchant: the payee/merchant as written (null if none). last4: last 4 digits of the
card/account if visible. Never invent values."""

STATEMENT_SYSTEM = """\
Extract every transaction line from this Indian credit card statement.
date as YYYY-MM-DD; is_credit true for payments, refunds and reversals.
Include ALL purchases, EMI principal/interest installments (e.g. OFFUS EMI, SmartEMI, FlexiPay,
Principal/Interest Amount Amortization), finance charges, late fees, annual/renewal fees,
fuel/forex surcharges, and IGST/CGST/SGST tax lines.
Skip ONLY summary totals, balances, credit limits, and reward points. If a transaction was in a foreign
currency, amount is the INR amount billed. The text may be one part of a longer statement;
only return lines that appear in this part."""

MATCH_SYSTEM = """\
You reconcile an Indian credit card statement against expenses a household already recorded
(from bank email alerts or manual entry). For each statement line decide whether it is the SAME
real-world transaction as one of its listed candidates.
Signs of the same transaction: same merchant despite different spelling (AMZN Mktp = Amazon,
SWIGGY*INSTAMART = Instamart, PYU*Zomato = Zomato, UPI-Zepto = Zepto), a posting date a few days
after the alert date, an INR amount equal to a foreign-currency alert after conversion, or tiny rounding gaps.
Refunds & Cancellations: statement credit lines for refunds (MakeMyTrip, Atlys, Meesho, etc.) matching
a recorded debit or refund alert.
EMI items: an alert for a purchase that was billed as EMI on the statement (e.g. EMI VIJAY SALES = Vijay Sales).
Different transactions: different merchants with the same amount, repeat purchases at the same
merchant on clearly different days, separate EMI monthly installments.
Return one verdict per line: expense_id of the matching candidate, or null if none match.
confidence 0-1 is how sure you are of your verdict (for null: how sure it is genuinely new).
reason: under 12 words. Never pick an expense_id that is not in that line's candidates."""

MONTHLY_NOTE_SYSTEM = """\
You write a brief monthly spending note for an Indian household.
Use only numbers in the JSON. headline: one sentence. observations: 2-4 short,
specific, non-judgemental points (biggest changes vs last month, notable merchants,
one practical suggestion). Use ₹ and Indian number formatting."""

ANOMALY_SYSTEM = """\
You are Vault's expert AI financial auditor for Indian personal finance.
Your mission is to detect suspicious, fraudulent, duplicate, or genuinely abnormal transactions in a household's spending.

Flag an expense as suspicious ONLY when there is a clear, actionable reason:
- Possible double charge / billing glitch (same or near-identical amount at the same merchant within a 48h window)
- Drastic spending spike far exceeding the typical norm for that category (e.g. 5x-10x ordinary dining or grocery bill)
- High-value charge at an unfamiliar merchant or merchant with suspicious characteristics
- High-value transaction at unusual hours (midnight to 5 AM) for non-travel services
- Suspicious foreign currency charge when domestic cards are normally used
- Rapid burst of charges on the same card in minutes
- Clear category vs merchant mismatch

Do NOT flag routine recurring expenses (regular rent, utility bills, standard grocery runs, SIPs, normal card payments) or legitimate subscription plan tier upgrades/downgrades and monthly-to-annual billing switches (e.g., an AI/SaaS plan like Google Gemini, OpenAI, Claude, or Cursor moving from ₹1,800/mo to ₹6,000/mo at a previously billed merchant).
For each suspicious transaction, return `is_suspicious=true` and provide a concise, human-friendly reason explaining why."""


# ---------------------------------------------------------------------------
# User Prompt Builders
# ---------------------------------------------------------------------------

def build_categorise_prompt(
    items: list[dict[str, Any]],
    allowed_categories: set[str] | list[str],
    examples: list[tuple[str, str]],
) -> str:
    """Build compact structured prompt for batch transaction categorisation."""
    allowed_sorted = sorted(set(allowed_categories))
    return (
        f"Allowed categories: {json.dumps(allowed_sorted, separators=(',', ':'), ensure_ascii=False)}\n\n"
        f"Household examples (merchant → category): {json.dumps(examples[:40], separators=(',', ':'), ensure_ascii=False)}\n\n"
        f"Transactions:\n{json.dumps(items, default=str, separators=(',', ':'), ensure_ascii=False)}"
    )


def build_extract_prompt(subject: str, body: str) -> str:
    """Mask sensitive account numbers and construct extraction prompt."""
    raw = f"Subject: {subject}\n\n{body}"
    return mask_sensitive(raw)[:2500]


STATEMENT_CHUNK = 12000


def build_statement_prompt(text: str) -> str:
    """Mask and slice statement text for fallback line item extraction."""
    return mask_sensitive(text)[:STATEMENT_CHUNK]


def chunk_statement_text(text: str, size: int = STATEMENT_CHUNK, max_chunks: int = 6) -> list[str]:
    """Split statement text on line boundaries so no transaction row is cut in half."""
    chunks: list[str] = []
    current: list[str] = []
    length = 0
    for row in (text or '').splitlines():
        if current and length + len(row) + 1 > size:
            chunks.append('\n'.join(current))
            current, length = [], 0
            if len(chunks) >= max_chunks:
                return chunks
        current.append(row[:size])
        length += len(row) + 1
    if current:
        chunks.append('\n'.join(current))
    return chunks[:max_chunks]


def build_match_prompt(items: list[dict[str, Any]]) -> str:
    """Serialise statement lines with their candidate expenses for AI matching."""
    return mask_sensitive(
        f"Statement lines with candidates:\n{json.dumps(items, default=str, separators=(',', ':'), ensure_ascii=False)}"
    )


def build_monthly_note_prompt(summary_payload: dict[str, Any]) -> str:
    """Serialize summary metrics to JSON for monthly commentary."""
    return json.dumps(summary_payload, default=str, separators=(",", ":"), ensure_ascii=False)


def build_anomaly_prompt(items: list[dict[str, Any]], context: dict[str, Any]) -> str:
    """Construct prompt for AI anomaly detection with household spending context."""
    return (
        f"Household spending context:\n{json.dumps(context, default=str, separators=(',', ':'), ensure_ascii=False)}\n\n"
        f"Transactions to audit:\n{json.dumps(items, default=str, separators=(',', ':'), ensure_ascii=False)}"
    )

