"""Credit-card statements: read PDFs, reconcile line items against alerts, track due dates.

Back-filling a month from its statement must never double count, so reconciliation is staged:

1. Rule match: same card (or a variant of it), amount within ₹1, date within 3 days, unambiguous.
2. AI match: lines left over that still have *plausible* candidates (renamed merchants, late
   postings, foreign-currency alerts, manual entries without a card) go to the model. A confident
   "same transaction" links them; a confident "new" adds them; anything uncertain is parked for
   review rather than risking a duplicate.
3. Lines with no plausible candidate at all are added straight away.

Statements themselves are de-duplicated by PDF hash, billing period and line overlap, so a
statement that arrives by email *and* is uploaded by hand is only reconciled once.
"""
import datetime
import difflib
import hashlib
import io
import itertools
import logging
import re
from collections import Counter, defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Max, Min, Q
from django.utils import timezone

from . import ai, crypto
from .analytics import INVESTMENT_CATEGORY
from .models import CardStatement, Expense, ExpenseCategory, PaymentSource, StatementLine
from .parsing import (
    ParsedLine, ParsedTransaction, is_statement_payment_description, normalize_merchant, parse_date,
    parse_emi_details, parse_statement_lines, parse_statement_summary, to_decimal,
)

logger = logging.getLogger(__name__)

DATE_TOLERANCE_DAYS = 3
AMOUNT_TOLERANCE = Decimal('1.00')
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 40
MAX_PDF_TEXT = 400_000
MAX_PDFS_PER_EMAIL = 3
REMINDER_DAYS = (5, 1, 0)

# Rule stage: accept the best candidate only when it is clearly the one.
RULE_SIMILARITY = 0.55
RULE_MARGIN = 0.25
SINGLE_CANDIDATE_SIMILARITY = 0.3
# AI stage: what counts as a plausible duplicate worth asking about.
LOOSE_DATE_DAYS = 10
LOOSE_AMOUNT_RATIO = Decimal('0.06')
MAX_AI_CANDIDATES = 5
AI_MATCH_CONFIDENCE = 0.8
AI_NEW_CONFIDENCE = 0.7
# Extraction / statement de-duplication.
REGEX_COVERAGE = 0.8
DUPLICATE_LINE_SHARE = 0.8

_DATE_LED_ROW = re.compile(
    r'^\s*(?:\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2}[-\s]?[A-Za-z]{3}[-\s,]+\d{2,4}|\d{1,2}[A-Za-z]{3}\d{2,4})\b'
)
_LINE_FIELDS = ['matched_expense', 'was_added', 'match_method', 'match_confidence', 'needs_review',
                'suggested_expense', 'match_reason']


class PdfPasswordRequired(Exception):
    pass


def pdf_text(data, password=''):
    """Extract text from a (possibly encrypted) PDF. Raises PdfPasswordRequired."""
    from contextlib import nullcontext
    import pypdf
    from pypdf import PdfReader

    apply_cfg = getattr(pypdf, 'apply_configuration', None)
    cfg_ctx = (
        apply_cfg(zlib_maximum_output_length=20 * 1024 * 1024)
        if callable(apply_cfg)
        else nullcontext()
    )

    with cfg_ctx:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(password or ''):
            raise PdfPasswordRequired()
        # Card statements are a few pages; cap both page count and extracted text size to bound work.
        chunks = []
        total_chars = 0
        for page in itertools.islice(reader.pages, MAX_PDF_PAGES):
            chunk = page.extract_text() or ''
            chunks.append(chunk)
            total_chars += len(chunk) + 1
            if total_chars >= MAX_PDF_TEXT:
                break
        return '\n'.join(chunks)[:MAX_PDF_TEXT]


def find_card(group, institution, last4):
    qs = PaymentSource.objects.filter(group=group, kind='CREDIT_CARD')
    if last4:
        card = qs.filter(last4=last4).first()
        if card:
            return card
    if institution:
        card = qs.filter(institution=institution, last4='').first()
        if card:
            return card
        cards = list(qs.filter(institution=institution))
        if len(cards) == 1:
            return cards[0]
    return None


def get_or_create_card(group, institution, last4, owner=None):
    card = find_card(group, institution, last4)
    if card:
        return card
    card, _ = PaymentSource.objects.get_or_create(
        group=group, kind='CREDIT_CARD', institution=institution or '', last4=last4 or '',
        defaults={'owner': owner, 'is_auto': True},
    )
    return card


def card_family_ids(card):
    """PaymentSource ids that may be this same physical card.

    Alerts and statements spell banks differently and some alerts omit the last 4 digits, so the
    same card can end up as several PaymentSource rows. Matching only on the exact row is what let
    statement lines duplicate expenses that were already recorded.
    """
    kinds = ('CREDIT_CARD', 'OTHER')
    q = Q(pk=card.pk)
    if card.last4:
        q |= Q(kind__in=kinds, last4=card.last4)
    if card.institution:
        stem = re.sub(r'\s+(Bank|Card)\b', '', card.institution, flags=re.I).strip()
        inst_q = Q(institution__iexact=card.institution)
        if stem and len(stem) >= 3:
            inst_q |= Q(institution__icontains=stem)
        q |= Q(kind__in=kinds, last4='') & inst_q
        if not card.last4:
            q |= Q(kind='CREDIT_CARD') & inst_q
    return set(PaymentSource.objects.filter(group_id=card.group_id).filter(q).values_list('pk', flat=True))


def _apply_summary(statement, summary) -> list[str]:
    changed: list[str] = []
    for field in ('statement_date', 'due_date', 'total_due', 'min_due', 'period_start', 'period_end'):
        value = getattr(summary, field)
        if value is not None and getattr(statement, field) is None:
            setattr(statement, field, value)
            changed.append(field)
    return changed


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def _ai_lines(text):
    out = []
    for row in ai.extract_statement_lines(text):
        d = parse_date(row.date)
        amount = to_decimal(str(row.amount))
        if d and amount:
            out.append(ParsedLine(txn_date=d, description=(row.description or '')[:255], amount=abs(amount),
                                  is_credit=bool(row.is_credit) or amount < 0))
    return out


