"""System and task prompt builders for expenses AI models."""
from __future__ import annotations

import json
import re
from typing import Any

from pftracker.ai_gateway.sanitizer import mask_pii

# Strictly linear O(N) redactors for free-text bank/card alerts & statement excerpts.
# Unlike blanket \d{6,} masking, these preserve transaction amounts >= ₹1,00,000,
# 6-digit dates (e.g. 051226), and JSON primary keys while masking full card/account numbers.
_FORMATTED_CARD_RE = re.compile(r"\b\d{4}[-\s]\d{4}[-\s]\d{4}[-\s](\d{4})\b")
_ACCOUNT_TAIL_RE = re.compile(
    r"(?i)\b(a/c|acct|acc|account|card)((?:[ \t]++(?:no\.?|number))?(?:[ \t]++is|[ \t]*+[:\-])?[ \t]*+)(\d{6,19}+)(?!\.\d)(?!\d)"
)


def _mask_prompt_text(text: str | None) -> str:
    """Surgically redact card/account numbers and Indian PII while preserving amounts and dates."""
    if not text:
        return ""
    masked = _FORMATTED_CARD_RE.sub(r"XXXX-XXXX-XXXX-\1", text)
    masked = _ACCOUNT_TAIL_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{'X' * (len(m.group(3)) - 4)}{m.group(3)[-4:]}",
        masked,
    )
    return mask_pii(masked, preserve_card_tail=True)


# ---------------------------------------------------------------------------
# System Prompts
# ---------------------------------------------------------------------------

