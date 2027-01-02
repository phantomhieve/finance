"""Parse Indian bank and card alert emails into structured transactions and statement summaries.

Deterministic regex engine first (fast, private, zero-cost); callers may fall back to the AI extractor
in ``expenses.ai`` when an email looks transactional but deterministic patterns cannot parse it.
"""
from __future__ import annotations

import datetime
import html
from html.parser import HTMLParser
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from django.utils import timezone

# ---------------------------------------------------------------------------
# Text helpers & HTML Cleaning
# ---------------------------------------------------------------------------

_DROP_HTML_TAGS = frozenset({'script', 'style', 'head'})
_BREAK_HTML_TAGS = frozenset({'br', 'p', 'div', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'})
_CELL_HTML_TAGS = frozenset({'td', 'th'})


class _EmailHTMLToTextParser(HTMLParser):
    """Linear-time O(N) HTML-to-text extractor immune to regex backtracking ReDoS."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _DROP_HTML_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0:
            if t == 'br':
                self._chunks.append('\n')
            else:
                self._chunks.append(' ')

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            self._chunks.append(' ')
        elif self._skip_depth == 0:
            if t in _BREAK_HTML_TAGS:
                self._chunks.append('\n')
            elif t in _CELL_HTML_TAGS:
                self._chunks.append(' ')
            else:
                self._chunks.append(' ')

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        return ''.join(self._chunks)


def html_to_text(markup: str | None) -> str:
    """Convert raw HTML email content into clean plaintext preserving linebreaks and table cells."""
    if not markup:
        return ''
    parser = _EmailHTMLToTextParser()
    parser.feed(markup)
    parser.close()
    text = html.unescape(parser.get_text()).replace('\xa0', ' ').replace('\u200b', '')
    return clean_text(text)


def clean_text(text: str | None) -> str:
    """Normalize multi-spaces within lines and strip empty line runs."""
    lines = [re.sub(r'[ \t\r\f\v]+', ' ', ln).strip() for ln in (text or '').splitlines()]
    return '\n'.join(ln for ln in lines if ln)


def mask_sensitive(text: str | None) -> str:
    """Mask long digit runs (account / card / reference numbers) before sending text to an LLM."""
    if not text:
        return ''
    # Mask card numbers formatted with dashes or spaces: 1234-5678-9012-3456
    masked = re.sub(
        r'\b\d{4}[-\s]\d{4}[-\s]\d{4}[-\s](\d{4})\b',
        lambda m: 'XXXX-XXXX-XXXX-' + m.group(1),
        text,
    )
    # Mask contiguous digit runs >= 6 digits, preserving last 4
    return re.sub(
        r'\d{6,}',
        lambda m: 'X' * (len(m.group()) - 4) + m.group()[-4:],
        masked,
    )


def to_decimal(raw: object) -> Decimal | None:
    """Safely convert currency string or number to Decimal without float imprecision."""
    if raw is None:
        return None
    try:
        clean = re.sub(r'[^\d.-]', '', str(raw).strip())
        return Decimal(clean) if clean else None
    except (InvalidOperation, ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Institutions
# ---------------------------------------------------------------------------

# (substring of sender address or body, display name). Order matters: more specific first.
_INSTITUTIONS: list[tuple[str, str]] = [
    ('sbicard', 'SBI Card'),
    ('onlinesbi', 'SBI'),
    ('sbi.co.in', 'SBI'),
    ('hdfcbank', 'HDFC Bank'),
    ('hdfc bank', 'HDFC Bank'),
    ('icicibank', 'ICICI Bank'),
    ('icici bank', 'ICICI Bank'),
    ('axisbank', 'Axis Bank'),
    ('axis.bank', 'Axis Bank'),
    ('axis bank', 'Axis Bank'),
    ('kotak', 'Kotak Bank'),
    ('americanexpress', 'American Express'),
    ('american express', 'American Express'),
    ('aexp', 'American Express'),
    ('amex', 'American Express'),
    ('yesbank', 'Yes Bank'),
    ('yes bank', 'Yes Bank'),
    ('indusind', 'IndusInd Bank'),
    ('idfcfirst', 'IDFC First Bank'),
    ('idfc first', 'IDFC First Bank'),
    ('aubank', 'AU Bank'),
    ('federalbank', 'Federal Bank'),
    ('federal.bank.in', 'Federal Bank'),
    ('federal bank', 'Federal Bank'),
    ('suryodaybank', 'Suryoday Bank'),
    ('suryoday bank', 'Suryoday Bank'),
    ('rblbank', 'RBL Bank'),
    ('hsbc', 'HSBC'),
    ('sc.com', 'Standard Chartered'),
    ('standard chartered', 'Standard Chartered'),
    ('bobcard', 'BOB Card'),
    ('bankofbaroda', 'Bank of Baroda'),
    ('pnb', 'PNB'),
    ('canarabank', 'Canara Bank'),
    ('unionbank', 'Union Bank'),
    ('onecard', 'OneCard'),
    ('slice', 'Slice'),
    ('paytm', 'Paytm'),
    ('amazonpay', 'Amazon Pay'),
    ('jupiter', 'Jupiter'),
    ('fi.money', 'Fi'),
    ('cred.club', 'CRED'),
    ('cred club', 'CRED'),
    ('cred pay', 'CRED'),
    ('tataneu', 'Tata Neu'),
    ('postpe', 'PostPe'),
    ('navi', 'Navi'),
    ('airtel payments bank', 'Airtel Payments Bank'),
    ('airtel bank', 'Airtel Payments Bank'),
]


def detect_institution(sender: str | None, body: str | None) -> str:
    """Identify the bank, credit card issuer, or payment app from sender or body text."""
    sender_l = (sender or '').lower()
    for needle, name in _INSTITUTIONS:
        if needle in sender_l:
            return name
    body_l = (body or '').lower()[:700]
    for needle, name in _INSTITUTIONS:
        if ' ' in needle and needle in body_l:
            return name
    for needle, name in _INSTITUTIONS:
        if needle in body_l[:300]:
            return name
    return ''


# ---------------------------------------------------------------------------
# Classification & Amount Extraction
# ---------------------------------------------------------------------------

# Standard Indian currency prefix followed by amount (strictly linear O(N) via possessive quantifiers)
_AMOUNT_NUM = r'(?:[0-9]{1,3}(?:,[0-9]{2,3})++|[0-9]++)(?:\.[0-9]{1,2})?'
_AMOUNT_CORE = r'(?:INR\.?|Rs\.?|₹|INR[ \t]*+[:\-]|Rs[ \t]*+[:\-])\s*+(' + _AMOUNT_NUM + r')'
_AMOUNT_RE = re.compile(_AMOUNT_CORE, re.I)

# Transaction-linked amount search: binds directly to debit/credit verbs to avoid available balance
# (strictly linear O(N) via possessive quantifiers; requires currency prefix after bare withdrawal / used for)
_TXN_AMOUNT_RE = re.compile(
    r'\b(?:'
    r'(?:debited(?:\s++(?:by|with|for))?'
    r'|spent|charged|withdrawn(?:\s++(?:of|for))?|deducted|paid'
    r'|credited(?:\s++(?:with|by))?'
    r'|received|refunded'
    r'|(?:payment|txn|transaction|purchase|withdrawal)\s++of'
    r'|amount\s*+[:\-])'
    r'(?:\s*+(?:INR\.?|Rs\.?|₹))?'
    r'|(?:(?:payment|txn|transaction|purchase|withdrawal)\s++for|withdrawal(?:\s*+[:\-])?|used\s++for)\s*+(?:INR\.?|Rs\.?|₹)'
    r')\s*+(' + _AMOUNT_NUM + r')',
    re.I,
)

# Currency suffix fallback (e.g. "1,500.00 INR" or "1500/-")
_AMOUNT_SUFFIX_RE = re.compile(
    r'(?<![0-9,])(' + _AMOUNT_NUM + r')\s*+(?:INR\b|Rs\.(?!\w)|Rs\b|/-)',
    re.I,
)

_FOREIGN_AMOUNT_RE = re.compile(
    r'\b(USD|EUR|GBP|AED|SGD|AUD|CAD|JPY|CHF|THB)\s*+(' + _AMOUNT_NUM + r')',
    re.I,
)

_DEBIT_WORDS = re.compile(
    r'\b(debited|spent|used\s++for|been\s++used|for\s++using|withdrawn'
    r'|(?:atm|cash)\s++withdrawal|withdrawal\s++(?:of|for|from)'
    r'|deducted|charged|paid|payment\s++made|sent\s++to|transfer(?:red)?\s++to'
    r'|purchase|transaction\s++of|txn\s++of)\b',
    re.I,
)

# High-confidence explicit debit phrases
_DEBIT_EXPLICIT_RE = re.compile(
    r'\b(debited\s++(?:from|with|for)|debited\s++to\s++your\s++account|spent\s++(?:at|on|for)'
    r'|charged\s++to|paid\s++to|transferred\s++to|withdrawn\s++from'
    r'|(?:atm|cash)\s++withdrawal|withdrawal\s++(?:of|for|from))\b',
    re.I,
)

# Explicit credit phrases — notice loose "received" is restricted so order alerts don't flip to credit
_CREDIT_WORDS = re.compile(
    r'\b(credited|refund(?:ed)?|reversal|reversed|deposited|cashback|(?:amount|money|funds?)\s+(?:has\s+been\s+)?received|received\s+(?:INR|Rs\.?|₹)\s*[0-9]|received\s+from|salary\s+credited)\b',
    re.I,
)

# High-confidence explicit credit phrases
_CREDIT_EXPLICIT_RE = re.compile(
    r'\b(credited\s+to|refund\s+of|refunded\s+to|cashback\s+credited|deposited\s+in(?:to)?|received\s+from|(?:amount|money)\s+received\s+from)\b',
    re.I,
)

# Merchant purchase receipts (e.g. Swiggy order, Google Cloud invoice, Airtel bill payment receipt) -> DEBIT
_PAYMENT_RECEIPT_WORDS = re.compile(
    r'\b(?:we(?:\'?ve|\s+have)?\s+received\s+(?:your\s+)?payment'
    r'|payment\s+received'
    r'|payment\s+receipt'
    r'|receipt\s+for\s+(?:your\s+)?payment'
    r'|thank\s+you\s+for\s+(?:your\s+)?payment'
    r'|payment\s+was\s+successful'
    r'|payment\s+successful'
    r'|payment\s+confirmed)\b',
    re.I,
)

# Context-aware OTP / verification-code delivery detector (rejects real OTP messages without
# false-positiving on security footers like "Never share your OTP, URN, CVV..." or card alerts
# like "A charge just happened on your Credit Card without OTP" / "did not need OTP or PIN").
_OTP_DELIVERY_PAT = (
    r'(?:^|\n)[ \t]*+(?:otp|one[\s-]?time\s++password)(?:[ \t]*+[:\-]|[ \t]++(?:for|is|to|alert)\b|[ \t]*+(?:\n|$))'
    r'|\b(?:transaction|login|ecom|online|banking|card|upi)\s++otp\b'
    r'|\b(?:use|enter|this)\s++(?:otp|one[\s-]?time\s++password)\b'
    r'|\b(?:your|the)\s++(?:otp|one[\s-]?time\s++password)(?:\s*+\(otp\))?\s++(?:is|for|to)\b'
    r'|\b(?:otp|one[\s-]?time\s++password)(?:\s*+\(otp\))?(?:\s++(?:is|for|to)\b|\s*+[:\-]\s*+\d{4,8}\b)'
    r'|\b\d{4,8}\s++is\s++(?:your|the)\s++(?:otp|one[\s-]?time\s++password)\b'
    r'|\bverification\s++code\b'
    r'|\bdo\s++not\s++share\s++(?:this|the)\s++(?:otp|code)\b'
)

_NOISE = re.compile(
    r'(?:' + _OTP_DELIVERY_PAT
    + r'|\b(?:pre-?approved|limited\s++period|apply\s++now|avail\s++now|exclusive\s++offer|win\s++(?:up\s++to|a)'
    r'|will\s++be\s++debited|is\s++due\s++on|due\s++for\s++renewal|has\s++been\s++declined|was\s++declined'
    r'|transaction\s++(?:has\s++)?failed|could\s++not\s++be\s++processed|insufficient\s++(?:funds|balance)'
    r'|mandate\s++(?:has\s++been\s++)?(?:registered|created)|standing\s++instruction\s++registered'
    r'|autopay\s++(?:scheduled|registered|created)|payment\s++failed|unsuccessful)\b)',
    re.I,
)

_STATEMENT_SUBJECT = re.compile(r'\b(e-?statement|statement|(?:credit\s+)?card\s+bill|monthly\s+bill)\b', re.I)
_STATEMENT_BODY = re.compile(
    r'(total\s+(?:amount\s+)?dues?|min(?:imum)?\.?\s+(?:amount\s+)?dues?'
    r'|payment\s+due\s+date|statement\s+date|billing\s+(?:period|cycle))',
    re.I,
)
_CARD_PAYMENT = re.compile(
    r'(payment\s+(?:of\s+)?' + _AMOUNT_CORE + r'.{0,80}?(?:received|credited|successful|has\s+been\s+received)'
    r'.{0,80}?credit\s+card'
    r'|(?:received|credited).{0,40}?payment.{0,80}?credit\s+card'
    r'|credit\s+card.{0,80}?payment\s+(?:of\s+)?' + _AMOUNT_CORE + r'.{0,40}?(?:received|credited|successful))',
    re.I | re.S,
)


_NON_CARD_STMT_RE = re.compile(
    r'\b(savings\s+(?:bank\s+)?account|current\s+account|consolidated\s+statement|bank\s+account\s+statement'
    r'|e-?statement\s+of\s+(?:your\s+)?account|suryoday|demat|cas\s+statement|nsdl|cdsl|mutual\s+fund'
    r'|mobile\s+bill|postpaid\s+bill|broadband\s+bill|electricity\s+bill|gas\s+bill|water\s+bill)\b',
    re.I,
)
_CARD_ONLY_RE = re.compile(
    r'\b(credit\s*card|sbi\s*card|bob\s*card|onecard|regalia|infinia|millennia|rupay\s+credit'
    r'|total\s+(?:amount\s+)?dues?|min(?:imum)?\.?\s+(?:amount\s+)?dues?|credit\s+limit)\b',
    re.I,
)

# Utility / telecom recurring bill emails (e.g. ebill@airtel.com "Bill for your Airtel Mobile ... - December'26")
_UTILITY_BILLERS: list[tuple[re.Pattern, str]] = [
    (re.compile(r'airtel\s+black', re.I), 'Airtel Black'),
    (re.compile(r'airtel\s+(?:xstream|broadband|fiber|fibre)', re.I), 'Airtel Broadband'),
    (re.compile(r'airtel\s+(?:mobile|postpaid)|ebill@airtel\.com|\bairtel\b', re.I), 'Airtel'),
    (re.compile(r'jio\s*fiber|jiofiber', re.I), 'JioFiber'),
    (re.compile(r'\bjio\s+(?:postpaid|mobile|bill)\b|@jio\.com', re.I), 'Jio'),
    (re.compile(r'act\s*fibernet|actcorp', re.I), 'ACT Fibernet'),
    (re.compile(r'tata\s*play|tatasky', re.I), 'Tata Play'),
    (re.compile(r'\bvi\s+(?:postpaid|mobile|bill)\b|vodafone\s*idea|myvi\.in', re.I), 'Vi'),
    (re.compile(r'\bhathway\b', re.I), 'Hathway'),
    (re.compile(r'\bspectranet\b', re.I), 'Spectranet'),
    (re.compile(r'\bbescom\b', re.I), 'BESCOM'),
    (re.compile(r'tata\s+power', re.I), 'Tata Power'),
    (re.compile(r'adani\s+electricity', re.I), 'Adani Electricity'),
    (re.compile(r'mahanagar\s+gas', re.I), 'Mahanagar Gas'),
]
_UTILITY_BILL_SUBJECT_RE = re.compile(
    r'\b(?:bill\s+for\s+your|e-?bill|postpaid\s+bill|mobile\s+bill|broadband\s+bill'
    r'|fiber\s+bill|fibre\s+bill|electricity\s+bill|gas\s+bill|water\s+bill|dth\s+bill'
    r'|payment\s+receipt)\b',
    re.I,
)
_HARD_NOISE_RE = re.compile(
    r'(?:' + _OTP_DELIVERY_PAT
    + r'|\b(?:pre-?approved|limited\s++period|apply\s++now|avail\s++now|exclusive\s++offer|win\s++(?:up\s++to|a)'
    r'|has\s++been\s++declined|was\s++declined|transaction\s++(?:has\s++)?failed'
    r'|could\s++not\s++be\s++processed|insufficient\s++(?:funds|balance)|payment\s++failed|unsuccessful)\b)',
    re.I,
)


def detect_utility_biller(sender: str | None, subject: str | None) -> str:
    """Identify a known Indian telecom/utility biller from sender or subject."""
    combined = f'{sender or ""}\n{subject or ""}'
    for rx, label in _UTILITY_BILLERS:
        if rx.search(combined):
            return label
    return ''


def is_utility_bill_email(sender: str | None, subject: str | None, body: str | None) -> bool:
    """Return True for genuine recurring telecom/utility bill emails like ebill@airtel.com."""
    biller = detect_utility_biller(sender, subject)
    if not biller:
        return False
    subj = subject or ''
    sender_l = (sender or '').lower()
    if 'ebill@' in sender_l or _UTILITY_BILL_SUBJECT_RE.search(subj):
        return True
    return bool(re.search(r'\bbill\b', subj, re.I) and re.search(r'\bdue\s+(?:on|by|date)\b', body or '', re.I))


def classify(sender: str | None, subject: str | None, body: str | None) -> str:
    """Return one of TXN, STATEMENT, CARD_PAYMENT, IGNORED for an email."""
    text = f'{subject}\n{body}'
    noise_text = f'{subject or ""}\n{_strip_email_footer(body)}'
    if is_utility_bill_email(sender, subject, body):
        if _HARD_NOISE_RE.search(noise_text):
            return 'IGNORED'
        if _AMOUNT_RE.search(text) or _FOREIGN_AMOUNT_RE.search(text) or _AMOUNT_SUFFIX_RE.search(text):
            return 'TXN'
        return 'IGNORED'
    if _STATEMENT_SUBJECT.search(subject or '') and _STATEMENT_BODY.search(body or ''):
        if _NON_CARD_STMT_RE.search(text) and not _CARD_ONLY_RE.search(text):
            return 'IGNORED'
        if not _CARD_STATEMENT_WORDS.search(text):
            return 'IGNORED'
        return 'STATEMENT'
    if _CARD_PAYMENT.search(text):
        return 'CARD_PAYMENT'
    if not _AMOUNT_RE.search(text) and not _FOREIGN_AMOUNT_RE.search(text) and not _AMOUNT_SUFFIX_RE.search(text):
        return 'IGNORED'
    if _NOISE.search(noise_text):
        return 'IGNORED'
    if _PAYMENT_RECEIPT_WORDS.search(text) or _DEBIT_WORDS.search(text) or _CREDIT_WORDS.search(text):
        return 'TXN'
    return 'IGNORED'


_CARD_STATEMENT_WORDS = re.compile(
    r'credit\s*card|sbi\s*card|bob\s*card|onecard|regalia|infinia|millennia|rupay\s+credit'
    r'|card\s+(?:ending|no\.?|number|statement|bill)'
    r'|total\s+(?:amount\s+)?dues?|min(?:imum)?\.?\s+(?:amount\s+)?dues?|payment\s+due\s+date|credit\s+limit',
    re.I,
)


def looks_like_card_statement(subject: str | None, body: str | None, has_pdf: bool) -> bool:
    """A credit-card statement email whose totals live only in the attached PDF."""
    if is_utility_bill_email('', subject, body):
        return False
    full = f'{subject}\n{body}'
    if _NON_CARD_STMT_RE.search(full) and not _CARD_ONLY_RE.search(full):
        return False
    return bool(
        has_pdf
        and _STATEMENT_SUBJECT.search(subject or '')
        and _CARD_STATEMENT_WORDS.search(full)
    )


def _direction(text: str) -> str:
    """Determine DEBIT vs CREDIT. Bulletproofed against misleading 'received order' phrases."""
    # 1. Purchase/bill payment receipt ("we have received your payment of Rs 500 for Google Cloud") -> DEBIT
    if _PAYMENT_RECEIPT_WORDS.search(text):
        if not re.search(r'\b(refund\s+receipt|money\s+received\s+from|received\s+from)\b', text, re.I):
            return 'DEBIT'

    # 2. Explicit credit indicators (refund, cashback, credited to account, salary)
    has_explicit_credit = bool(_CREDIT_EXPLICIT_RE.search(text))
    # 3. Explicit debit indicators (debited from account, spent at, charged to)
    has_explicit_debit = bool(_DEBIT_EXPLICIT_RE.search(text))

    if has_explicit_debit and not has_explicit_credit:
        return 'DEBIT'
    if has_explicit_credit and not has_explicit_debit:
        return 'CREDIT'

    # 4. Proximity & priority fallback
    debit = _DEBIT_WORDS.search(text)
    credit = _CREDIT_WORDS.search(text)
    if debit and credit:
        return 'DEBIT' if debit.start() <= credit.start() else 'CREDIT'
    return 'CREDIT' if credit and not debit else 'DEBIT'


# ---------------------------------------------------------------------------
# Field Extractors (Dates, Times, Instruments, Accounts)
# ---------------------------------------------------------------------------

_MONTHS = {
    m: i for i, m in enumerate(
        ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'],
        start=1,
    )
}

_DATE_PATTERNS = [
    # 2025-10-05 or 2025/10/05
    (re.compile(r'\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b'), 'ymd'),
    # 05-10-2025, 05/10/25, 05.10.25
    (re.compile(r'\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b'), 'dmy'),
    # 05-Oct-25, 5th Oct 2025, 05Oct25, 5-OCT-2025, 5th October 2025
    (re.compile(r'\b(\d{1,2})(?:st|nd|rd|th)?[-\s]?([A-Za-z]{3})[a-z]*[-\s,]*(\d{2,4})\b', re.I), 'dMy'),
    # Oct 05, 2025 or October 5th, 2025
    (re.compile(r'\b([A-Za-z]{3})[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b', re.I), 'Mdy'),
]


def _year(y: str | int) -> int:
    val = int(y)
    return val + 2000 if val < 100 else val


def parse_date(text: str | None, reference: datetime.date | None = None) -> datetime.date | None:
    """Extract first plausible calendar date. With a reference date, rejects dates > 60 days away."""
    if not text:
        return None
    for rx, kind in _DATE_PATTERNS:
        for m in rx.finditer(text):
            try:
                if kind == 'ymd':
                    d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                elif kind == 'dmy':
                    d = datetime.date(_year(m.group(3)), int(m.group(2)), int(m.group(1)))
                elif kind == 'dMy':
                    mon = _MONTHS.get(m.group(2).lower()[:3])
                    if not mon:
                        continue
                    d = datetime.date(_year(m.group(3)), mon, int(m.group(1)))
                else:
                    mon = _MONTHS.get(m.group(1).lower()[:3])
                    if not mon:
                        continue
                    d = datetime.date(int(m.group(3)), mon, int(m.group(2)))
            except ValueError:
                continue
            if reference and abs((d - reference).days) > 60:
                continue
            return d
    return None


_TIME_RE = re.compile(r'\b([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?!:\d)(?:\s*+([AaPp][Mm]))?\b')


def parse_time(text: str | None) -> datetime.time | None:
    """Extract transaction time if present in the alert string."""
    m = _TIME_RE.search(text or '')
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    meridiem = (m.group(4) or '').lower()
    if meridiem == 'pm' and hour < 12:
        hour += 12
    elif meridiem == 'am' and hour == 12:
        hour = 0
    return datetime.time(hour, minute, int(m.group(3) or 0))


_LAST4_PATTERNS = [
    re.compile(r'ending\s++(?:with|in)?\s*+(?:[xX*•.]++\s?)?(\d{4})(?!\d)', re.I),
    re.compile(r'(?:(?<![xX*•])[xX*•]{2,}+|(?<!\.)\.{3,}+)[\s\-]*+(\d{4})(?!\d)'),
    re.compile(r'\b(?:a/c|ac|acct|account|card)\s*+(?:no\.?|number)?\s*+[:\-]?\s*+(?:\d[\d\s\-]{0,16}+)?[xX*•]{1,20}+[\s\-]{0,4}+(\d{4})(?!\d)', re.I),
    re.compile(r'\b(?:a/c|ac|acct|account|card)\s*+(?:no\.?|number)?\s*+[:\-]?\s*+[xX*•]{0,16}+\s?(\d{4})(?!\d)', re.I),
]

_MAX_LAST4_SCAN = 8000


def parse_last4(text: str | None) -> str:
    """Extract the last 4 digits of the card or bank account from alert text."""
    snippet = (text or '')[:_MAX_LAST4_SCAN]
    for rx in _LAST4_PATTERNS:
        m = rx.search(snippet)
        if m:
            return m.group(1)
    return ''


_CC_LIMIT_RE = re.compile(r'av(?:ai)?l(?:able|\.)?\s*(?:credit\s*)?l(?:imi)?t|avl\s*lmt', re.I)
_BANK_SOURCE_INSTRUMENT_RE = re.compile(
    r'(?:'
    r'\b(?:debited|deducted|withdrawn|transferred|paid)\s+from\s+(?:your\s+)?'
    r'(?:(?:hdfc|icici|sbi|axis|kotak|yes|indusind|idfc|au|federal|bob|pnb|canara|union)\s+)?'
    r'(?:bank\s+)?(?:savings\s+|current\s+|salary\s+)?(?:a/c|ac|acct|account)\b'
    r'|\b(?:credited|deposited)\s+(?:to|in|into)\s+(?:your\s+)?'
    r'(?:(?:hdfc|icici|sbi|axis|kotak|yes|indusind|idfc|au|federal|bob|pnb|canara|union)\s+)?'
    r'(?:bank\s+)?(?:savings\s+|current\s+|salary\s+)?(?:a/c|ac|acct|account)\b'
    r'|\byour\s+(?:(?:hdfc|icici|sbi|axis|kotak|yes|indusind|idfc|au|federal|bob|pnb|canara|union)\s+)?'
    r'(?:bank\s+)?(?:savings\s+|current\s+|salary\s+)?(?:a/c|ac|acct|account)\s+'
    r'(?:no\.?\s*)?[xX*•\d]{2,24}\s+(?:has\s+been\s+|is\s+)?(?:debited|credited)\b'
    r'|\b(?:savings|current|salary)\s+(?:bank\s+)?(?:a/c|ac|acct|account)\b'
    r')',
    re.I,
)


def parse_instrument(text: str | None) -> str:
    """Identify payment instrument: CREDIT_CARD, DEBIT_CARD, BANK_ACCOUNT, UPI, OTHER."""
    cleaned = _strip_email_footer(text) or (text or '')
    t = cleaned.lower()
    if _CC_LIMIT_RE.search(t):
        return 'CREDIT_CARD'
    if 'debit card' in t:
        return 'DEBIT_CARD'
    if _BANK_SOURCE_INSTRUMENT_RE.search(t):
        return 'BANK_ACCOUNT'
    if 'credit card' in t:
        return 'CREDIT_CARD'
    if re.search(r'\bcard\s*(?:ending|no\.?|number|account)\b', t):
        return 'CREDIT_CARD'
    if re.search(r'(\ba/c\b|\bac\b|\bacct\b|\baccount\b|\bsavings\b)', t):
        return 'BANK_ACCOUNT'
    if re.search(r'\b(upi|vpa|wallet)\b', t):
        return 'UPI'
    return 'OTHER'


_EMAIL_ADDR_RE = re.compile(
    r'(?<![a-z0-9._%+\-])[a-z0-9._%+\-]++@[a-z0-9\-]++(?:\.[a-z0-9\-]++)*\.[a-z]{2,}\b',
    re.I,
)

# Standalone boilerplate sentences/clauses that may appear anywhere (including headers or footers).
_BOILERPLATE_CLAUSE_RE = re.compile(
    r'(?:^|\n|\.[ \t]*+|![ \t]*+)(?:'
    r'please\s++note\s*+[:\-]?\s*+this\s++e-?mail\s++was\s++sent\s++from\b[^\n.]*+\.?'
    r'|this\s++(?:e-?mail|message)\s++(?:was\s++sent\s++from|is\s++(?:an?\s++)?(?:auto|system)[\s-]?generated)\b[^\n.]*+\.?'
    r'|this\s++is\s++(?:an?\s++)?(?:auto|system)[\s-]?generated\b[^\n.]*+\.?'
    r'|please\s++do\s++not\s++reply\b[^\n.]*+\.?'
    r'|do\s++not\s++reply\s++to\s++this\b[^\n.]*+\.?'
    r'|we\s++are\s++committed\s++to\s++protecting\b[^\n.]*+\.?'
    r'|keep\s++your\s++account\s++safe\b[^\n.]*+\.?'
    r'|(?:never|please\s++do\s++not|do\s++not|don\'?t)\s++share\s++your\s++(?:otp|urn|cvv|pin|password)\b[^\n.]*+\.?'
    r')',
    re.I,
)

# Trailing footer/disclaimer starters: cut everything from here onward once past opening text.
_EMAIL_FOOTER_CUT_RE = re.compile(
    r'(?:^|\n|\.[ \t]*+|![ \t]*+)(?:'
    r'(?:if|in\s++case)\s++you\s++(?:have\s++not|did\s++not|haven\'?t|didn\'?t)\s++(?:done|made|authori[sz]ed|initiated|performed|recogni[sz]e)'
    r'|if\s++not\s++(?:done|made|authori[sz]ed|initiated)\s++by\s++you'
    r'|not\s++you\?'
    r'|in\s++case\s++you\s++(?:require|need)\s++(?:any\s++)?(?:further\s++)?(?:information|assistance|help|clarification|support)\b'
    r'|(?:never|please\s++do\s++not|do\s++not|don\'?t)\s++share\s++your\s++(?:otp|urn|cvv|pin|password)\b'
    r'|to\s++report\s++(?:(?:this|an?)\s++)?(?:unauthori[sz]ed|fraud|suspicious|dispute)'
    r'|report\s++(?:immediately|unauthori[sz]ed|fraud|this\s++transaction)'
    r'|for\s++(?:any\s++)?(?:queries|assistance|help|clarification|support|disputes?)\b'
    r'|disclaimer\s*+[:\-]'
    r'|(?:(?:warm|best|kind)\s++)?regards\s*+[,:\n]'
    r'|sincerely\s*+[,:\n]'
    r'|please\s++note\s*+[:\-]?\s*+this\s++e-?mail'
    r'|this\s++(?:e-?mail|message)\s++was\s++sent\s++from'
    r')',
    re.I,
)


def _strip_email_footer(text: str | None) -> str:
    """Remove bank/merchant email disclaimers, dispute footers, and no-reply boilerplate."""
    if not text:
        return ''
    s = _BOILERPLATE_CLAUSE_RE.sub(' ', text)
    for m in _EMAIL_FOOTER_CUT_RE.finditer(s):
        if m.start() >= 25:
            s = s[:m.start()]
            break
    return s.strip()


_CHANNEL_ATM_EXPLICIT_RE = re.compile(
    r'\b(?:atm\s++(?:cash\s++)?withdrawal|cash\s++withdrawal|cash\s++wdl'
    r'|nfs[*/]cash|atm[/-]cash|cash\s++dispensed)\b'
    r'|\b(?:cashwdl|atmwdl)'
    r'|\b(?:atw|nwd)-',
    re.I,
)
_CHANNEL_UPI_RE = re.compile(r'\b(?:upi|vpa)\b|@[a-z]{2,}(?!\.[a-z]{2,})\b', re.I)
_CHANNEL_ATM_BARE_RE = re.compile(r'\batm\b', re.I)


def parse_channel(text: str | None, instrument: str) -> str:
    """Identify payment channel: UPI, ATM, IMPS, AUTO_DEBIT, NETBANKING, CARD, OTHER."""
    cleaned = _EMAIL_ADDR_RE.sub(' ', _strip_email_footer(text))
    t = cleaned.lower()
    if _CHANNEL_ATM_EXPLICIT_RE.search(t):
        return 'ATM'
    if _CHANNEL_UPI_RE.search(t):
        return 'UPI'
    if _CHANNEL_ATM_BARE_RE.search(t):
        return 'ATM'
    if re.search(r'\b(imps|neft|rtgs)\b', t):
        return 'IMPS'
    if re.search(r'\b(nach|ecs|auto[\s-]?debit|si\s+debit|standing\s+instruction|mandate)\b', t):
        return 'AUTO_DEBIT'
    if re.search(r'net\s*banking|netbanking|billdesk|payu', t):
        return 'NETBANKING'
    if instrument in ('CREDIT_CARD', 'DEBIT_CARD') or re.search(r'\b(pos|swipe|ecom)\b', t):
        return 'CARD'
    return 'OTHER'


_REF_RE = re.compile(
    r'\b(?:upi[ \t]*+ref(?:erence)?|ref(?:erence)?|rrn|(?:txn|transaction|order)[ \t]*+id|utr)\.?'
    r'(?:[ \t]*+(?:no\.?|number|#|id))?'
    r'(?:[ \t]++is\b)?'
    r'(?:[ \t]*+[:\-])?[ \t]*+'
    r'([A-Za-z0-9_\-]{6,28})',
    re.I,
)


def parse_reference(text: str | None) -> str:
    """Extract unique transaction reference / UTR / RRN / Order ID."""
    m = _REF_RE.search(text or '')
    return m.group(1) if m else ''


# ---------------------------------------------------------------------------
# Merchant Parsing & Normalization
# ---------------------------------------------------------------------------

_STOP_ZERO_SPACE_SENTENCE = (
    r'(?:The[ \t]++(?:Available|Total|above|balance)|Available|Avl|Avbl|Total[ \t]++(?:Credit|Available)'
    r'|Your[ \t]++(?:Available|Total|Credit|Card|Account)|In[ \t]++case|If[ \t]++(?:you|not)'
    r'|Please\b|Never[ \t]++share|To[ \t]++report)\b'
)
_STOP = (
    r'(?=(?<!\s)[ \t]++(?:'
    r'on[ \t]++(?:\d|[A-Za-z]{3}[ \t]++\d|your\b)'
    r'|using\b|avl|avbl|available|ref\b|upi\b|via\b|for[ \t]++inr\b'
    r'|total[ \t]++avbl|bal\b|balance\b|clear[ \t]++bal\b|eff[ \t]++bal\b|throug?h\b'
    r'|with[ \t]++(?:ref|rrn|txn|utr)\b|dated\b|if[ \t]++not\b|not[ \t]++you\b'
    r'|call[ \t]++1800\b|sms[ \t]++block\b|toll[ \t]*+free\b'
    r')'
    r'|(?<![ \t])[ \t]*+(?:\.(?:\s|$|(?=' + _STOP_ZERO_SPACE_SENTENCE + r'))|\(|,[ \t]*+(?:avl|ref))'
    r'|\n|$)'
)

# Reject email addresses (domain.tld) inside UPI VPA patterns: NPCI PSP handles never contain dots.
_VPA_HANDLE = r'@[a-z0-9]{2,}(?!\.[a-z]{2,})\b'

_MERCHANT_PATTERNS = [
    # UPI with real name in parentheses: "to VPA swiggy@icici (Swiggy)" / "to user@upi (Ramesh Kumar)"
    re.compile(r'\b(?:to|by|from)\s++(?:vpa\s++)?[^\s@]++' + _VPA_HANDLE + r'\s*+\(([^)]{2,60})\)', re.I),
    # HDFC UPI: "to VPA abc@okicici MERCHANT NAME on 05-10-25" / credits "by VPA x@okhdfc NAME on"
    re.compile(r'\b(?:to|by|from)\s++vpa\s++([^\s@]++' + _VPA_HANDLE + r')\s++(.{2,60}?)' + _STOP, re.I),
    re.compile(r'\b(?:to|by|from)\s++vpa\s++([^\s@]++' + _VPA_HANDLE + r')', re.I),
    # Axis summary: "Merchant Name: AMAZON"
    re.compile(r'merchant(?:\s++name)?\s*+[:\-]\s*+(.{2,60}?)' + _STOP, re.I),
    # ICICI / Axis: "Info: UPI-12345-MERCHANT" / "Info: AMAZON" (structured field beats generic "at ...")
    re.compile(r'\binfo\s*+[:\-]\s*+(.{2,80}?)' + _STOP, re.I),
    # ICICI: "on 05-Oct-25 on AMAZON. Avl Limit"; "on 05-Oct-25 at AMAZON";
    # ICICI debit card: "on 02-Jan-2027 at 19:03:34 at JAIPUR ATM"
    re.compile(
        r'\bon\s++(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/\s][A-Za-z0-9]{2,3}[-/\s]\d{2,4})'
        r'(?:(?:[ \t,:]++|[ \t]++at[ \t]++)\d{1,2}:\d{2}(?::\d{2})?(?:[ \t]*+[AP]M)?(?:[ \t]++IST)?)?'
        r'\s++(?:on|at)\s++(.{2,60}?)'
        + _STOP,
        re.I,
    ),
    # HDFC / SBI card: "at AMAZON on 05-10-25"
    re.compile(r'\bat\s++(.{2,60}?)' + _STOP, re.I),
    # HDFC: "towards MERCHANT"
    re.compile(r'\btowards\s++(.{2,60}?)' + _STOP, re.I),
    # Axis: "UPI/P2M/123456/MERCHANT"
    re.compile(r'\b(?:UPI|IMPS|NEFT)/(?:P2[AM]/)?\d++/([^/\s]{2,40})', re.I),
    # "to abc@ybl on" / "to paytm.s1h22ek@pty SUBXTR RUZZ on" (never matches email addresses)
    re.compile(r'\bto\s++([a-z0-9.*_\-]++' + _VPA_HANDLE + r')\s++([A-Z][A-Za-z0-9 &.\'\-]{1,60}?)' + _STOP, re.I),
    re.compile(r'\bto\s++([a-z0-9.*_\-]++' + _VPA_HANDLE + r')', re.I),
    # SBI / Kotak: "transfer to MERCHANT Ref No"
    re.compile(r'\btransfer(?:red)?\s++to\s++(.{2,60}?)' + _STOP, re.I),
    # Kotak: "Sent Rs.500 from Kotak Bank AC X1234 to MERCHANT on"
    re.compile(r'\b(?:sent|paid)\s++to\s++([A-Z][A-Za-z0-9 &.\'\-]{2,60}?)' + _STOP, re.I),
    re.compile(r'\bto\s++([A-Z][A-Za-z0-9 &.\'\-]{2,60}?)' + _STOP),
    # Credits: "received from NAME", "from NAME on", "credited by NAME"
    re.compile(r'\bfrom\s++([A-Za-z][A-Za-z0-9 &.\'\-]{2,60}?)' + _STOP, re.I),
    re.compile(r'\bby\s++([A-Za-z][A-Za-z0-9 &.\'\-]{2,60}?)' + _STOP, re.I),
]

_BAD_MERCHANT = re.compile(
    r'^(your\b|the\b|a/c|ac\b|account|card\b|credit\b|debit\b|bank\b|hdfc|icici|sbi\b|axis|kotak|customer'
    r'|xx|on\s|rs\b|inr\b|\d|every\s+step\b|all\s+times\b|any\s+time\b|your\s+end\b|the\s+earliest\b'
    r'|no\s+extra\b|zero\s+cost\b|least\b|once\b|selected\b|participating\b'
    r'|a\s+notification[\s-]*only\b|notification[\s-]*only\b|no[\s-]*reply\b|noreply\b|do\s+not\s+reply\b'
    r'|this\s+(?:e-?mail|message|transaction|alert)\b|auto[\s-]*generated\b|system[\s-]*generated\b|unmonitored\b'
    r'|cc\.?\s*disputes?\b|disputes?\b|customer\s*(?:care|service|support)\b|grievance\b|helpline\b|fraud\b'
    r'|our\s+end\b|time\s+to\s+time\b|registered\s+(?:mobile|email|number)\b|clicking\s+here\b'
    r'|calling\b|sms\b|branch\b|website\b|above\b|below\b|your\s+convenience\b|any\s+(?:queries|assistance|branch)\b'
    r'|an?\s+(?:automated|unmonitored|authori[sz]ed)\b)',
    re.I,
)

_BOILERPLATE_MERCHANT_SUBSTR_RE = re.compile(
    r'(?:notification[\s-]*only|cannot\s+accept|incoming\s+e-?mail|do\s+not\s+reply|no[\s-]*reply|noreply'
    r'|auto[\s-]*generated|system[\s-]*generated|unmonitored|cc\.?\s*disputes?|customer\s*(?:care|service|support)'
    r'|report\s+unauthori[sz]ed|if\s+you\s+have\s+not|grievance\s+redressal)',
    re.I,
)
_PROSE_CONNECTOR_RE = re.compile(
    r'\b(?:that|cannot|please|which|should|would|could|accept|reply|incoming|address|message)\b',
    re.I,
)


def _is_boilerplate_merchant(candidate: str) -> bool:
    if not candidate or len(candidate) < 2:
        return True
    if _BAD_MERCHANT.match(candidate):
        return True
    if _EMAIL_ADDR_RE.search(candidate):
        return True
    if _BOILERPLATE_MERCHANT_SUBSTR_RE.search(candidate):
        return True
    words = candidate.split()
    if len(words) >= 6 and _PROSE_CONNECTOR_RE.search(candidate):
        return True
    return False


def parse_merchant(text: str | None) -> tuple[str, str]:
    """Extract raw merchant string and supporting context from alert text (ignoring footers/emails)."""
    cleaned = _EMAIL_ADDR_RE.sub(' ', _strip_email_footer(text))
    for rx in _MERCHANT_PATTERNS:
        for m in rx.finditer(cleaned):
            groups = [g for g in m.groups() if g]
            if not groups:
                continue
            candidate = groups[-1].strip(' .,:-')
            if len(groups) >= 2 and len(candidate) < 3:
                candidate = groups[0]
            if _is_boilerplate_merchant(candidate):
                continue
            return candidate[:120], ' '.join(groups)[:255]
    return '', ''


_VPA_NOISE = re.compile(
    r'^(paytmqr|paytm|bharatpe|q\d+|gpay|phonepe|mab|ombk|upi|pay|bhim)[._\-]*',
    re.I,
)
_MERCHANT_NOISE = re.compile(
    r'\b(upi|pos|ecom|imps|neft|rtgs|p2m|p2a|pvt|private|ltd|limited|llp|india|in|inc|co|corp|the|www|com|payments?)\b',
    re.I,
)


_MASKED_VPA_RE = re.compile(
    r'^(?:vpa\s+|upi\s*[·\-]\s*)?[*xX]++([a-z0-9._\-]{2,}+@[a-z0-9._\-]{2,}+)$',
    re.I,
)

# Known credit card bill payment VPAs & payees (including bank-masked handles like *****club@axisb).
_CRED_VPA_RE = re.compile(
    r'(?:^|[\s*xX·\-])(?:cred\.?)?club@axisb\b'
    r'|(?:^|[\s*xX·\-])cred(?:\.club|pay)?@[a-z0-9]{2,}\b',
    re.I,
)
_CHEQ_VPA_RE = re.compile(r'(?:^|[\s*xX·\-])cheq(?:\.one|digital|pay)?@[a-z0-9]{2,}\b', re.I)
_DIRECT_CC_VPA_RE = re.compile(
    r'(?:(?:^|[\s*xX·\-])(?:'
    r'ccpay(?:\.[a-z0-9._\-]{1,64})?@[a-z0-9]{2,}'
    r'|hdfc\.\d{1,32}@(?:hdfcbank|hdfc)'
    r'|sbicard(?:\.\d{1,32})?@[a-z0-9]{2,}'
    r'|cc\.91\d{1,32}@axisbank'
    r'|cc\.\d{1,32}@[a-z0-9]{2,}'
    r'|excc@[a-z0-9]{2,}'
    r'|amexcc[a-z0-9._\-]{0,32}@[a-z0-9]{2,}'
    r'|amex(?:\.[a-z0-9._\-]{1,48}|(?:card|bill|ccbill|cardbill|pay))?@[a-z0-9]{2,}'
    r'|aebc[a-z0-9._\-]{0,32}@[a-z0-9]{2,}'
    r'|(?:hdfc|icici|axis|sbi|kotak|idfc|indus|rbl|hsbc|yes|bob|au|scb)cc[a-z0-9._\-]{0,32}@[a-z0-9]{2,}'
    r'|onecard\.[a-z0-9._\-]{1,64}@[a-z0-9]{2,}'
    r'|paytmcc[a-z0-9._\-]{0,64}@[a-z0-9]{2,}'
    r'|(?:bppy|upicc)[a-z0-9._\-]{0,32}@[a-z0-9]{2,}'
    r'|(?:ccbill|creditcard|cardbill)[a-z0-9._\-]{0,64}@[a-z0-9]{2,}'
    r')|amexcc@[a-z0-9]{2,}|[a-z0-9._\-]\.(?:cc|ccbill|cardbill)@[a-z0-9]{2,})\b',
    re.I,
)
_CC_BILL_KEYS = frozenset({
    'CRED', 'CLUBAXISB', 'CREDCLUB', 'CREDPAY', 'DREAMPLUG',
    'CHEQ', 'CHEQDIGITAL', 'CHEQONE',
    'EXCCHDFCBANK', 'EXCC', 'AMEXCC', 'AMEXCCHDFCBANK', 'AMEXBILL', 'AMEXCARD', 'AEBC',
    'CREDITCARDPAYMENT', 'CREDITCARD', 'CCPAYMENT', 'CCPMT', 'BPPY', 'UPICC', 'CCPAY', 'PAYTMCC',
})
_CC_BILL_TEXT_RE = re.compile(
    r'\b(?:'
    r'cred\s+club|cred\s+(?:cc|card|bill)|dreamplug|cheq\s*(?:digital|one|cc|card|bill)'
    r'|bppy|upicc(?:[-\s]\d{2}[-\s]\d{2}[-\s]\d{4})?'
    r'|credit\s*card\s*(?:bill|payment|pmt|autopay|auto[\s-]?debit)'
    r'|cc\s*(?:bill|payment|pmt)|card\s*bill\s*pay(?:ment)?'
    r'|(?:billdesk|bbps|billpay|bharat\s*bill\s*pay|paytm|amazon\s*pay|bharatpe|postpe|mobikwik|indmoney)'
    r'.{0,40}?(?:credit\s*card|cc\s*(?:bill|payment|pmt)|card\s*bill|hdfc\s*cc|icici\s*cc|sbi\s*card|axis\s*cc|amex|onecard)'
    r'|(?:credit\s*card|sbi\s*card|bob\s*card|onecard|american\s*express|amex|hdfc\s*cc|icici\s*cc|axis\s*cc)'
    r'.{0,40}?(?:bill\s*pay|bbps|billdesk|payment|neft|imps)'
    r'|(?:neft|imps).{0,40}?(?:sbi\s*card|bob\s*card|onecard|american\s*express|amex|credit\s*card)'
    r')\b',
    re.I,
)
_REFUND_ONLY_RE = re.compile(r'\b(?:refund|reversal|reversed|chargeback)\b', re.I)

_MERCHANT_UPI_VPA_RE = re.compile(
    r'(?:'
    r'\bupi/p2m/'
    r'|(?:^|[\s*xX·\-])(?:paytmqr|paytm\.s[a-z0-9]|bharatpe[.\d]|vyapar[.\d]|gpay-\d+|q\d+@(?:ybl|ibl|axl)'
    r'|rzp[._\-a-z0-9]{0,64}@|razorpay|cashfree|cf\.[a-z0-9]{1,64}@|billdesk|payu|pinelabs|ezetap|mswipe'
    r'|pos\.[a-z0-9]{1,64}@|merchant\.[a-z0-9]{1,64}@)'
    r'|[a-z0-9._\-]\.merch@'
    r'|@okbiz(?:axis|icici|hdfcbank|sbi)\b'
    r'|@(?:hdfcbankjd|icicimerchant|sbimerchant|axismerchant|mairtel)\b'
    r')',
    re.I,
)
_COMMERCIAL_SUFFIX_RE = re.compile(
    r'\b(?:pvt|private|ltd|limited|llp|enterprises|traders|store|stores|mart|supermarket|hypermarket|kirana'
    r'|pharmacy|pharma|chemist|medical|hospital|clinic|diagnostics|motors|travels|services|solutions|technologies'
    r'|foods|restaurant|cafe|bakery|kitchen|dhaba|hotel|resort|cinema|telecom|broadband|retail|jewellers|opticals'
    r'|books|stationery|electronics|hardware|agency|agencies|emporium|bazaar|bazar|collections|fashion|apparels'
    r'|garments|footwear|salon|saloon|spa|gym|fitness|petrol|fuels|filling\s+station)\b',
    re.I,
)


def is_cc_bill_payment(
    merchant_raw: str | None,
    merchant: str = '',
    merchant_key: str = '',
    raw_hint: str = '',
) -> bool:
    """Return True when the payee/VPA/narration unambiguously indicates a credit card bill payment."""
    key = (merchant_key or '').strip().upper()
    if key in _CC_BILL_KEYS:
        return True
    combined = f'{merchant_raw or ""} {merchant or ""} {raw_hint or ""}'.strip()
    if not combined:
        return False
    if _CRED_VPA_RE.search(combined) or _CHEQ_VPA_RE.search(combined) or _DIRECT_CC_VPA_RE.search(combined):
        return True
    if _REFUND_ONLY_RE.search(combined):
        return False
    return bool(_CC_BILL_TEXT_RE.search(combined))


def classify_upi_payee(
    merchant_raw: str | None,
    merchant: str = '',
    merchant_key: str = '',
    raw_hint: str = '',
) -> str:
    """Classify a UPI outflow payee into 'CC_BILL', 'MERCHANT', or 'AMBIGUOUS_UPI'."""
    if is_cc_bill_payment(merchant_raw, merchant, merchant_key, raw_hint):
        return 'CC_BILL'

    key = (merchant_key or '').strip().upper()
    combined = f'{merchant_raw or ""} {merchant or ""} {raw_hint or ""}'.strip()
    cat = brand_category(key, f'{merchant or ""} {merchant_raw or ""}')
    if cat == 'Credit Card Payment':
        return 'CC_BILL'
    if cat and cat != 'Transfers':
        return 'MERCHANT'

    if _MERCHANT_UPI_VPA_RE.search(combined):
        return 'MERCHANT'
    if _COMMERCIAL_SUFFIX_RE.search(f'{merchant or ""} {merchant_raw or ""}'):
        return 'MERCHANT'

    return 'AMBIGUOUS_UPI'


# Multi-purpose retail/commerce keys where wide-amount or cadence-only subscription inference must NEVER apply.
NON_SUBSCRIPTION_RETAIL_KEYS: frozenset[str] = frozenset({
    'AMAZON', 'AMAZONPAY', 'AMAZONFRESH', 'AMZN', 'ASSPL', 'CLOUDTAIL', 'APPARIO', 'CLICKTECH', 'COCOBLU',
    'FLIPKART', 'FLIPKARTMINUTES', 'FKRT', 'EKART',
    'MYNTRA', 'AJIO', 'NYKAA', 'FSNECOMMERCE', 'MEESHO', 'FASHNEAR',
    'TATACLIQ', 'CROMA', 'RELIANCEDIGITAL', 'IKEA', 'FIRSTCRY', 'BRAINBEES',
    'SWIGGY', 'BUNDL', 'SWIGGYINSTAMART', 'INSTAMART', 'SCOOTSY', 'ZOMATO',
    'BLINKIT', 'BLINKCOMMERCE', 'BLINKCOMMERCELI', 'GROFERS',
    'ZEPTO', 'ZEPTONOW', 'KIRANAKART', 'GEDDITCONVENIENCE',
    'BIGBASKET', 'BBNOW', 'BBDAILY', 'SUPERMARKETGROCERY', 'INNOVATIVERETAIL',
    'DMART', 'DMARTREADY', 'AVENUESUPERMART', 'JIOMART', 'COUNTRYDELIGHT', 'LICIOUS',
    'UBER', 'OLACABS', 'ANITECHNOLOGIES', 'RAPIDO', 'ROPPEN', 'NAMMAYATRI',
    'MAKEMYTRIP', 'GOIBIBO', 'CLEARTRIP', 'IRCTC', 'INDIGO', 'INTERGLOBE', 'AIRINDIA', 'AIRBNB', 'OYO', 'REDBUS',
    'BOOKMYSHOW', 'PVR', 'INOX', 'DISTRICT',
    'GOOGLE', 'GOOGLESTORE', 'GOOGLEINDIA', 'GOOGLEPAY',
    'APPLE', 'APPLESTORE', 'APPLEINDIA', 'APPLERETAIL',
})

# Fold variant brand tokens & legal-entity aliases onto a single canonical (display_name, merchant_key)
# so plan upgrades, quick-commerce/e-commerce legal entities, and payment-gateway descriptors share one
# stable merchant_key for filtering, analytics, and rule learning.
_CANONICAL_BRAND_ALIAS: dict[str, tuple[str, str]] = {
    # AI / SaaS / Subscriptions
    'GOOGLEGEMINI': ('Google Gemini', 'GOOGLEGEMINI'),
    'GEMINIADVANCED': ('Google Gemini', 'GOOGLEGEMINI'),
    'GEMINIPRO': ('Google Gemini', 'GOOGLEGEMINI'),
    'GEMINIULTRA': ('Google Gemini', 'GOOGLEGEMINI'),
    'GEMINIPLUS': ('Google Gemini', 'GOOGLEGEMINI'),
    'GEMINIAI': ('Google Gemini', 'GOOGLEGEMINI'),
    'GEMINIPLAN': ('Google Gemini', 'GOOGLEGEMINI'),
    'GOOGLEAI': ('Google Gemini', 'GOOGLEGEMINI'),
    'GOOGLEAIPRO': ('Google Gemini', 'GOOGLEGEMINI'),
    'GOOGLEAIULTRA': ('Google Gemini', 'GOOGLEGEMINI'),
    'GOOGLEAIPLUS': ('Google Gemini', 'GOOGLEGEMINI'),
    'CHATGPT': ('OpenAI', 'OPENAI'),
    'ANTHROPIC': ('Claude', 'CLAUDE'),
    'GITHUBCOPILOT': ('GitHub', 'GITHUB'),
    'OFFICE365': ('Microsoft 365', 'MICROSOFT365'),
    'APPLECOMBILL': ('Apple', 'APPLECOM'),
    'AMAZONPRIMEVIDEO': ('Amazon Prime', 'AMAZONPRIME'),
    'AMZNPRIME': ('Amazon Prime', 'AMAZONPRIME'),
    'AMAZONWEBSERVICES': ('AWS', 'AWS'),
    'AWSEMEA': ('AWS', 'AWS'),
    'AWSINDIA': ('AWS', 'AWS'),
    'AWSCLOUD': ('AWS', 'AWS'),
    'CUREFIT': ('cult.fit', 'CULTFIT'),
    # Quick-commerce & Groceries
    'BLINKCOMMERCE': ('Blinkit', 'BLINKIT'),
    'BLINKCOMMERCELI': ('Blinkit', 'BLINKIT'),
    'BLINKITCOMMERCE': ('Blinkit', 'BLINKIT'),
    'GROFERS': ('Blinkit', 'BLINKIT'),
    'GROFERSINDIA': ('Blinkit', 'BLINKIT'),
    'HANDSONTRADES': ('Blinkit', 'BLINKIT'),
    'ZEPTONOW': ('Zepto', 'ZEPTO'),
    'ZEPTOCAFE': ('Zepto', 'ZEPTO'),
    'ZEPTOMARKETPLACE': ('Zepto', 'ZEPTO'),
    'KIRANAKART': ('Zepto', 'ZEPTO'),
    'GEDDITCONVENIENCE': ('Zepto', 'ZEPTO'),
    'INSTAMART': ('Swiggy Instamart', 'SWIGGYINSTAMART'),
    'SCOOTSY': ('Swiggy Instamart', 'SWIGGYINSTAMART'),
    'BBNOW': ('BigBasket', 'BIGBASKET'),
    'BBDAILY': ('BigBasket', 'BIGBASKET'),
    'SUPERMARKETGROCERY': ('BigBasket', 'BIGBASKET'),
    'INNOVATIVERETAIL': ('BigBasket', 'BIGBASKET'),
    'DMARTREADY': ('DMart', 'DMART'),
    'AVENUESUPERMART': ('DMart', 'DMART'),
    'AMZNFRESH': ('Amazon Fresh', 'AMAZONFRESH'),
    'AMAZONPAYGROCERY': ('Amazon Fresh', 'AMAZONFRESH'),
    'AMAZONPAYGROCERIES': ('Amazon Fresh', 'AMAZONFRESH'),
    'AMAZONGROCERY': ('Amazon Fresh', 'AMAZONFRESH'),
    'AMAZONGROCERIES': ('Amazon Fresh', 'AMAZONFRESH'),
    'AMZNGROCERY': ('Amazon Fresh', 'AMAZONFRESH'),
    'DELIGHTFULGOURMET': ('Licious', 'LICIOUS'),
    # E-commerce & Marketplaces
    'FASHNEAR': ('Meesho', 'MEESHO'),
    'FASHNEARTECH': ('Meesho', 'MEESHO'),
    'AMAZONPAY': ('Amazon', 'AMAZON'),
    'AMAZONIN': ('Amazon', 'AMAZON'),
    'AMAZONINDIA': ('Amazon', 'AMAZON'),
    'AMAZONSELLER': ('Amazon', 'AMAZON'),
    'AMAZONRETAIL': ('Amazon', 'AMAZON'),
    'AMAZONBUSINESS': ('Amazon', 'AMAZON'),
    'AMZN': ('Amazon', 'AMAZON'),
    'AMZNMKTP': ('Amazon', 'AMAZON'),
    'AMZNMKTPL': ('Amazon', 'AMAZON'),
    'AMZNPAY': ('Amazon', 'AMAZON'),
    'ASSPL': ('Amazon', 'AMAZON'),
    'CLOUDTAIL': ('Amazon', 'AMAZON'),
    'APPARIO': ('Amazon', 'AMAZON'),
    'CLICKTECH': ('Amazon', 'AMAZON'),
    'COCOBLU': ('Amazon', 'AMAZON'),
    'RKWORLDINFOCOM': ('Amazon', 'AMAZON'),
    'FKRT': ('Flipkart', 'FLIPKART'),
    'EKART': ('Flipkart', 'FLIPKART'),
    'EKARTLOGISTICS': ('Flipkart', 'FLIPKART'),
    'FSNECOMMERCE': ('Nykaa', 'NYKAA'),
    'FSNRETAIL': ('Nykaa', 'NYKAA'),
    'BRAINBEES': ('FirstCry', 'FIRSTCRY'),
    # Food / Mobility / Entertainment / Fuel sibling aliases
    'BUNDL': ('Swiggy', 'SWIGGY'),
    'ANITECHNOLOGIES': ('Ola', 'OLACABS'),
    'ROPPEN': ('Rapido', 'RAPIDO'),
    'INTERGLOBE': ('IndiGo', 'INDIGO'),
    'URBANCLAP': ('Urban Company', 'URBANCOMPANY'),
    'INOX': ('PVR INOX', 'PVR'),
    'IOCL': ('Indian Oil', 'INDIANOIL'),
    'BPCL': ('Bharat Petroleum', 'BHARATPETROLEUM'),
}

_TRUNCATED_LEGAL_TAIL_TOKENS: frozenset[str] = frozenset({
    'priva', 'privat', 'priv', 'limi', 'limit', 'limite',
})
_TRUNCATED_PVT_LTD_TAIL_TOKENS: frozenset[str] = frozenset({
    'li', 'lt', 'l', 'lim', 'limi', 'limit', 'limite',
})
_PVT_PREFIX_TOKENS: frozenset[str] = frozenset({'private', 'pvt'})


def _strip_truncated_legal_suffix(text: str) -> str:
    """Strip bank-truncated trailing corporate suffixes (e.g. 'PRIVATE LI', 'PRIVA', 'LIMI', 'PV') in O(N)."""
    parts = text.split()
    if len(parts) >= 3 and parts[-2].lower() in _PVT_PREFIX_TOKENS and parts[-1].lower() in _TRUNCATED_PVT_LTD_TAIL_TOKENS:
        parts = parts[:-2]
    elif len(parts) >= 2 and parts[-1].lower() in _TRUNCATED_LEGAL_TAIL_TOKENS:
        parts = parts[:-1]
    elif len(parts) >= 3 and len(text) >= 20 and parts[-1].lower() == 'pv':
        parts = parts[:-1]
    return ' '.join(parts)

_DUP_BRAND_PREFIX_RE = re.compile(
    r'\b(google|apple|amazon|openai|claude|microsoft)\s+\1\b',
    re.I,
)
_GEMINI_SUB_CUES = frozenset({
    'GOOGLE', 'AI', 'PLAN', 'PRO', 'ULTRA', 'PLUS', 'ADVANCED', 'LIVE',
    'SUBSCRIPTION', 'SUB', 'MEMBERSHIP', 'PREMIUM', 'MONTHLY', 'ANNUAL',
    'YEARLY', 'RENEWAL', 'AUTOPAY', 'BILLING', 'WORKSPACE', 'ONE',
})
_GEMINI_RETAIL_EXCLUSIONS = frozenset({
    'HOSPITAL', 'CLINIC', 'PHARMA', 'PHARMACY', 'CHEMIST', 'MEDICAL', 'MEDICALS',
    'LAB', 'LABS', 'DIAGNOSTICS', 'DENTAL', 'HEALTHCARE',
    'BAKERY', 'RESTAURANT', 'CAFE', 'FOODS', 'KITCHEN', 'DHABA', 'SWEETS',
    'HOTEL', 'RESORT', 'BAR', 'CATERERS',
    'SUPERMARKET', 'HYPERMARKET', 'SUPERMART', 'KIRANA', 'MART', 'STORE', 'STORES',
    'RETAIL', 'PROVISIONS', 'GROCERY', 'GROCERIES', 'DAIRY', 'FRESH',
    'ELECTRONICS', 'APPLIANCES', 'HARDWARE', 'MOBILES', 'COMPUTERS', 'ELECTRICALS',
    'TRAVELS', 'MOTORS', 'AUTOMOBILES', 'SERVICE', 'PETROL', 'FUEL', 'FUELS',
    'JEWELLER', 'JEWELLERS', 'JEWELLERY', 'OPTICALS', 'WATCHES',
    'OIL', 'OILS', 'EDIBLE', 'TRADERS', 'ENTERPRISES', 'AGENCIES', 'AGENCY',
    'CINEMA', 'CINEMAS', 'THEATRE', 'MULTIPLEX', 'PRINTERS', 'STUDIO', 'STUDIOS',
    'TEXTILE', 'TEXTILES', 'GARMENTS', 'FASHION', 'APPAREL', 'SILKS', 'FOOTWEAR',
    'SALON', 'SALOON', 'SPA', 'SCHOOL', 'COLLEGE', 'ACADEMY', 'INSTITUTE',
    'CIRCLE', 'TOWER', 'TOWERS', 'APARTMENT', 'APARTMENTS', 'PLAZA', 'MALL',
    'PHARMACEUTICALS', 'CONSTRUCTIONS', 'BUILDERS', 'LOGISTICS', 'CARGO',
})


def _is_google_gemini_descriptor(key: str, words: set[str]) -> bool:
    """Return True when a bare/qualified Gemini descriptor refers to Google Gemini AI, never Indian retail."""
    if not key or 'GEMINI' not in words:
        return False
    if words & _GEMINI_RETAIL_EXCLUSIONS:
        return False
    if key == 'GEMINI':
        return True
    if words & _GEMINI_SUB_CUES:
        return True
    return False


def normalize_merchant(raw: str | None) -> tuple[str, str]:
    """Return (display_name, merchant_key). The key is stable across alert formats for learning."""
    s = (raw or '').strip()
    if not s:
        return '', ''
    if _CRED_VPA_RE.search(s):
        return 'CRED', 'CRED'
    if _CHEQ_VPA_RE.search(s):
        return 'Cheq', 'CHEQ'
    if _DIRECT_CC_VPA_RE.search(s):
        return 'Credit Card Bill', 'CREDITCARDPAYMENT'
    masked_vpa = _MASKED_VPA_RE.match(s)
    if masked_vpa:
        handle = masked_vpa.group(1).lower()
        key = re.sub(r'[^A-Z0-9]', '', handle.upper())[:60]
        return f'UPI · {handle}', key
    if '@' in s and ' ' not in s.strip():
        s = _VPA_NOISE.sub('', s.split('@')[0])
        s = re.sub(r'[._\-]+', ' ', s)
    # Preserve pre-noise key for ".com" / numeric product descriptors (e.g. APPLE.COM/BILL,
    # MEDIUM.COM, MICROSOFT 365, OFFICE 365) before stripping 3+ digit runs and standalone "com".
    raw_key = re.sub(r'[^A-Z0-9]', '', s.upper())[:60]
    s = re.sub(r'\b\d{3,}\b', ' ', s)
    s = re.sub(r'[*#/|_]+', ' ', s)
    s = _strip_truncated_legal_suffix(re.sub(r'\s+', ' ', s).strip(' .,-'))
    cleaned = re.sub(r'\s+', ' ', _MERCHANT_NOISE.sub(' ', s)).strip(' .,-')
    cleaned = re.sub(r'^(?:from|to|by|at)\s+', '', cleaned, flags=re.I)
    cleaned = _DUP_BRAND_PREFIX_RE.sub(r'\1', cleaned)
    key = re.sub(r'[^A-Z0-9]', '', (cleaned or s).upper())[:60]

    from .knowledge import get_brand_tokens, lookup_brand

    # 1. Direct match in BrandKnowledge (cached DB catalog)
    match = lookup_brand(key)
    if match:
        if key in _CANONICAL_BRAND_ALIAS:
            return _CANONICAL_BRAND_ALIAS[key]
        return match[0], key
    if raw_key and raw_key != key and ('COM' in raw_key or '365' in raw_key):
        raw_match = lookup_brand(raw_key)
        if raw_match:
            if raw_key in _CANONICAL_BRAND_ALIAS:
                return _CANONICAL_BRAND_ALIAS[raw_key]
            return raw_match[0], raw_key

    # 2. Substring token match against known brands in database (longest-first)
    words = _words(cleaned or s)
    for token in get_brand_tokens():
        hit = _token_hit(token, key, words) or (
            ('COM' in token or '365' in token) and len(token) > _SHORT_TOKEN and token in raw_key
        )
        if hit:
            tmatch = lookup_brand(token)
            if tmatch:
                if token in _CANONICAL_BRAND_ALIAS:
                    return _CANONICAL_BRAND_ALIAS[token]
                return tmatch[0], token

    # 3. Guarded bare/qualified Gemini recognition (blocks Indian retail like Gemini Hospital/Bakery)
    if _is_google_gemini_descriptor(key, words):
        return 'Google Gemini', 'GOOGLEGEMINI'

    display = (cleaned or s).strip()
    if display.isupper() or display.islower():
        display = display.title()
    return display[:120], key


def canonical_merchant_key(raw_key: str | None) -> str:
    """Fold an arbitrary merchant key or query parameter to its canonical uppercase merchant_key."""
    s = (raw_key or '').strip()
    if not s:
        return ''
    key = re.sub(r'[^A-Z0-9]', '', s.upper())[:60]
    if not key:
        return ''
    if key in _CANONICAL_BRAND_ALIAS:
        return _CANONICAL_BRAND_ALIAS[key][1]
    _, norm_key = normalize_merchant(s)
    if norm_key in _CANONICAL_BRAND_ALIAS:
        return _CANONICAL_BRAND_ALIAS[norm_key][1]
    from .knowledge import lookup_brand
    if norm_key and lookup_brand(norm_key) is not None:
        return norm_key
    return key


_SHORT_TOKEN = 4
# Brand tokens that are prefixes of common English/retail words or short acronyms
# must match as whole words only, never raw substrings (e.g. AMZN never hits AMZADQURESHI).
_WHOLE_WORD_TOKENS: frozenset[str] = frozenset({
    'CANVA', 'SLACK', 'AMZN', 'ASSPL', 'AWS', 'FKRT', 'BUNDL', 'EKART',
    'LICIOUS', 'DMART', 'CROMA',
})


def _words(text: str) -> set[str]:
    return set(re.findall(r'[A-Z0-9]+', (text or '').upper()))


def _token_hit(token: str, key: str, words: set[str]) -> bool:
    if len(token) <= _SHORT_TOKEN or token in _WHOLE_WORD_TOKENS:
        return token in words or key == token
    return token in key


_EMI_FEE_OR_CREDIT_RE = re.compile(
    r'\b(?:processing\s+fee|proc\.?\s*fee|conv(?:enience)?\s+fee|igst|cgst|sgst|ugst|gst\b'
    r'|foreclosure|pre[-\s]?closure|cancellation\s+fee|late\s+(?:payment\s+)?(?:fee|charges?)|penalty'
    r'|finance\s+charges?|interest\s+charges?|conversion\s+credit'
    r'|amortization\s+(?:fee|charge|credit|reversal)|cashback|subvention|reversal|refund)\b',
    re.I,
)
_FEES_CHARGES_RE = re.compile(
    r'\b(?:igst|cgst|sgst|ugst|gst|surcharge|finance\s+charges?|interest\s+charges?'
    r'|forex\s+markup|markup\s+fee|late\s+(?:payment\s+)?(?:fee|charges?)|over\s*limit\s+(?:fee|charges?)'
    r'|annual\s+(?:membership\s+)?fee|renewal\s+fee|joining\s+fee|processing\s+fee|proc\.?\s*fee'
    r'|conv(?:enience)?\s+fee|redemption\s+(?:proc\.?\s*)?fee|dcc\s+(?:transaction\s+)?fee'
    r'|cash\s+advance\s+fee|rental\s+transaction\s+charge|foreclosure\s+(?:fee|charges?)|cancellation\s+fee)\b',
    re.I,
)
_CREDIT_REVERSAL_RE = re.compile(r'\b(?:refund|reversal|cashback|subvention|conversion\s+credit)\b', re.I)
_EMI_PROMO_SEGMENT_RE = re.compile(
    r'(?:\b(?:convert(?:\s+this|\s+your|\s+purchases?|\s+into|\s+to)?|eligible\s+for|avail\b|opt\s+for'
    r'|turn\s+your|split\s+your|book\s+(?:your\s+)?flexipay|apply\s+for|know\s+more|click\s+here'
    r'|t&c|terms\s+and\s+conditions|attractive\s+interest|easy\s+(?:monthly\s+)?(?:emi|installments?|instalments?)'
    r'|sms\s+[a-z0-9]+\s+to)\b|https?://)',
    re.I,
)
_EMAIL_EMI_DEBIT_RE = re.compile(
    r'\b(?:loan\s+emi|emi\s+amount|emi\s+of\s+(?:rs\.?|inr|₹)'
    r'|emi\s+(?:has\s+been\s+|is\s+)?debited|towards\s+(?:your\s+)?(?:loan\s+)?emi'
    r'|(?:monthly\s+)?(?:emi|installment|instalment)\s+(?:has\s+been\s+|is\s+)?(?:debited|billed))\b',
    re.I,
)


_INSURANCE_PREMIUM_RE = re.compile(
    r'\b(?:insurance|insur|policy|lic|life|health|term|motor|auto|car|bike|mediclaim|ulip'
    r'|annuity|endowment|bajaj\s*allianz|tata\s*aia|max\s*life|axis\s*max|sbi\s*life'
    r'|hdfc\s*life|hdfc\s*ergo|icici\s*(?:pru|lombard)|kotak\s*life|birla\s*sun|star\s*health'
    r'|niva\s*bupa|care\s*health|acko|digit|new\s*india|oriental|united\s*india|national\s*ins)\b',
    re.I,
)
_DIGITAL_SUB_PREMIUM_RE = re.compile(
    r'\b(?:subscription|membership|plan|pro|plus|ultra|ai|cloud|saas|app|music|video|stream'
    r'|streaming|news|vpn|storage|workspace|copilot|gemini|chatgpt|openai|claude|anthropic'
    r'|perplexity|cursor|midjourney|linkedin|spotify|youtube|twitter|telegram|discord|substack'
    r'|medium|grammarly|notion|canva|duolingo|netflix|hotstar|audible|kindle|apple|google'
    r'|x\s+premium|reddit|strava|figma|github|adobe)\b',
    re.I,
)


def _match_keyword_rule(merchant_key: str, text: str = '') -> tuple[str, str, str] | None:
    from .knowledge import get_keyword_rules

    words = _words(text)
    raw_text = text or ''
    if _FEES_CHARGES_RE.search(raw_text) and not _CREDIT_REVERSAL_RE.search(raw_text):
        return ('FEE', 'Bills & Utilities', 'request_quote')
    is_fee_like = bool(_EMI_FEE_OR_CREDIT_RE.search(raw_text))
    has_loan_word = bool(re.search(r'\b(?:EMI|LOAN)\b', raw_text, re.I))
    nach_item: tuple[str, str, str] | None = None
    combined_for_premium = f'{raw_text} {merchant_key}'

    for item in get_keyword_rules():
        kw = item[0]
        if not _token_hit(kw, merchant_key, words):
            continue
        if kw in ('EMI', 'LOAN', 'NACH') and is_fee_like:
            continue
        if kw == 'NACH':
            if has_loan_word and nach_item is None:
                nach_item = item
            continue
        if kw == 'PREMIUM':
            if _INSURANCE_PREMIUM_RE.search(combined_for_premium):
                return item
            if _DIGITAL_SUB_PREMIUM_RE.search(combined_for_premium):
                return ('PREMIUM', 'Subscriptions', 'subscriptions')
            # Avoid silently misrouting unfamiliar "* Premium" SaaS plans to Bills & Utilities;
            # let prior-history or AI classify with full context.
            continue
        return item
    return nach_item


def brand_category(merchant_key: str, text: str = '') -> str | None:
    """Resolve category name from BrandKnowledge or KeywordKnowledge in database."""
    from .knowledge import lookup_brand

    match = lookup_brand(merchant_key)
    if match:
        return match[1]
    kw_match = _match_keyword_rule(merchant_key, text)
    return kw_match[1] if kw_match else None


def brand_icon(merchant_key: str, text: str = '') -> str | None:
    """Return specific Material Symbols icon for a known merchant brand or keyword."""
    from .knowledge import lookup_brand

    match = lookup_brand(merchant_key)
    if match and len(match) > 2:
        return match[2]
    kw_match = _match_keyword_rule(merchant_key, text)
    if kw_match and len(kw_match) > 2:
        return kw_match[2]
    return None


def parse_emi_details(
    raw: str | None,
    *,
    is_email: bool = False,
    merchant_raw: str = '',
    direction: str = 'DEBIT',
) -> dict[str, Any]:
    """Parse EMI components from bank statement line or email alert text.

    Returns dict with keys:
      is_emi: bool
      component: 'PRINCIPAL' | 'INTEREST' | 'PURCHASE' | ''
      installment_num: int | None
      total_installments: int | None
      reference: str
      merchant: str
    """
    def _empty() -> dict[str, Any]:
        return {
            'is_emi': False,
            'component': '',
            'installment_num': None,
            'total_installments': None,
            'reference': '',
            'merchant': '',
        }

    if not raw or (direction or 'DEBIT').upper() != 'DEBIT':
        return _empty()

    s = raw.strip()
    if is_email:
        segments = re.split(r'[\r\n]+|(?<=[.!?;])\s+', s)
        kept = [seg for seg in segments if seg and not _EMI_PROMO_SEGMENT_RE.search(seg)]
        target = '\n'.join(kept).strip()
        if not target:
            return _empty()
    else:
        if _EMI_PROMO_SEGMENT_RE.search(s) or _EMI_FEE_OR_CREDIT_RE.search(s):
            return _empty()
        target = s

    # 1. HDFC / Indian statement installment patterns:
    # OFFUS EMI,PRIN NB:03,XXXXXXXXXX9861 / SMARTEMI,PRIN NB:03,... / JUMBO LOAN,PRIN NB:03,...
    emi_sep = r'(?:[ \t]*+,[ \t]*+|[ \t]++)'
    prin_match = re.search(
        r'\b(?:(?:OFFUS|ONUS|SMART|MERCHANT|JUMBO|INSTA)[ \t]*+)?(?:EMI|LOAN)' + emi_sep
        + r'PRIN(?:CIPAL)?[ \t]++NB[R]?[: \t]*+(\d++)' + emi_sep + r'([A-Za-z0-9]++)',
        target,
        re.I,
    )
    if prin_match:
        ref = prin_match.group(2)[-4:]
        num = int(prin_match.group(1))
        if 1 <= num <= 360:
            return {
                'is_emi': True,
                'component': 'PRINCIPAL',
                'installment_num': num,
                'total_installments': None,
                'reference': ref,
                'merchant': f'Loan ••{ref} (Principal #{num})',
            }

    # 2. OFFUS EMI,INT NBR:03,XXXXXXXXXX9861 / SMARTEMI,INT NBR:03,...
    int_match = re.search(
        r'\b(?:(?:OFFUS|ONUS|SMART|MERCHANT|JUMBO|INSTA)[ \t]*+)?(?:EMI|LOAN)' + emi_sep
        + r'INT(?:EREST)?[ \t]++NB[R]?[: \t]*+(\d++)' + emi_sep + r'([A-Za-z0-9]++)',
        target,
        re.I,
    )
    if int_match:
        ref = int_match.group(2)[-4:]
        num = int(int_match.group(1))
        if 1 <= num <= 360:
            return {
                'is_emi': True,
                'component': 'INTEREST',
                'installment_num': num,
                'total_installments': None,
                'reference': ref,
                'merchant': f'Loan ••{ref} (Interest #{num})',
            }

    # 3. Standard installment patterns:
    # - ICICI: "Principal Amount Amortization - <03/12> - FLIPKART" / "Interest Amount Amortization - <03/12> - FLIPKART"
    # - Axis/SBI/Generic: "EMI PRINCIPAL 03/12 - AMAZON", "BAJAJ FINANCE EMI 04/12", "FLEXIPAY EMI 02 OF 06"
    if not _EMI_FEE_OR_CREDIT_RE.search(target):
        amort_match = re.search(
            r'\b(PRINCIPAL|INTEREST)\s++(?:AMOUNT\s++)?AMORTIZATION\b[^0-9\n]{0,20}?(\d{1,3})\s*+(OF|/)\s*+(\d{1,3})\b(?![/-]\d)',
            target,
            re.I,
        )
        inst_match = None
        if not amort_match:
            inst_match = re.search(
                r'\b(?:EMI|INSTALLMENT|INSTALMENT)(?:\s++(?:PRINCIPAL|PRIN\.?|INTEREST|INT\.?|MONTH|NO\.?)|\s*+#)?'
                r'(?:\s*+[-:(<\[]\s*+|\s++)(\d{1,3})\s*+(OF|/)\s*+(\d{1,3})\b(?![/-]\d)',
                target,
                re.I,
            )
        if amort_match or inst_match:
            if amort_match:
                component = 'INTEREST' if amort_match.group(1).upper() == 'INTEREST' else 'PRINCIPAL'
                cur, tot = int(amort_match.group(2)), int(amort_match.group(4))
                matched_span = amort_match.span()
            else:
                component = 'INTEREST' if re.search(r'\b(?:INT\.?|INTEREST)\b', target, re.I) else 'PRINCIPAL'
                cur, tot = int(inst_match.group(1)), int(inst_match.group(3))
                matched_span = inst_match.span()
            if 1 <= cur <= tot <= 360 and tot >= 2:
                ref_num = re.search(r'(?:\bloan|\bref\.?|[xX*•]{3,})[^\d]{0,6}(\d{4,})', target, re.I)
                # Strip the matched installment phrase + EMI/component boilerplate to recover merchant label
                residual = (target[:matched_span[0]] + ' ' + target[matched_span[1]:]).strip()
                residual = re.sub(
                    r'\b(?:offus|onus|smartemi|flexipay|merchant|no\s+cost|emi|loan|principal|prin|'
                    r'interest|int|amount|amortization|installment|instalment|month|no|ref)\b',
                    ' ',
                    residual,
                    flags=re.I,
                )
                residual = re.sub(r'[<>()\[\],:/#\-*]+', ' ', residual)
                residual = re.sub(r'\b\d+\b', ' ', residual)
                residual = re.sub(r'\s+', ' ', residual).strip()
                disp, slug = normalize_merchant(residual) if len(re.sub(r'[^A-Za-z]', '', residual)) >= 2 else ('', '')
                ref = ref_num.group(1)[-4:] if ref_num else slug[:16]
                if disp:
                    comp_lbl = 'Interest' if component == 'INTEREST' else 'Principal'
                    merchant_lbl = f'{disp} ({comp_lbl} #{cur}/{tot})' if amort_match or component == 'INTEREST' else f'{disp} EMI ({cur}/{tot})'
                else:
                    merchant_lbl = f'EMI Installment ({cur}/{tot})'
                return {
                    'is_emi': True,
                    'component': component,
                    'installment_num': cur,
                    'total_installments': tot,
                    'reference': ref,
                    'merchant': merchant_lbl,
                }
            return _empty()

    # 4. Merchant purchase on EMI (statement line) or explicit EMI debit (email alert)
    if not is_email:
        if (
            re.search(r'^(?:EMI\s+|OFFUS\s+EMI\s+|MERCHANT\s+EMI\s+|SMARTEMI\s+|FLEXIPAY\s+)', target, re.I)
            or re.search(r'\b(?:MERCHANT\s+EMI|OFFUS\s+EMI|NO\s+COST\s+EMI|SMARTEMI|FLEXIPAY)\b', target, re.I)
        ):
            clean_m = re.sub(r'^(?:EMI|OFFUS\s+EMI|MERCHANT\s+EMI|SMARTEMI|FLEXIPAY)\s+', '', target, flags=re.I).strip()
            clean_m = re.sub(r'^(?:UPI-)', '', clean_m, flags=re.I).strip()
            alpha_m = re.sub(r'\b(?:of|no|month|inst|instalment|installment)\b', '', clean_m, flags=re.I)
            if len(re.sub(r'[^A-Za-z]', '', alpha_m)) >= 2:
                disp, _ = normalize_merchant(clean_m)
                return {
                    'is_emi': True,
                    'component': 'PURCHASE',
                    'installment_num': None,
                    'total_installments': None,
                    'reference': '',
                    'merchant': f'{disp or clean_m} (EMI)',
                }
    else:
        m_raw = (merchant_raw or '').strip()
        if (
            m_raw
            and not _EMI_PROMO_SEGMENT_RE.search(m_raw)
            and not _EMI_FEE_OR_CREDIT_RE.search(m_raw)
            and re.search(r'^(?:EMI|OFFUS\s+EMI|SMARTEMI|FLEXIPAY)\s+\S', m_raw, re.I)
        ):
            clean_m = re.sub(r'^(?:EMI|OFFUS\s+EMI|SMARTEMI|FLEXIPAY)\s+', '', m_raw, flags=re.I).strip()
            clean_m = re.sub(r'^(?:UPI-)', '', clean_m, flags=re.I).strip()
            if len(re.sub(r'[^A-Za-z]', '', clean_m)) >= 2:
                disp, _ = normalize_merchant(clean_m)
                return {
                    'is_emi': True,
                    'component': 'PURCHASE',
                    'installment_num': None,
                    'total_installments': None,
                    'reference': '',
                    'merchant': f'{disp or clean_m} (EMI)',
                }
        if _EMAIL_EMI_DEBIT_RE.search(target) and not _EMI_FEE_OR_CREDIT_RE.search(target):
            m_ref = re.search(
                r'\bloan(?:[ \t]*+(?:a/c|account|no\.?|#))?(?:[ \t]*+[:\-])?[ \t]*+[xX*•.]*+(\d{4,})\b',
                target,
                re.I,
            )
            ref = m_ref.group(1)[-4:] if m_ref else ''
            return {
                'is_emi': True,
                'component': 'PRINCIPAL',
                'installment_num': None,
                'total_installments': None,
                'reference': ref,
                'merchant': f'Loan ••{ref} EMI' if ref else '',
            }

    return _empty()


# ---------------------------------------------------------------------------
# Public Parse Results
# ---------------------------------------------------------------------------

@dataclass
class ParsedTransaction:
    amount: Decimal
    direction: str
    txn_date: datetime.date
    txn_time: datetime.time | None = None
    merchant: str = ''
    merchant_raw: str = ''
    merchant_key: str = ''
    currency: str = 'INR'
    instrument: str = 'OTHER'
    channel: str = 'OTHER'
    last4: str = ''
    institution: str = ''
    reference: str = ''
    is_emi: bool = False
    emi_reference: str = ''
    emi_installment_num: int | None = None
    emi_total_installments: int | None = None
    emi_component: str = ''
    refunded_amount: Decimal = Decimal('0.00')
    refund_date: datetime.date | None = None


@dataclass
class ParsedStatement:
    institution: str = ''
    last4: str = ''
    statement_date: datetime.date | None = None
    due_date: datetime.date | None = None
    total_due: Decimal | None = None
    min_due: Decimal | None = None
    period_start: datetime.date | None = None
    period_end: datetime.date | None = None
    lines: list = field(default_factory=list)


@dataclass
class ParsedLine:
    txn_date: datetime.date
    description: str
    amount: Decimal
    is_credit: bool = False


def parse_transaction(
    sender: str | None,
    subject: str | None,
    body: str | None,
    received: datetime.datetime | datetime.date | None = None,
) -> ParsedTransaction | None:
    """Parse a single bank or card alert email into a structured ParsedTransaction."""
    text = clean_text(f'{body}')
    full = f'{subject}\n{text}'
    received_date = received.date() if isinstance(received, datetime.datetime) else received

    # 1. Currency & Amount extraction
    currency = 'INR'
    m_txn = _TXN_AMOUNT_RE.search(full)
    m_inr = _AMOUNT_RE.search(full)
    m_foreign = _FOREIGN_AMOUNT_RE.search(full)
    m_suffix = _AMOUNT_SUFFIX_RE.search(full)

    # Prefer explicit transaction-tied amount first to avoid available balance numbers
    if m_txn:
        amount = to_decimal(m_txn.group(1))
    elif m_inr:
        amount = to_decimal(m_inr.group(1))
    elif m_foreign:
        currency = m_foreign.group(1).upper()
        amount = to_decimal(m_foreign.group(2))
    elif m_suffix:
        amount = to_decimal(m_suffix.group(1))
    else:
        amount = None

    if not amount or amount <= 0:
        return None

    # 2. Merchant extraction & normalization
    utility_biller = detect_utility_biller(sender, subject)
    is_util_bill = is_utility_bill_email(sender, subject, text)
    institution = detect_institution(sender, full)
    if is_util_bill and utility_biller:
        merchant_text, merchant_raw = utility_biller, utility_biller
    else:
        merchant_text, merchant_raw = parse_merchant(text)
        if not merchant_text:
            merchant_text, merchant_raw = parse_merchant(subject or '')
        if not merchant_text and utility_biller:
            merchant_text, merchant_raw = utility_biller, utility_biller
        if not merchant_text:
            sender_brand = _detect_marketplace_brand(sender, subject, text, institution)
            if sender_brand:
                merchant_text, merchant_raw = sender_brand, sender_brand
    display, key = normalize_merchant(merchant_text)

    # 3. Instrument, channel & details
    direction = 'DEBIT' if is_util_bill else _direction(full)
    instrument = parse_instrument(full)
    emi = parse_emi_details(
        full,
        is_email=True,
        merchant_raw=merchant_raw or merchant_text,
        direction=direction,
    )
    if emi['is_emi'] and emi['merchant'] and not display:
        display = emi['merchant']

    txn_date = received_date if is_util_bill and received_date else (parse_date(text, received_date) or received_date or timezone.localdate())

    return ParsedTransaction(
        amount=amount,
        direction=direction,
        txn_date=txn_date,
        txn_time=parse_time(text),
        merchant=display,
        merchant_raw=merchant_raw,
        merchant_key=key,
        currency=currency,
        instrument=instrument,
        channel=parse_channel(full, instrument),
        last4=parse_last4(full),
        institution=institution,
        reference=parse_reference(text),
        is_emi=emi['is_emi'],
        emi_reference=emi['reference'],
        emi_installment_num=emi['installment_num'],
        emi_total_installments=emi['total_installments'],
        emi_component=emi['component'],
    )


_MARKETPLACE_SENDERS: list[tuple[str, str]] = [
    ('amazonpay', 'Amazon Pay'),
    ('amazon.in', 'Amazon'),
    ('amazon.com', 'Amazon'),
    ('flipkart', 'Flipkart'),
    ('swiggy', 'Swiggy'),
    ('zomato', 'Zomato'),
    ('myntra', 'Myntra'),
    ('meesho', 'Meesho'),
    ('fashnear', 'Meesho'),
    ('bigbasket', 'BigBasket'),
    ('blinkit', 'Blinkit'),
    ('grofers', 'Blinkit'),
    ('zepto', 'Zepto'),
    ('kiranakart', 'Zepto'),
    ('dmart', 'DMart'),
    ('jiomart', 'JioMart'),
    ('firstcry', 'FirstCry'),
    ('makemytrip', 'MakeMyTrip'),
    ('goibibo', 'Goibibo'),
    ('cleartrip', 'Cleartrip'),
    ('nykaa', 'Nykaa'),
    ('ajio', 'Ajio'),
    ('uber.com', 'Uber'),
    ('bookmyshow', 'BookMyShow'),
    ('tataneu', 'Tata Neu'),
]


def _detect_marketplace_brand(
    sender: str | None,
    subject: str | None,
    body: str | None,
    institution: str = '',
) -> str:
    """Fallback merchant brand for direct marketplace/wallet emails (e.g. Amazon Pay refund alerts)."""
    if institution in ('Amazon Pay', 'Tata Neu'):
        return institution
    sender_l = (sender or '').lower()
    for needle, label in _MARKETPLACE_SENDERS:
        if needle in sender_l:
            if label == 'Amazon' and 'amazon pay' in f'{subject or ""} {body or ""}'.lower():
                return 'Amazon Pay'
            return label
    return ''


def _labelled_amount(text: str, label: str) -> Decimal | None:
    m = re.search(
        label + r'[^0-9₹\n]{0,40}?(?:\n[ \t]*)?(?:' + _AMOUNT_CORE + r'|([0-9][0-9,]*\.[0-9]{2}))',
        text,
        re.I,
    )
    if not m:
        return None
    return to_decimal(m.group(1) or m.group(2))


def _labelled_date(text: str, label: str) -> datetime.date | None:
    m = re.search(label + r'[^0-9A-Za-z\n]{0,15}(?:\n[ \t]*)?(.{6,25})', text, re.I)
    return parse_date(m.group(1)) if m else None


def parse_statement_summary(sender: str | None, subject: str | None, text: str | None) -> ParsedStatement:
    """Extract totals, due date, and billing period from a statement email body or PDF plaintext."""
    full = f'{subject}\n{text or ""}'
    st = ParsedStatement(
        institution=detect_institution(sender, full),
        last4=parse_last4(full),
        total_due=_labelled_amount(full, r'total\s+(?:amount\s+)?dues?'),
        min_due=_labelled_amount(full, r'min(?:imum)?\.?\s+(?:amount\s+)?dues?'),
        due_date=_labelled_date(full, r'(?:payment\s+)?due\s+(?:date|by|on)'),
        statement_date=_labelled_date(full, r'statement\s+(?:date|generated\s+on)'),
    )
    period = re.search(
        r'(?:statement\s+period|billing\s+(?:period|cycle))[^0-9A-Za-z]{0,10}(.{6,20}?)\s*(?:to|-|–)\s*(.{6,20})',
        full,
        re.I,
    )
    if period:
        st.period_start, st.period_end = parse_date(period.group(1)), parse_date(period.group(2))
    if not st.statement_date and st.period_end:
        st.statement_date = st.period_end
    return st


_STMT_DATE_CORE = (
    r'\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}'
    r'|\d{1,2}[-\s]?[A-Za-z]{3}[-\s,]++\d{2,4}'
    r'|\d{1,2}[A-Za-z]{3}\d{2,4}'
)
_STMT_AMT_NUM = r'(?:[0-9]{1,3}(?:,[0-9]{2,3})++|[0-9]++)\.[0-9]{2}'
_LINE_RE = re.compile(
    r'^[ \t]*+(' + _STMT_DATE_CORE + r')'
    r'(?:[ \t]*+\|?[ \t]*+\d{1,2}:\d{2}(?::\d{2})?(?:[ \t]*+[AP]M)?)?'
    r'[ \t]++(\S++(?:[ \t]++\S++)*?)[ \t]++'
    r'(?:[A-Z]{3}[ \t]++' + _STMT_AMT_NUM + r'[ \t]++)?'
    r'(?:(\+)[ \t]++)?'
    r'(?:(?:₹|Rs\.?|INR)[ \t]?|C[ \t])?'
    r'(-?[ \t]*+' + _STMT_AMT_NUM + r')'
    r'(?:[ \t]*+\(?[ \t]*+(Cr\.?|CR\.?|C|Dr\.?|DR\.?|D|\+)[ \t]*+\)?)?'
    r'(?:[ \t]++[lI])?[ \t]*+$'
)
_TRAILING_REWARD_PTS = re.compile(r'(?<!\s)\s++[+-]\s*+\d{1,5}$')
_SKIP_LINE = re.compile(
    r'(opening\s++balance|closing\s++balance|total\s++(?:amount\s++)?dues?|minimum\s++(?:amount\s++)?dues?|'
    r'credit\s++limit|available\s++limit|previous\s++balance|reward\s++points)',
    re.I,
)


_STMT_PAYMENT_CREDIT_RE = re.compile(
    r'(?:\b(?:'
    r'payment\s++received|thank\s++you(?:\s++for\s++(?:the\s++)?payment)?'
    r'|bppy(?:\s++(?:cc\s++)?payment)?'
    r'|bbps(?:\s++(?:cc\s++)?(?:payment|cr|credit|transfer))?'
    r'|billpay'
    r'|cred(?:\s++club|\s++payment|\.club@?)|club@axisb|dreamplug'
    r'|cheq(?:\s++payment|\s++digital|@)'
    r'|infinity\s++payment|upicc(?:[-\s]\d{2}[-\s]\d{2}[-\s]\d{2,4})?'
    r'|(?:neft|imps|upi|inb|ib|online|net\s?banking|mobile\s++banking|cheque|chq|cc)\s++payment'
    r'|instant\s++pay(?:ment)?'
    r'|billdesk'
    r'|(?:paytm|amazon\s++pay|bharatpe)\s++(?:cc\s++)?payment'
    r'|credit\s++card\s++(?:bill\s++)?pay(?:ment)?|cc\s++pmt'
    r'|(?:cc|credit\s++card|card\s++bill|hdfc|icici|sbi|axis|kotak|amex|idfc|rbl|au|hsbc)\s++(?:autopay|auto[\s-]?debit|autodebit|standing\s++instruction)'
    r'|(?:autopay|auto[\s-]?debit|autodebit|standing\s++instruction)\s++(?:payment|cr|credit|received|thank\s++you|bill|cc|card)'
    r'|tele\s++transfer\s++cr|(?:imps|neft|upi)\s++cr'
    r'|payment\s++ref'
    r')\b'
    r'|^(?:autopay|auto[\s-]?debit|autodebit|standing\s++instruction)(?:$|\s++(?:payment|cr|credit|received|thank\s++you|ref|#|\d))'
    r'|\bpayment[ \t]*+-[ \t]*+'
    r'|\bcr[ \t]*+-[ \t]*+payment\b)',
    re.I,
)
_STMT_EXPLICIT_CC_PAY_RE = re.compile(
    r'\b(?:payment\s++received|thank\s++you(?:\s++for\s++(?:the\s++)?payment)?|bppy|upicc|bbps'
    r'|cc\s++(?:payment|pmt)|credit\s++card\s++(?:bill\s++)?pay|cred(?:\s++club|\s++payment|\.club@?)'
    r'|cheq(?:\s++payment|\s++digital|@)|dreamplug|infinity\s++payment|billdesk)\b',
    re.I,
)
_STMT_REFUND_CREDIT_RE = re.compile(r'\b(?:refund|reversal|cashback\s++credit)\b', re.I)
_STMT_FEE_GUARD_RE = re.compile(
    r'\b(?:late\s++payment|fee|charges?|igst|cgst|sgst|ugst|gst|surcharge|interest|penalty)\b',
    re.I,
)
_STMT_NON_PAYMENT_GUARD_RE = re.compile(
    r'\b(?:refund|reversal|reversed|chargeback|cashback|reward|credit\s++adj'
    r'|late\s++payment|fee|charges?|surcharge|igst|cgst|sgst|ugst|gst|interest|penalty)\b',
    re.I,
)


def is_statement_payment_description(description: str | None) -> bool:
    """Return True when a credit card statement line describes a card bill payment (not spend/refund/fee)."""
    desc = (description or '').strip()
    if not desc or _STMT_NON_PAYMENT_GUARD_RE.search(desc):
        return False
    if not _STMT_PAYMENT_CREDIT_RE.search(desc):
        return False
    if not _STMT_EXPLICIT_CC_PAY_RE.search(desc):
        _, desc_key = normalize_merchant(desc)
        desc_bcat = brand_category(desc_key, desc)
        if desc_bcat and desc_bcat not in ('Credit Card Payment', 'Transfers'):
            return False
    return True


def parse_statement_lines(text: str | None) -> list[ParsedLine]:
    """Parse line items from statement PDF plaintext. Payment-received lines are marked credit."""
    lines: list[ParsedLine] = []
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line or _SKIP_LINE.search(line):
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        d = parse_date(m.group(1))
        amount = to_decimal(m.group(4).replace(' ', ''))
        if not d or not amount:
            continue
        desc = _TRAILING_REWARD_PTS.sub('', re.sub(r'\s+', ' ', m.group(2)).strip()).strip()
        suffix = (m.group(5) or '').upper()
        explicit_debit = suffix.startswith('D')
        inferred_credit = False
        if not explicit_debit and not _STMT_FEE_GUARD_RE.search(desc):
            if _STMT_REFUND_CREDIT_RE.search(desc) or is_statement_payment_description(desc):
                inferred_credit = True
        is_credit = (
            amount < 0
            or bool(m.group(3))
            or suffix.startswith('C')
            or suffix == '+'
            or inferred_credit
        )
        lines.append(ParsedLine(txn_date=d, description=desc[:255], amount=abs(amount), is_credit=is_credit))
    return lines


def parse_card_payment(
    sender: str | None,
    subject: str | None,
    body: str | None,
) -> tuple[Decimal | None, str, str]:
    """Extract (amount, last4, institution) for a 'payment received on your credit card' alert email."""
    full = f'{subject}\n{clean_text(body)}'
    m = _AMOUNT_RE.search(full)
    return (to_decimal(m.group(1)) if m else None), parse_last4(full), detect_institution(sender, full)