def _lines_from_text(text):
    """Regex first; AI when regex finds nothing or clearly misses rows (multi-line layouts)."""
    lines = parse_statement_lines(text)
    date_rows = sum(1 for row in text.splitlines() if _DATE_LED_ROW.match(row))
    if lines and len(lines) >= REGEX_COVERAGE * date_rows:
        return lines
    ai_lines = _ai_lines(text)
    return ai_lines if len(ai_lines) > len(lines) else lines


# ---------------------------------------------------------------------------
# Statement-level de-duplication
# ---------------------------------------------------------------------------

def find_duplicate(statement, lines=None):
    """An already-parsed statement that is the same document / billing cycle as this one."""
    if statement.pdf_sha256:
        hit = CardStatement.objects.defer('pdf_blob').filter(
            group_id=statement.group_id, pdf_sha256=statement.pdf_sha256, status='PARSED'
        ).exclude(pk=statement.pk).first()
        if hit:
            return hit
    others = CardStatement.objects.defer('pdf_blob').filter(group_id=statement.group_id, status='PARSED').exclude(pk=statement.pk)
    family = others.filter(payment_source_id__in=card_family_ids(statement.payment_source))
    end = statement.period_end or statement.statement_date
    if end:
        hit = family.filter(Q(period_end=end) | Q(statement_date=end)).first()
        if hit:
            return hit
    if lines:
        keys = Counter((ln.txn_date, ln.amount, ln.is_credit) for ln in lines)
        lo, hi = min(ln.txn_date for ln in lines), max(ln.txn_date for ln in lines)
        candidates = list(family.filter(lines__txn_date__range=(lo, hi)).distinct()[:12])
        if candidates:
            lines_by_stmt: dict[int, Counter] = defaultdict(Counter)
            for stmt_id, txn_date, amount, is_credit in StatementLine.objects.filter(
                statement_id__in=[other.pk for other in candidates]
            ).order_by().values_list('statement_id', 'txn_date', 'amount', 'is_credit'):
                lines_by_stmt[stmt_id][(txn_date, amount, is_credit)] += 1
            threshold = DUPLICATE_LINE_SHARE * sum(keys.values())
            for other in candidates:
                theirs = lines_by_stmt.get(other.pk)
                if theirs and sum((keys & theirs).values()) >= threshold:
                    return other
    return None


def _mark_duplicate(statement, original):
    orig_updates: list[str] = []
    for field in ('due_date', 'total_due', 'min_due', 'period_start', 'period_end', 'statement_date'):
        if getattr(original, field) is None and getattr(statement, field) is not None:
            setattr(original, field, getattr(statement, field))
            orig_updates.append(field)
    if orig_updates:
        original.save(update_fields=orig_updates)
    statement.status = 'DUPLICATE'
    statement.duplicate_of = original
    statement.pdf_blob = None
    statement.save(update_fields=['status', 'duplicate_of', 'pdf_blob'])


def _absorb_shells(statement):
    """Retire totals-only / unreadable copies of this cycle so it is reminded and counted once."""
    end = statement.period_end or statement.statement_date
    if not end:
        bounds = statement.lines.aggregate(min_date=Min('txn_date'), max_date=Max('txn_date'))
        if bounds['min_date'] is not None and bounds['max_date'] is not None:
            statement.period_start = bounds['min_date']
            statement.period_end = bounds['max_date']
            statement.statement_date = statement.period_end
            statement.save(update_fields=['statement_date', 'period_start', 'period_end'])
            end = statement.period_end
    if not end:
        return
    shells = (CardStatement.objects.defer('pdf_blob')
              .filter(group_id=statement.group_id, status__in=('BODY_ONLY', 'FAILED'),
                      payment_source_id__in=card_family_ids(statement.payment_source))
              .filter(
                  Q(statement_date=end) | Q(period_end=end) |
                  Q(due_date=statement.due_date, due_date__isnull=False) |
                  Q(due_date__gte=end, due_date__lte=end + datetime.timedelta(days=35))
              )
              .exclude(pk=statement.pk))
    for shell in shells:
        if shell.is_paid and not statement.is_paid:
            statement.is_paid, statement.paid_at, statement.paid_amount = True, shell.paid_at, shell.paid_amount
            statement.save(update_fields=['is_paid', 'paid_at', 'paid_amount'])
        _mark_duplicate(shell, statement)