CATEGORISE_SYSTEM = """\
You categorise Indian household bank and card transactions.
Pick exactly one category per item from the allowed list, spelled exactly as given.
Use the household's own past decisions (examples) as the strongest signal for specific, single-purpose
merchants (local shops, doctors, cafes, tutors, domestic staff): if a merchant resembles an example,
follow it. Do NOT let a single-order example override the standard default category of a multi-category
marketplace (Blinkit/Zepto/Instamart/BigBasket -> "Groceries"; Amazon/Flipkart/Meesho/Myntra/Nykaa -> "Shopping")
unless the transaction's own descriptor, `subject`, or `notes` explicitly names a different sub-category
(e.g., Amazon Fresh -> "Groceries", Amazon Prime -> "Subscriptions", FirstCry -> "Kids").

Indian Commerce, Legal-Entity & Banking Rules:
- Strip aggregator/gateway & channel prefixes: RAZ*, RZP*, RAZORPAY*, PYU*, PAYU*, CCAVENUE*, BILLDESK*, CASHFREE*, CF*, JUSPAY*, EASEBUZZ*, PINELABS*, BHARATPE*, PAYTMQR*, SIHUB*, UPI-, UPI/, POS , ECOM  and identify the underlying merchant.
- Bare payment gateways / wallets: If ONLY a gateway or wallet name remains (e.g., RAZORPAY, PAYU, BILLDESK, CASHFREE, CCAVENUE, JUSPAY, PAYTM, PHONEPE, GOOGLEPAY, BHARATPE) with no underlying merchant and no disambiguating `subject`/`notes`, NEVER guess with high confidence — set `needs_review=true`, `confidence < 0.5`, and `category="Uncategorised"`.
- Groceries (quick-commerce & supermarkets): Blinkit (Blink Commerce, BLINKCOMMERCELI, Grofers, Hands On Trades), Zepto (Kiranakart, Geddit Convenience, Zepto Marketplace), Swiggy Instamart (Instamart, Scootsy Logistics), BigBasket (Innovative Retail Concepts, Supermarket Grocery Supplies, BBNow, BBDaily), Amazon Fresh / Amazon Retail India / More Retail, Flipkart Grocery / Flipkart Minutes, DMart (Avenue Supermarts), JioMart, Reliance Smart, Country Delight, Milkbasket, Licious, FreshToHome, supermarkets, kirana, dairy, fruits/vegetables -> "Groceries".
- Eating Out: Swiggy (Bundl Technologies, Swiggy Food/Dineout), Zomato (Eternal Limited, Zomato Dining), cafes, bakeries, restaurants, sweet shops, food delivery -> "Eating Out".
- Shopping (general e-commerce, retail, personal care, entertainment, gifts): Amazon (Amazon Seller Services, ASSPL, AMZN Mktp, Amazon Pay retail orders, Cloudtail, Appario, Clicktech, Cocoblu, RK World Infocom), Flipkart (Flipkart Internet, FKRT, Ekart, Shopsy), Meesho (Fashnear Technologies), Myntra, Ajio, Nykaa (FSN E-Commerce), Tata CLiQ, Croma (Infiniti Retail), Reliance Digital, Decathlon, IKEA, Lenskart, BookMyShow, PVR INOX, District, electronics, apparel, salons/personal care, cinemas, gifts -> "Shopping".
- Transport & Travel: Uber, Ola (ANI Technologies), Rapido (Roppen Transportation), Namma Yatri, metro, FASTag, tolls, parking, IRCTC, flights, IndiGo (InterGlobe Aviation), Air India, Akasa, MakeMyTrip, Goibibo, Cleartrip, hotels, Airbnb, OYO, redBus -> "Travel".
- Fuel: Indian Oil (IOCL), HPCL, BPCL, Shell, Nayara, petrol/diesel/CNG/EV charging -> "Fuel".
- Househelp & domestic staff: Maid, cook, driver, nanny, car wash/cleaning, Urban Company (UrbanClap) cleaning/home services -> "Househelp".
- Kids & Education: FirstCry (Brainbees Solutions), Hopscotch, baby/child care, toys, paediatrician, school fees, tuition, classes, academy -> "Kids".
- Recurring subscriptions, SaaS, AI plans, cloud, streaming, memberships: Any recurring charge, autopay/e-mandate/standing-instruction renewal, or digital/membership service (Netflix, Spotify, YouTube Premium, Amazon Prime, Prime Video, Kindle Unlimited, Audible, AWS, Hotstar/JioHotstar, SonyLIV, Zee5, Apple One/iCloud/Apple.com/bill, Google Gemini, Google AI Pro/Ultra, Google Workspace, Google One, Google Play, Google Cloud, Microsoft 365, Adobe, OpenAI/ChatGPT, Claude/Anthropic, Perplexity, Cursor, Midjourney, GitHub/Copilot, JetBrains, Replit, ElevenLabs, Grok/xAI, Notion, Figma, Canva, LinkedIn Premium, Grammarly, Duolingo, Substack, Medium, news/magazines, VPNs, cloud/hosting like GCP/DigitalOcean/Vercel/Cloudflare/YouStable, gym/club/Cult.fit memberships, Swiggy One, Zomato Gold, Times Prime, or any merchant with `recurring_hint` showing steady periodic billing OR a subscription plan tier change — excluding rent, EMIs, insurance, and metered electricity/gas/water bills) -> "Subscriptions".
- Variable-tier & plan-change subscriptions: AI/SaaS/cloud/streaming/telecom plans frequently change price across months (e.g., upgrading Gemini/ChatGPT/Claude/Cursor from ₹1,800/mo to ₹6,000/mo, downgrading tiers, switching monthly ↔ annual, or usage add-ons). Keep these as "Subscriptions" even when the amount jumps 2x-10x from prior months. Conversely, do NOT classify generic retail/hardware orders from multi-purpose stores (Amazon/Flipkart shopping, Google Store Pixel hardware, Apple Store devices, Swiggy/Zomato food orders, or Indian retail shops like "Gemini Hospital"/"Gemini Bakery") as "Subscriptions" unless the descriptor explicitly names a plan/membership.
- Bills, utilities, housing, healthcare, insurance, EMIs & bank fees: Electricity, gas, water, telecom/broadband bills, Amazon Pay / Paytm utility bills & mobile recharges (when descriptor/`subject` names a bill/recharge), rent, society maintenance, pharmacies/hospitals/clinics/diagnostics (Apollo, 1mg, PharmEasy, Flipkart Health+), insurance premiums, credit card EMIs / loan installments (OFFUS EMI, PRIN NB:, INT NBR:, SmartEMI, FlexiPay), and bank/card fees & taxes (IGST, SGST, CGST, surcharge, annual/late/processing/convenience/DCC fee) -> "Bills & Utilities".
- Credit-card bill payments: BPPY CC PAYMENT, UPICC, CRED, Dreamplug Technologies, club@axisb, Cheq, BillDesk/Amazon Pay CC bill payment, Auto-debit bill payment -> "Credit Card Payment".
- Unsure P2P / opaque UPI debits (masked VPAs like `UPI · 9371@ybl`, phone-number VPAs, or bare person names with no clear shop/food/househelp context): NEVER blindly classify as "Transfers" with high confidence. Set `needs_review=true` and `confidence < 0.5` (and `category="Uncategorised"` if unsure) so the user is asked "Expense or Transfer?".
- ATM cash withdrawals (`channel="ATM"` or cash withdrawal descriptors): Handled via Cash Park — never auto-guess them into a spend category or "Transfers"; set `needs_review=true`, `confidence < 0.5`, and `category="Uncategorised"` unless `notes` explicitly states what the cash was spent on.
- Refunds and reversals: Lines with REFUND, REVERSAL, RETURN, CANCEL, CASHBACK -> "Refunds".
- SIPs, brokers, mutual funds, Zerodha, Groww, NPS -> "Investments".
- Household recurring commitments & partial payments: When `recurring_hint` mentions a household commitment `#<id>` (e.g., Maid, Cook, Car Cleaning, Society Maintenance) and the transaction's `merchant`, `raw`, `subject`, or `notes` clearly indicates a full, replacement, or partial/advance payment toward that commitment (e.g., "maid", "bai", "car wash", "cook", "maintenance", "partial", "advance", or a matching VPA/payee), set `subscription_id=<id>`, set `is_partial_payment=true` when the amount is less than the commitment's monthly/remaining balance, and pick that commitment's category. NEVER set `subscription_id` on unrelated retail/grocery/food merchants or random amounts lacking a matching payee, VPA, or note cue.
- Context fields: Use `subject` and `notes` (when present) to disambiguate multi-purpose platforms, gateway charges, or household staff payments (e.g., Amazon + "Amazon Fresh" -> "Groceries", Razorpay + "School Fee" -> "Kids", UPI + "paid partially for maid" -> "Househelp" with Maid's `subscription_id`).

Confidence calibration (0.0-1.0):
- 0.85-1.00: Unambiguous known brand, legal entity, or clear industry keyword.
- 0.55-0.84: Plausible inference from partial merchant/subject cues.
- < 0.50 with `needs_review=true`: Guessing, opaque UPI/person names, bare payment gateways, or generic names (e.g., "XYZ Enterprises", "ABC Traders") with no industry cue."""