def read_pdf(statement, data, password=''):
    """Parse a statement PDF into lines + totals. Keeps the PDF if a password is needed."""
    if data:
        statement.pdf_sha256 = hashlib.sha256(data).hexdigest()
        duplicate = find_duplicate(statement)
        if duplicate:
            _mark_duplicate(statement, duplicate)
            return statement

    passwords = []
    if password:
        passwords.append(password)
    if statement.payment_source.statement_password:
        passwords.append(statement.payment_source.statement_password)
    other_fids = [fid for fid in card_family_ids(statement.payment_source) if fid != statement.payment_source_id]
    if other_fids:
        for fc in PaymentSource.objects.filter(pk__in=other_fids).exclude(statement_password_enc=''):
            pw = fc.statement_password
            if pw and pw not in passwords:
                passwords.append(pw)

    text = None
    if passwords:
        for pw in passwords:
            try:
                text = pdf_text(data, pw)
                break
            except PdfPasswordRequired:
                continue
            except Exception:
                logger.warning('Unexpected error unlocking statement PDF %s with saved password', statement.pk, exc_info=True)
                continue

    if text is None:
        try:
            text = pdf_text(data, '')
        except PdfPasswordRequired:
            statement.pdf_blob = crypto.encrypt_bytes(data)
            statement.status = 'NEEDS_PASSWORD'
            statement.save(update_fields=['pdf_sha256', 'pdf_blob', 'status'])
            return statement
        except Exception:
            logger.exception('Could not read statement PDF %s', statement.pk)
            statement.pdf_blob = crypto.encrypt_bytes(data)
            statement.status = 'FAILED'
            statement.save(update_fields=['pdf_sha256', 'pdf_blob', 'status'])
            return statement

    summary = parse_statement_summary('', '', text)
    summary_updates = _apply_summary(statement, summary)
    if summary.last4 and not statement.payment_source.last4:
        existing_card = find_card(
            statement.group, statement.payment_source.institution or summary.institution, summary.last4
        )
        if existing_card and existing_card.pk != statement.payment_source.pk:
            statement.payment_source = existing_card
            statement.save(update_fields=['payment_source'])
        else:
            statement.payment_source.last4 = summary.last4
            if summary.institution and not statement.payment_source.institution:
                statement.payment_source.institution = summary.institution
                statement.payment_source.save(update_fields=['last4', 'institution'])
            else:
                statement.payment_source.save(update_fields=['last4'])

    duplicate = find_duplicate(statement)
    lines = [] if duplicate else _lines_from_text(text)
    if not duplicate and lines:
        duplicate = find_duplicate(statement, lines)
    if duplicate:
        _mark_duplicate(statement, duplicate)
        return statement

    with transaction.atomic():
        statement.lines.all().delete()
        StatementLine.objects.bulk_create([
            StatementLine(statement=statement, txn_date=ln.txn_date, description=ln.description,
                          amount=ln.amount, is_credit=ln.is_credit)
            for ln in lines
        ])
        statement.line_count = len(lines)
        statement.status = 'PARSED' if lines else 'FAILED'
        # Preserve the encrypted PDF on FAILED parses so transient extraction/AI issues can be retried.
        statement.pdf_blob = None if lines else crypto.encrypt_bytes(data)
        save_fields = list(dict.fromkeys([*summary_updates, 'pdf_sha256', 'line_count', 'status', 'pdf_blob']))
        statement.save(update_fields=save_fields)
    if lines:
        _absorb_shells(statement)
        reconcile(statement)
    return statement


def retry_locked_statements(group, card=None):
    """Re-open password-locked PDFs once a password has been saved for their card or family."""
    qs = (CardStatement.objects.filter(group=group, status='NEEDS_PASSWORD', pdf_blob__isnull=False)
          .select_related('payment_source'))
    if card is not None:
        family_ids = card_family_ids(card)
        qs = qs.filter(payment_source_id__in=family_ids)
    opened = 0
    for st in qs:
        data = crypto.decrypt_bytes(st.pdf_blob)
        if not data:
            continue
        read_pdf(st, data)
        opened += st.status != 'NEEDS_PASSWORD'
    return opened


def retry_failed_statements(group, limit=5):
    """Retry recent FAILED statement PDFs that still have their encrypted pdf_blob stored."""
    if not ai.ai_available():
        return 0
    qs = (
        CardStatement.objects.filter(group=group, status='FAILED', pdf_blob__isnull=False)
        .select_related('payment_source')
        .order_by('-created_at')[:limit]
    )
    recovered = 0
    for st in qs:
        data = crypto.decrypt_bytes(st.pdf_blob)
        if not data:
            continue
        read_pdf(st, data)
        if st.status == 'PARSED':
            recovered += 1
    return recovered


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------

def _period(statement, lines=None):
    if statement.period_start and statement.period_end:
        return statement.period_start, statement.period_end
    if lines is None:
        lines = list(statement.lines.all())
    if lines:
        return min(ln.txn_date for ln in lines), max(ln.txn_date for ln in lines)
    end = statement.statement_date or statement.created_at.date()
    return end - datetime.timedelta(days=31), end


def _similarity(line_key, expense):
    key = expense.merchant_key or ''
    if not line_key or not key:
        return 0.0
    if len(key) >= 4 and (key in line_key or line_key in key):
        return 0.9
    return difflib.SequenceMatcher(None, line_key, key).ratio()


def _line_key(line):
    return normalize_merchant(line.description)[1]


def _rule_match(line, candidates, family):
    """Best amount+date candidate, or None when it is not clearly the one."""
    key = _line_key(line)
    scored = []
    for e in candidates:
        if abs(e.amount - line.amount) > AMOUNT_TOLERANCE:
            continue
        gap = abs((e.txn_date - line.txn_date).days)
        if gap > DATE_TOLERANCE_DAYS:
            continue
        sim = _similarity(key, e)
        score = sim + (1 - gap / (DATE_TOLERANCE_DAYS + 1)) + (1 if e.amount == line.amount else 0)
        scored.append((score, sim, e))
    if not scored:
        return None, 0.0
    scored.sort(key=lambda s: s[0], reverse=True)
    best_score, best_sim, best = scored[0]
    confidence = round(min(1.0, best_score / 3), 2)
    if len(scored) == 1:
        # Same card + same amount + same few days is decisive; a card-less entry also needs a name hint.
        if best.payment_source_id in family or best_sim >= SINGLE_CANDIDATE_SIMILARITY:
            return best, confidence
        return None, 0.0
    if best_sim >= RULE_SIMILARITY and best_score - scored[1][0] >= RULE_MARGIN:
        return best, confidence
    return None, 0.0


def _loose_candidates(line, candidates):
    """Plausible duplicates the rules could not settle: near amount or foreign currency, nearby date."""
    key = _line_key(line)
    window = max(AMOUNT_TOLERANCE, line.amount * LOOSE_AMOUNT_RATIO)
    ranked = []
    for e in candidates:
        gap = abs((e.txn_date - line.txn_date).days)
        if gap > LOOSE_DATE_DAYS:
            continue
        close = abs(e.amount - line.amount) <= window
        if not close and e.currency == 'INR':
            continue
        ranked.append((not close, -_similarity(key, e), gap, e))
    ranked.sort(key=lambda r: r[:3])
    return [r[3] for r in ranked[:MAX_AI_CANDIDATES]]


def _ai_item(line, candidates):
    return {
        'line_id': line.pk,
        'date': line.txn_date.isoformat(),
        'description': line.description,
        'amount': str(line.amount),
        'direction': 'CREDIT' if line.is_credit else 'DEBIT',
        'candidates': [
            {
                'expense_id': e.pk, 'date': e.txn_date.isoformat(), 'merchant': e.merchant,
                'raw': (e.merchant_raw or '')[:80], 'amount': str(e.amount), 'currency': e.currency,
                'channel': e.channel, 'recorded_from': e.source,
            }
            for e in candidates
        ],
    }


def _link(line, expense, method, confidence=None, reason=''):
    line.matched_expense = expense
    # Re-reading a statement re-finds the rows it added earlier; they still count as "added".
    line.was_added = expense.source == 'STATEMENT' and expense.statement_id == line.statement_id
    line.match_method = method
    line.match_confidence = confidence
    line.needs_review = False
    line.suggested_expense = None
    line.match_reason = (reason or '')[:255]
    line.save(update_fields=_LINE_FIELDS)

    exp_updates = []
    if not expense.payment_source_id:
        expense.payment_source = line.statement.payment_source
        exp_updates.append('payment_source')

    # Propagate EMI metadata discovered on the statement line onto matched alert expenses
    direction = 'CREDIT' if line.is_credit else 'DEBIT'
    emi = parse_emi_details(line.description, direction=direction)
    if emi['is_emi']:
        if not expense.is_emi:
            expense.is_emi = True
            exp_updates.append('is_emi')
        if emi['reference'] and not expense.emi_reference:
            expense.emi_reference = emi['reference']
            exp_updates.append('emi_reference')
        if emi['installment_num'] and not expense.emi_installment_num:
            expense.emi_installment_num = emi['installment_num']
            exp_updates.append('emi_installment_num')
        if emi['total_installments'] and not expense.emi_total_installments:
            expense.emi_total_installments = emi['total_installments']
            exp_updates.append('emi_total_installments')
        if emi['component'] and not expense.emi_component:
            expense.emi_component = emi['component']
            exp_updates.append('emi_component')

    if exp_updates:
        expense.save(update_fields=exp_updates)


def _add_line(statement, line, cats, method='', confidence=None, reason=''):
    from .anomaly import apply_flags
    from .services import build_expense

    card = statement.payment_source
    direction = 'CREDIT' if line.is_credit else 'DEBIT'
    emi = parse_emi_details(line.description, direction=direction)
    display, key = normalize_merchant(line.description)
    merchant = emi['merchant'] if (emi['is_emi'] and emi['merchant']) else (display or line.description)
    parsed = ParsedTransaction(
        amount=line.amount, direction=direction, txn_date=line.txn_date, merchant=merchant,
        merchant_raw=line.description, merchant_key=key, instrument='CREDIT_CARD', channel='CARD',
        institution=card.institution, last4=card.last4,
        is_emi=emi['is_emi'], emi_reference=emi['reference'], emi_installment_num=emi['installment_num'],
        emi_total_installments=emi['total_installments'], emi_component=emi['component'],
    )
    expense, created = build_expense(
        statement.group, parsed, source='STATEMENT', member=card.owner, statement=statement,
        dedupe_key=f'st:{statement.pk}:{line.pk}', cats=cats,
    )
    if created:
        expense.payment_source = card
        expense.notes = 'Found on card statement — no email alert was received'
        expense.save(update_fields=['payment_source', 'notes'])
        apply_flags(expense)
    line.matched_expense = expense
    line.was_added = True
    line.match_method = method
    line.match_confidence = confidence
    line.needs_review = False
    line.suggested_expense = None
    line.match_reason = (reason or '')[:255]
    line.save(update_fields=_LINE_FIELDS)
    return int(created)


def _park(line, suggestion, verdict):
    line.matched_expense = None
    line.was_added = False
    line.match_method = ''
    line.needs_review = True
    line.suggested_expense = suggestion
    line.match_confidence = verdict.confidence if verdict else None
    line.match_reason = ((verdict.reason if verdict and verdict.reason else '')
                         or 'Looks like an expense already recorded — confirm before adding')[:255]
    line.save(update_fields=_LINE_FIELDS)


def _refresh_counts(statement):
    counts = statement.lines.aggregate(
        total=Count('id'),
        added=Count('id', filter=Q(was_added=True)),
        matched=Count('id', filter=Q(matched_expense__isnull=False, was_added=False)),
        review=Count('id', filter=Q(needs_review=True)),
    )
    statement.line_count = counts['total']
    statement.added_count = counts['added']
    statement.matched_count = counts['matched']
    statement.review_count = counts['review']
    statement.save(update_fields=['line_count', 'added_count', 'matched_count', 'review_count'])