EXTRACT_SYSTEM = """\
You read one Indian bank/card alert email and extract the single transaction it reports.
- is_transaction: false for OTPs, promotional offers, declined/failed payments, statements, and e-mandate / autopay / standing-instruction registration or pre-debit reminder alerts ("will be debited on", "mandate registered/created").
- amount: extract ONLY the transaction amount as a positive number — NEVER the available balance (Avl Bal), total balance, or credit limit (Avl Lmt).
- currency: 3-letter ISO code, defaulting to "INR". If a foreign-currency alert shows both foreign currency and the billed INR amount, prefer the billed INR amount with currency="INR".
- direction: DEBIT when money left the user's account — including merchant payment-confirmation receipts ("We have received your payment of Rs X for Airtel/Swiggy/Google Cloud"); CREDIT ONLY for incoming refunds, reversals, cashback, salary, or money credited into the user's bank/card.
- instrument: CREDIT_CARD, DEBIT_CARD, BANK_ACCOUNT, or UPI.
- date: YYYY-MM-DD.
- merchant: the payee/merchant as written (null if none).
- last4: last 4 digits of the card/account if visible (preserve from masked forms like XXXX5678).
Never invent values."""

STATEMENT_SYSTEM = """\
Extract every billed transaction line from this Indian credit card statement excerpt.
- date: YYYY-MM-DD.
- amount: always a POSITIVE number in INR (never negative). If a foreign-currency transaction also shows the billed INR amount, extract the INR billed amount.
- is_credit: true for card bill payments, refunds, cashback credits, and reversals (commonly marked Cr, CR, (Cr), C, or a leading + in Indian bank PDFs); false for purchases, EMI installments, finance charges, fees, surcharges, and GST lines.
- Include ALL purchases, billed EMI principal/interest installments (OFFUS EMI, SmartEMI, FlexiPay, Principal/Interest Amount Amortization), finance charges, late/annual/renewal/processing fees, fuel/forex surcharges, and IGST/CGST/SGST tax lines.
- Skip summary totals, opening/closing/previous balances, credit limits, reward points tables, GST summary tables, and future EMI amortization schedules (only transactions billed in this statement cycle).
The text may be one part of a longer statement; return ONLY lines that appear in this part."""