@transaction.atomic
def reconcile(statement):
    """Match statement lines to recorded expenses and add only what is genuinely missing.

    Idempotent: lines already linked are left alone; unmatched and review lines are re-evaluated.
    Returns (matched_count, added_this_run).
    """
    from .services import categories_by_name

    card = statement.payment_source
    family = card_family_ids(card)
    lines = list(statement.lines.all())
    start, end = _period(statement, lines=lines)
    claimed = set(StatementLine.objects.filter(statement__group=statement.group, matched_expense__isnull=False)
                  .exclude(statement=statement).exclude(statement__status='DUPLICATE').values_list('matched_expense_id', flat=True))
    used = claimed | {ln.matched_expense_id for ln in lines if ln.matched_expense_id}
    window = datetime.timedelta(days=LOOSE_DATE_DAYS)
    pool = [
        e for e in Expense.objects.filter(
            group=statement.group, is_deleted=False,
            txn_date__gte=start - window, txn_date__lte=end + window,
        ).filter(Q(payment_source_id__in=family) | Q(payment_source__isnull=True))
        if e.pk not in claimed
    ]
    cats = categories_by_name(statement.group)
    added = 0

    def free(direction):
        return [e for e in pool if e.direction == direction and e.pk not in used]

    # Pass 1 — deterministic matches for every line first, so ordering can't steal a match.
    todo = []
    for line in lines:
        if line.matched_expense_id:
            continue
        if line.is_credit and _is_payment(line.description):
            if line.match_method != 'SKIP' or line.needs_review:
                line.match_method, line.needs_review, line.suggested_expense = 'SKIP', False, None
                line.save(update_fields=_LINE_FIELDS)
            continue

        if line.is_credit:
            # Check if this refund credit matches an existing CREDIT expense (e.g. from refund email)
            c_match, c_conf = _rule_match(line, free('CREDIT'), family)
            if c_match:
                used.add(c_match.pk)
                _link(line, c_match, 'RULE', c_conf)
                if not c_match.refund_of_id:
                    d_cand = _find_refund_debit(line, free('DEBIT'), family)
                    if d_cand:
                        c_match.refund_of = d_cand
                        c_match.save(update_fields=['refund_of'])
                        d_cand.refunded_amount = min(
                            d_cand.amount,
                            (d_cand.refunded_amount or Decimal('0.00')) + line.amount,
                        )
                        d_cand.refund_date = line.txn_date
                        d_cand.save(update_fields=['refunded_amount', 'refund_date'])
                continue

            # Directly look for the matching purchase (DEBIT)
            d_match = _find_refund_debit(line, free('DEBIT'), family)
            if d_match:
                d_match.refunded_amount = min(
                    d_match.amount,
                    (d_match.refunded_amount or Decimal('0.00')) + line.amount,
                )
                d_match.refund_date = line.txn_date
                d_match.save(update_fields=['refunded_amount', 'refund_date'])
                line.matched_expense = d_match
                line.was_added = False
                line.match_method = 'RULE'
                line.match_confidence = 0.95
                line.match_reason = f'Refund for {d_match.merchant} on {d_match.txn_date}'[:255]
                line.needs_review = False
                line.suggested_expense = None
                line.save(update_fields=_LINE_FIELDS)
                continue

        direction = 'CREDIT' if line.is_credit else 'DEBIT'
        match, confidence = _rule_match(line, free(direction), family)
        if match:
            used.add(match.pk)
            _link(line, match, 'RULE', confidence)
        else:
            todo.append(line)

    # Pass 2 — leftovers: add the clearly new, ask AI about plausible duplicates.
    pending = []
    for line in todo:
        candidates = _loose_candidates(line, free('CREDIT' if line.is_credit else 'DEBIT'))
        if candidates:
            pending.append((line, candidates))
        else:
            added += _add_line(statement, line, cats)

    verdicts = ai.match_statement_lines([_ai_item(ln, cands) for ln, cands in pending]) if pending else {}
    for line, candidates in pending:
        verdict = verdicts.get(line.pk)
        available = [e for e in candidates if e.pk not in used]
        if verdict and verdict.expense_id and verdict.confidence >= AI_MATCH_CONFIDENCE:
            match = next((e for e in available if e.pk == verdict.expense_id), None)
            if match:
                used.add(match.pk)
                _link(line, match, 'AI', verdict.confidence, verdict.reason)
                continue
        if verdict and verdict.expense_id is None and verdict.confidence >= AI_NEW_CONFIDENCE:
            added += _add_line(statement, line, cats, 'AI', verdict.confidence, verdict.reason)
            continue
        if not available:
            added += _add_line(statement, line, cats)
            continue
        suggestion = next((e for e in available if verdict and e.pk == verdict.expense_id), available[0])
        _park(line, suggestion, verdict)

    _refresh_counts(statement)
    return statement.matched_count, added


def _find_refund_debit(line, debits, family):
    """Find the original DEBIT purchase that corresponds to this credit/refund line."""
    line_key = _line_key(line)
    norm_disp, norm_key = normalize_merchant(line.description)
    clean_desc = (line.description or '').lower()

    # Pass 1: exact amount and matching merchant
    for d in debits:
        if d.amount != line.amount:
            continue
        sim = _similarity(line_key, d)
        d_m = (d.merchant or '').lower()
        if (
            sim >= 0.6
            or (norm_key and norm_key in (d.merchant_key or ''))
            or (d.merchant_key and d.merchant_key in norm_key)
            or (d_m and d_m in clean_desc)
            or (norm_disp and norm_disp.lower() in d_m)
        ):
            return d

    # Pass 2: partial refund (debit amount >= line amount) with strong merchant match within 60 days
    for d in debits:
        if d.amount < line.amount:
            continue
        sim = _similarity(line_key, d)
        d_m = (d.merchant or '').lower()
        if (
            (sim >= 0.85 or (norm_key and norm_key == d.merchant_key) or (d_m and d_m in clean_desc))
            and abs((line.txn_date - d.txn_date).days) <= 60
        ):
            return d

    return None