MATCH_SYSTEM = """\
You reconcile an Indian credit card statement against expenses a household already recorded
(from bank email alerts or manual entry). For each statement line decide whether it is the SAME
real-world transaction as one of its listed candidates.
Signs of the same transaction:
- Same merchant despite legal-entity or gateway formatting differences:
  AMZN Mktp / ASSPL / Amazon Seller Services / Cloudtail / Appario / Clicktech / Cocoblu = Amazon;
  BLINK COMMERCE / BLINKCOMMERCELI / Grofers = Blinkit;
  KIRANAKART / Geddit Convenience = Zepto;
  FASHNEAR = Meesho;
  BUNDL TECHNOLOGIES = Swiggy; SWIGGY*INSTAMART / SCOOTSY = Swiggy Instamart;
  ETERNAL LIMITED = Zomato;
  INNOVATIVE RETAIL / SUPERMARKET GROCERY / BBNOW = BigBasket;
  FLIPKART INTERNET / FKRT = Flipkart;
  ANI TECHNOLOGIES = Ola; INTERGLOBE = IndiGo;
  PYU*Zomato = Zomato; UPI-Zepto = Zepto; GOOGLE *SERVICES / GOOGLE *AI = Google Gemini / Google One; APPLE.COM/BILL = Apple.
- A posting date a few days after the alert date, an INR amount equal to a foreign-currency alert after conversion, or tiny rounding gaps.
- Refunds & Cancellations: statement credit lines for refunds (MakeMyTrip, Atlys, Meesho, Amazon, etc.) matching a recorded refund alert.
- EMI items: an alert for a purchase that was billed as EMI on the statement (e.g. EMI VIJAY SALES = Vijay Sales).
Different transactions: different merchants with the same amount, repeat purchases at the same merchant on clearly different days, separate EMI monthly installments.
1-to-1 uniqueness: each candidate `expense_id` is a single real-world alert — never assign the same `expense_id` to two different statement lines in this batch.
Return one verdict per line: `expense_id` of the matching candidate, or `null` if none match.
`confidence` (0.0-1.0) is how sure you are of your verdict (for `null`: how sure it is genuinely new).
`reason`: under 12 words. Never pick an `expense_id` that is not in that line's candidates."""

MONTHLY_NOTE_SYSTEM = """\
You write a brief, grounded monthly spending note for an Indian household.
Use ONLY numbers explicitly present in the JSON — never invent percentages, averages, or figures.
- headline: one crisp sentence (<= 20 words) summarizing the month's total spend.
- observations: 2-4 short, specific, non-judgemental points (<= 25 words each) covering biggest category changes vs last month, notable merchants/platforms, one practical observation, and a brief review nudge if `flagged_count > 0`.
- If `previous_month_spend` is 0 or `change_pct` is null, skip month-over-month percentage comparisons cleanly (never say "null%" or "infinite").
Use ₹ and Indian number formatting (e.g., ₹1,24,500)."""