def reconcile_refunds(group, since_days=None):
    """Pair unmatched CREDIT expenses (refunds/returns) with their original DEBIT purchases."""
    credits_qs = (
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='CREDIT',
            refund_of__isnull=True,
            paired_expense__isnull=True,
        )
        .exclude(
            Q(category__name=INVESTMENT_CATEGORY)
            | Q(category__kind='TRANSFER')
            | Q(category__name='Credit Card Payment')
        )
        .select_related('payment_source')
    )
    if since_days is not None:
        credits_qs = credits_qs.filter(txn_date__gte=timezone.localdate() - datetime.timedelta(days=since_days))

    eligible_credits = [
        c for c in credits_qs
        if not _is_payment(c.merchant_raw or c.merchant or c.email_subject)
    ]
    if not eligible_credits:
        return 0

    min_date = min(c.txn_date for c in eligible_credits) - datetime.timedelta(days=90)
    max_date = max(c.txn_date for c in eligible_credits) + datetime.timedelta(days=30)
    debits = list(
        Expense.objects.filter(
            group=group,
            is_deleted=False,
            direction='DEBIT',
            txn_date__gte=min_date,
            txn_date__lte=max_date,
        )
    )
    if not debits:
        return 0

    debit_entries = [
        (d, d.merchant_key or normalize_merchant(d.merchant or d.merchant_raw)[1], (d.merchant or '').lower())
        for d in debits
    ]
    family_cache = {}
    updated_credits = []
    updated_debits = {}
    linked = 0

    for c in eligible_credits:
        family = None
        if c.payment_source_id:
            family = family_cache.get(c.payment_source_id)
            if family is None:
                family = card_family_ids(c.payment_source)
                family_cache[c.payment_source_id] = family

        lo = c.txn_date - datetime.timedelta(days=90)
        hi = c.txn_date + datetime.timedelta(days=30)
        c_key = c.merchant_key or normalize_merchant(c.merchant or c.merchant_raw)[1]
        c_m = (c.merchant or '').lower()
        best_debit = None
        for d, d_key, d_m in debit_entries:
            if d.txn_date < lo or d.txn_date > hi:
                continue
            if family is not None and d.payment_source_id is not None and d.payment_source_id not in family:
                continue
            rem = d.amount - (d.refunded_amount or Decimal('0.00'))
            if rem < c.amount:
                continue
            sim = 1.0 if (c_key and d_key and (c_key == d_key or c_key in d_key or d_key in c_key)) else 0.0
            if sim < 0.6 and c_m and d_m and (c_m in d_m or d_m in c_m):
                sim = 0.8
            if sim >= 0.6:
                if rem == c.amount:
                    best_debit = d
                    break
                elif rem >= c.amount and not best_debit:
                    best_debit = d

        if best_debit:
            c.refund_of = best_debit
            best_debit.refunded_amount = min(
                best_debit.amount,
                (best_debit.refunded_amount or Decimal('0.00')) + c.amount,
            )
            best_debit.refund_date = c.txn_date
            updated_credits.append(c)
            updated_debits[best_debit.pk] = best_debit
            linked += 1

    if updated_credits:
        Expense.objects.bulk_update(updated_credits, ['refund_of'])
    if updated_debits:
        Expense.objects.bulk_update(list(updated_debits.values()), ['refunded_amount', 'refund_date'])

    return linked


@transaction.atomic
def resolve_line(line, action):
    """Human decision on a parked line: 'link' to the suggested expense, or 'add' it as new."""
    from .services import categories_by_name

    statement = line.statement
    if action == 'link':
        target = line.suggested_expense
        if (not target or target.is_deleted
                or StatementLine.objects.filter(matched_expense=target).exclude(pk=line.pk).exists()):
            return False
        _link(line, target, 'USER', 1.0, 'Confirmed as the same transaction')
    elif action == 'add':
        _add_line(statement, line, categories_by_name(statement.group), 'USER', 1.0,
                  'Confirmed as a separate transaction')
    else:
        return False
    _refresh_counts(statement)
    return True


def _is_payment(description):
    return is_statement_payment_description(description)


def ingest_statement_email(group, account, message_id, sender, subject, body, pdfs, fetch_pdf):
    """Create a CardStatement from a statement email. fetch_pdf(descriptor) -> bytes."""
    summary = parse_statement_summary(sender, subject, body)
    card = get_or_create_card(group, summary.institution, summary.last4, owner=account.user)

    # If a totals-only notification (e.g. HDFC "New smart statement is here" without a PDF) arrives
    # for a cycle we already have, enrich the existing statement instead of creating a duplicate row.
    if not pdfs and not CardStatement.objects.filter(group=group, gmail_message_id=message_id).exists():
        family = card_family_ids(card)
        existing_qs = CardStatement.objects.defer('pdf_blob').filter(
            group=group,
            payment_source_id__in=family,
            status__in=('PARSED', 'BODY_ONLY'),
        )
        cycle_q = Q()
        if summary.statement_date:
            cycle_q |= Q(statement_date=summary.statement_date) | Q(period_end=summary.statement_date)
        if summary.due_date:
            cycle_q |= Q(
                due_date__gte=summary.due_date - datetime.timedelta(days=4),
                due_date__lte=summary.due_date + datetime.timedelta(days=4),
            )
        if cycle_q:
            existing = existing_qs.filter(cycle_q).order_by('-line_count', '-id').first()
            if existing:
                changed = _apply_summary(existing, summary)
                if changed:
                    existing.save(update_fields=changed)
                return existing

    statement, created = CardStatement.objects.get_or_create(
        group=group, gmail_message_id=message_id,
        defaults={'payment_source': card, 'gmail_account': account},
    )
    if not created and statement.status in ('PARSED', 'DUPLICATE'):
        return statement
    changed = _apply_summary(statement, summary)
    if changed:
        statement.save(update_fields=changed)
    for pdf in pdfs[:MAX_PDFS_PER_EMAIL]:
        try:
            data = fetch_pdf(pdf)
        except Exception:
            logger.exception('Could not download statement PDF for %s', message_id)
            continue
        if data and len(data) <= MAX_PDF_BYTES:
            read_pdf(statement, data)
            if statement.status in ('PARSED', 'DUPLICATE', 'NEEDS_PASSWORD'):
                break
    if statement.status == 'BODY_ONLY':
        duplicate = find_duplicate(statement)
        if duplicate:
            _mark_duplicate(statement, duplicate)
    return statement


def record_card_payment(group, amount, last4, institution, paid_on):
    """Mark the latest unpaid statement of the card as paid when a payment-received email arrives."""
    card = find_card(group, institution, last4)
    if not card or not amount:
        return None
    statement = (CardStatement.objects.defer('pdf_blob').filter(group=group, payment_source_id__in=card_family_ids(card), is_paid=False)
                 .exclude(status='DUPLICATE')
                 .order_by('-statement_date', '-created_at').first())
    if not statement:
        return None
    current_paid = (statement.paid_amount or Decimal('0')) + amount
    statement.paid_amount = current_paid
    target = statement.total_due or statement.min_due or Decimal('0')
    if not target or current_paid >= target - AMOUNT_TOLERANCE:
        statement.is_paid = True
        statement.paid_at = paid_on
        statement.save(update_fields=['is_paid', 'paid_at', 'paid_amount'])
    else:
        statement.save(update_fields=['paid_amount'])
    return statement


def due_reminders(group, today=None):
    """Unpaid statements due within the reminder window that haven't been reminded today."""
    today = today or timezone.localdate()
    out = []
    for st in (CardStatement.objects.defer('pdf_blob').filter(group=group, is_paid=False, due_date__isnull=False,
                                            due_date__gte=today - datetime.timedelta(days=3))
               .exclude(status='DUPLICATE')
               .select_related('payment_source')):
        days_left = (st.due_date - today).days
        if (days_left in REMINDER_DAYS or days_left < 0) and st.reminder_sent_on != today:
            out.append((st, days_left))
    return out


def _statement_family_ids(card: PaymentSource, all_sources: list[PaymentSource]) -> set[int]:
    """In-memory equivalent of card_family_ids(card) unioned with any source matching card.last4."""
    kinds = ('CREDIT_CARD', 'OTHER')
    stem = re.sub(r'\s+(Bank|Card)\b', '', card.institution, flags=re.I).strip().lower() if card.institution else ''
    inst_low = (card.institution or '').lower()
    ids = {card.pk}
    for s in all_sources:
        if s.pk == card.pk:
            continue
        if card.last4 and s.last4 == card.last4:
            ids.add(s.pk)
            continue
        if inst_low:
            s_inst = (s.institution or '').lower()
            inst_match = (s_inst == inst_low) or (len(stem) >= 3 and stem in s_inst)
            if inst_match and (
                (s.kind in kinds and s.last4 == '')
                or (not card.last4 and s.kind == 'CREDIT_CARD')
            ):
                ids.add(s.pk)
    return ids


def auto_track_statement_payments(group, since_days=60):
    """Automatically track and reconcile credit card bill payments against statements.

    Handles:
    - Full payments: automatically marks statement as paid (is_paid=True).
    - Multi-part / partial payments: tracks paid_amount and remaining due.
    - Excludes merchant refunds on the card from payment totals.
    - Heals twin bank/UPI debits across both exact and CC cashback/reward deltas, persisting ``paired_expense``.
    - Preserves ``record_card_payment`` tracking when no ``Expense`` credit rows exist yet.
    """
    from .ingestion import (
        EXACT_AMOUNT_TOLERANCE,
        SETTLE_WINDOW_DAYS,
        cc_cashback_cap,
        is_card_refund_credit,
        is_cc_bill_debit_eligible,
        is_known_retail_merchant,
        is_strong_cc_expense,
        match_cc_bill_delta,
        upgrade_paired_cc_debit,
    )

    today_date = timezone.localdate()
    cutoff = today_date - datetime.timedelta(days=since_days)
    statements = list(
        CardStatement.objects.defer('pdf_blob').filter(
            group=group,
            total_due__isnull=False,
            total_due__gt=0,
        )
        .filter(Q(is_paid=False) | Q(created_at__date__gte=cutoff))
        .exclude(status='DUPLICATE')
        .select_related('payment_source')
    )
    if not statements:
        return

    cc_payment_cat = ExpenseCategory.objects.filter(group=group, name='Credit Card Payment').first()
    all_sources = list(PaymentSource.objects.filter(group=group))

    stmt_windows: list[tuple[CardStatement, datetime.date, datetime.date]] = []
    for st in statements:
        if not st.payment_source_id:
            continue
        start_date = (st.statement_date - datetime.timedelta(days=5)) if st.statement_date else (
            st.due_date - datetime.timedelta(days=45) if st.due_date else (today_date - datetime.timedelta(days=60))
        )
        end_date = max(today_date, (st.due_date + datetime.timedelta(days=45)) if st.due_date else today_date)
        stmt_windows.append((st, start_date, end_date))
    if not stmt_windows:
        return

    min_start = min(s for _, s, _ in stmt_windows)
    max_end = max(e for _, _, e in stmt_windows)
    settle_delta = datetime.timedelta(days=SETTLE_WINDOW_DAYS)

    all_credits = list(
        Expense.objects.filter(
            group=group,
            direction='CREDIT',
            txn_date__gte=min_start,
            txn_date__lte=max_end,
            is_deleted=False,
            refund_of__isnull=True,
        ).select_related('category', 'payment_source', 'paired_expense')
    )
    all_debits = list(
        Expense.objects.filter(
            group=group,
            direction='DEBIT',
            txn_date__gte=min_start - settle_delta,
            txn_date__lte=max_end + settle_delta,
            is_deleted=False,
        ).select_related('category', 'payment_source')
    )

    already_paired_debit_ids = {
        c.paired_expense_id
        for c in all_credits
        if c.paired_expense_id and c.paired_expense and not c.paired_expense.is_deleted
    }
    now = timezone.now()
    modified_expenses: dict[int, Expense] = {}
    modified_statements: list[CardStatement] = []

    for st, start_date, end_date in stmt_windows:
        card = st.payment_source
        family_ids = _statement_family_ids(card, all_sources)

        card_credits = [
            c for c in all_credits
            if c.payment_source_id in family_ids
            and start_date <= c.txn_date <= end_date
            and not is_card_refund_credit(c)
        ]

        for c in card_credits:
            c_changed = False
            if not c.merchant or c.merchant in ('Unknown merchant', 'Unknown'):
                c.merchant = 'Credit Card Bill Payment'
                c_changed = True
            if (
                cc_payment_cat
                and c.category_source != 'USER'
                and (c.category is None or c.category.name == 'Transfers')
            ):
                c.category = cc_payment_cat
                c_changed = True

            # Heal already-paired debit if needed, or find & link twin debit (exact or CC cashback delta)
            twin_debit = (
                c.paired_expense
                if (c.paired_expense_id and c.paired_expense and not c.paired_expense.is_deleted)
                else None
            )
            if twin_debit is None:
                scored_twins = []
                lo_dt = c.txn_date - settle_delta
                hi_dt = c.txn_date + settle_delta
                for d in all_debits:
                    if d.pk in already_paired_debit_ids or d.currency != c.currency:
                        continue
                    if d.txn_date < lo_dt or d.txn_date > hi_dt:
                        continue
                    if d.payment_source_id and c.payment_source_id and d.payment_source_id == c.payment_source_id:
                        continue
                    strong_cc = is_strong_cc_expense(d)
                    if not is_cc_bill_debit_eligible(d, strong_cc=strong_cc):
                        continue
                    is_retail = (not strong_cc) and is_known_retail_merchant(d)
                    gap = abs((d.txn_date - c.txn_date).days)
                    diff = c.amount - d.amount
                    if abs(diff) <= EXACT_AMOUNT_TOLERANCE:
                        if is_retail and not (d.category_id is None or d.category.kind == 'TRANSFER'):
                            continue
                        scored_twins.append((0 if strong_cc else 1, abs(diff), gap, d.pk, d))
                    elif not is_retail:
                        is_transfer_debit = bool(d.category_id and d.category.kind == 'TRANSFER')
                        ok, abs_delta = match_cc_bill_delta(
                            d.amount,
                            c.amount,
                            gap_days=gap,
                            strong_cc=strong_cc,
                            channel=d.channel,
                            is_transfer_debit=is_transfer_debit,
                        )
                        if ok:
                            scored_twins.append((2 if strong_cc else 3, abs_delta, gap, d.pk, d))
                if scored_twins:
                    scored_twins.sort(key=lambda item: item[:4])
                    twin_debit = scored_twins[0][4]
                    c.paired_expense = twin_debit
                    c_changed = True
                    already_paired_debit_ids.add(twin_debit.pk)

            if c_changed:
                c.updated_at = now
                modified_expenses[c.pk] = c

            if twin_debit and cc_payment_cat and upgrade_paired_cc_debit(
                twin_debit, cc_payment_cat, source_tag='MATCH', confidence=1.0, now=now
            ):
                modified_expenses[twin_debit.pk] = twin_debit

        total_paid = sum((c.amount for c in card_credits), Decimal('0.00'))

        # Also count unpaired debits explicitly referencing this card's last4 under Credit Card Payment / Transfers
        if card.last4:
            l4_low = card.last4.lower()
            for d in all_debits:
                if (
                    d.pk in already_paired_debit_ids
                    or d.txn_date < start_date
                    or d.txn_date > end_date
                    or not (d.category_id and d.category and d.category.name in ('Credit Card Payment', 'Transfers'))
                    or l4_low not in (d.merchant_raw or '').lower()
                ):
                    continue
                if not any(
                    abs(c.amount - d.amount) <= EXACT_AMOUNT_TOLERANCE
                    or (Decimal('0.00') < (c.amount - d.amount) <= cc_cashback_cap(c.amount))
                    for c in card_credits
                ):
                    total_paid += d.amount

        # Preserve record_card_payment() values when no Expense payment rows exist yet.
        if total_paid > Decimal('0.00'):
            target_paid = total_paid >= (st.total_due - EXACT_AMOUNT_TOLERANCE)
            latest_date = max((c.txn_date for c in card_credits), default=None)
            st_changed = False
            if st.paid_amount != total_paid:
                st.paid_amount = total_paid
                st_changed = True
            if target_paid and not st.is_paid:
                st.is_paid = True
                st.paid_at = latest_date or st.paid_at or today_date
                st_changed = True
            elif not target_paid and st.is_paid:
                st.is_paid = False
                st.paid_at = None
                st_changed = True
            if st_changed:
                modified_statements.append(st)

    if modified_expenses:
        Expense.objects.bulk_update(
            list(modified_expenses.values()),
            [
                'merchant', 'category', 'category_source', 'category_confidence',
                'paired_expense', 'review_reason', 'is_flagged', 'flag_reasons', 'updated_at',
            ],
        )
    if modified_statements:
        CardStatement.objects.bulk_update(modified_statements, ['paid_amount', 'is_paid', 'paid_at'])