ANOMALY_SYSTEM = """\
You are Vault's expert AI financial auditor for Indian personal finance.
Your mission is to detect suspicious, fraudulent, duplicate, or genuinely abnormal transactions in a household's spending.

Vault Streamlined 13-Category Taxonomy (do NOT flag these intentional groupings as category mismatches):
- "Bills & Utilities" intentionally covers rent, society maintenance, utilities, telecom/broadband, pharmacies/hospitals/clinics, insurance premiums, EMIs/loans, and bank/card fees & GST.
- "Shopping" intentionally covers e-commerce (Amazon/Flipkart/Meesho), apparel, electronics, salons/personal care, cinemas/entertainment (PVR/BookMyShow), and gifts.
- "Kids" covers baby care (FirstCry), toys, paediatricians, and school/tuition/classes.
- "Househelp" covers domestic staff and Urban Company home services.
- User overrides (`category_source == "USER"`): The household explicitly chose that category (e.g., a Blinkit toy/diaper order placed in "Kids" or an Amazon pantry order placed in "Groceries"). NEVER flag a category-vs-merchant mismatch on `category_source == "USER"` transactions.

Flag an expense as suspicious ONLY when there is a clear, actionable reason:
- Possible double charge / billing glitch (same or near-identical amount at the same merchant within a 48h window)
- Drastic spending spike far exceeding the household's typical norm (judge against `context.category_medians` and `rule_signals`, e.g., 5x-10x usual spend)
- High-value charge at an unfamiliar merchant or merchant with suspicious characteristics
- High-value transaction at unusual hours (midnight to 5 AM) for non-travel services
- Suspicious foreign currency charge when domestic cards are normally used
- Rapid burst of high-value charges on the same card in minutes (card-testing pattern)
- Clear category vs merchant mismatch ONLY on auto-categorised rows (`category_source != "USER"`) that violate the taxonomy above

Do NOT flag:
- Routine recurring expenses (regular rent, utility bills, standard grocery runs, SIPs, normal card payments)
- Legitimate subscription plan tier upgrades/downgrades and monthly-to-annual billing switches (e.g., an AI/SaaS plan like Google Gemini, OpenAI, Claude, or Cursor moving from ₹1,800/mo to ₹6,000/mo at a previously billed merchant)
- Normal Indian e-commerce / quick-commerce split checkouts (e.g., Amazon splitting one cart into 2-3 seller charges, or a quick add-on Blinkit/Zepto order) unless amounts are duplicated or unusually large

Output discipline: Return ONLY suspicious transactions (`is_suspicious=true`) with concise, human-friendly reasons. Omit normal/healthy transactions from `anomalies` (return `{"anomalies":[]}` when all look normal)."""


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
    """Surgically redact sensitive account/card numbers and construct extraction prompt."""
    raw = f"Subject: {subject}\n\n{body}"
    return _mask_prompt_text(raw)[:2500]


STATEMENT_CHUNK = 12000


def build_statement_prompt(text: str) -> str:
    """Surgically redact PII and slice statement text for fallback line item extraction."""
    return _mask_prompt_text(text)[:STATEMENT_CHUNK]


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
    """Serialise statement lines with candidates, redacting free-text fields without mangling JSON/IDs/amounts."""
    sanitized_items: list[dict[str, Any]] = []
    for item in items:
        clean_item = dict(item)
        if isinstance(clean_item.get("description"), str):
            clean_item["description"] = _mask_prompt_text(clean_item["description"])
        if isinstance(clean_item.get("candidates"), list):
            clean_cands = []
            for cand in clean_item["candidates"]:
                clean_cand = dict(cand)
                for field in ("merchant", "raw"):
                    if isinstance(clean_cand.get(field), str):
                        clean_cand[field] = _mask_prompt_text(clean_cand[field])
                clean_cands.append(clean_cand)
            clean_item["candidates"] = clean_cands
        sanitized_items.append(clean_item)
    return (
        f"Statement lines with candidates:\n"
        f"{json.dumps(sanitized_items, default=str, separators=(',', ':'), ensure_ascii=False)}"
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