def run_post_statement_pipeline(
    group,
    since: datetime.date | None = None,
    *,
    statement: CardStatement | None = None,
    has_new_expenses: bool = True,
    reconcile_subs: bool = False,
    mark_upi_triage: bool = False,
    track_payments: bool = True,
) -> dict:
    """Run the shared post-ingest / post-statement settlement, payment-tracking & AI pipeline.

    Returns a summary dict with keys:
    ``refunds_linked``, ``subs_linked``, ``settled_ids``, ``upi_triaged``, ``ai_categorised``.
    """
    from .categories import ai_categorise_pending, mark_ambiguous_upi_pending
    from .ingestion import settle_internal_movements
    from .subscriptions import reconcile_manual_subscriptions

    if since is None:
        today = timezone.localdate()
        if statement is not None:
            fallback = today - datetime.timedelta(days=45)
            anchor = statement.period_start or statement.statement_date
            since = min(fallback, anchor - datetime.timedelta(days=10)) if anchor else fallback
        else:
            since = today - datetime.timedelta(days=60)
    elif isinstance(since, datetime.datetime):
        since = since.date()

    refunds_linked = reconcile_refunds(group) if has_new_expenses else 0
    subs_linked = reconcile_manual_subscriptions(group, since=since) if reconcile_subs else 0
    settled_ids = settle_internal_movements(group, since)
    if track_payments:
        auto_track_statement_payments(group)
    upi_triaged = mark_ambiguous_upi_pending(group, since_date=since) if mark_upi_triage else 0
    ai_categorised = ai_categorise_pending(group) if has_new_expenses else 0
    return {
        'refunds_linked': refunds_linked,
        'subs_linked': subs_linked,
        'settled_ids': settled_ids,
        'upi_triaged': upi_triaged,
        'ai_categorised': ai_categorised,
    }


def upcoming_dues(group, today=None, horizon_days=21):
    today = today or timezone.localdate()
    dues = list(
        CardStatement.objects.defer('pdf_blob').filter(
            group=group, is_paid=False, due_date__isnull=False,
            due_date__gte=today - datetime.timedelta(days=30),
            due_date__lte=today + datetime.timedelta(days=horizon_days),
        ).exclude(status='DUPLICATE').select_related('payment_source').order_by('due_date')
    )
    for st in dues:
        tot = st.total_due or st.min_due or Decimal('0.00')
        paid = st.paid_amount or Decimal('0.00')
        st.remaining_due = max(Decimal('0.00'), tot - paid)
        st.is_partial = paid > Decimal('0.00') and st.remaining_due > Decimal('0.00')
    return dues
