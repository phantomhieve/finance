"""Credit card statement register, PDF upload/unlock, reconciliation, dismissal, and line resolution views."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import hashlib
import sys

from django.contrib import messages
from django.db.models import BooleanField, Case, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from pftracker.utils import safe_redirect

from .. import crypto
from ..forms import StatementUploadForm
from ..models import CardStatement, PaymentSource, StatementLine
from ..parsing import brand_category, normalize_merchant
from ..services import INVESTMENT_CATEGORY
from ..statements import (
    read_pdf as _default_read_pdf,
    reconcile,
    resolve_line,
    run_post_statement_pipeline,
)
from ._common import (
    _STATEMENT_LOCKOUT_SECONDS,
    _clear_unlock_lockout,
    _form_errors,
    _group,
    _hides_investments,
    _record_unlock_failure,
    _require_expenses,
    _unlock_lockout_remaining,
)


def _is_investment_statement_line(line: StatementLine) -> bool:
    """Return True when a StatementLine is linked to or describes an Investments transaction."""
    for exp in (line.matched_expense, line.suggested_expense):
        if exp is not None and exp.category_id and exp.category and exp.category.name == INVESTMENT_CATEGORY:
            return True
    if line.matched_expense_id is None and line.suggested_expense_id is None:
        _, desc_key = normalize_merchant(line.description)
        if brand_category(desc_key, line.description) == INVESTMENT_CATEGORY:
            return True
    return False


def _visible_statement_counts(lines: list[StatementLine]) -> tuple[int, int, int, int]:
    """Compute (line_count, matched_count, added_count, review_count) from visible lines."""
    total = len(lines)
    added = sum(1 for ln in lines if ln.was_added)
    matched = sum(1 for ln in lines if ln.matched_expense_id and not ln.was_added)
    review = sum(1 for ln in lines if ln.needs_review)
    return total, matched, added, review


def _apply_masked_statement_counts(statement: CardStatement, visible_lines: list[StatementLine]) -> None:
    """Override displayed statement counters in memory only (never saved to DB) for ACCOUNT_HOLDER."""
    total, matched, added, review = _visible_statement_counts(visible_lines)
    statement.line_count = total
    statement.matched_count = matched
    statement.added_count = added
    statement.review_count = review


def _load_visible_lines_for_statement(statement: CardStatement, *, hide_inv: bool) -> list[StatementLine]:
    lines = list(
        statement.lines.select_related(
            'matched_expense', 'matched_expense__category',
            'suggested_expense', 'suggested_expense__category',
        )
    )
    if not hide_inv:
        return lines
    return [ln for ln in lines if not _is_investment_statement_line(ln)]


def _read_pdf(statement, data, password=''):
    """Resolve through expenses.views so tests patching expenses.views.read_pdf work."""
    pkg = sys.modules.get('expenses.views')
    fn = getattr(pkg, 'read_pdf', _default_read_pdf) if pkg else _default_read_pdf
    return fn(statement, data, password)


@_require_expenses
def statements_list(request):
    group = _group(request)
    hide_inv = _hides_investments(request)
    all_statements = list(CardStatement.objects.defer('pdf_blob').filter(group=group).select_related('payment_source'))
    if hide_inv:
        parsed_ids = [st.pk for st in all_statements if st.status == 'PARSED']
        lines_by_stmt: dict[int, list[StatementLine]] = defaultdict(list)
        if parsed_ids:
            for ln in StatementLine.objects.filter(statement_id__in=parsed_ids).select_related(
                'matched_expense', 'matched_expense__category',
                'suggested_expense', 'suggested_expense__category',
            ):
                if not _is_investment_statement_line(ln):
                    lines_by_stmt[ln.statement_id].append(ln)
        for st in all_statements:
            if st.status == 'PARSED':
                _apply_masked_statement_counts(st, lines_by_stmt.get(st.pk, []))
    duplicate_count = sum(1 for st in all_statements if st.status == 'DUPLICATE')
    return render(request, 'expenses/statements.html', {
        'statements': all_statements,
        'duplicate_count': duplicate_count,
        'active_statements_count': len(all_statements) - duplicate_count,
        'cards': PaymentSource.objects.filter(group=group, kind='CREDIT_CARD'),
        'upload_form': StatementUploadForm(group=group),
        'today': timezone.localdate(),
    })


@_require_expenses
def statement_detail(request, pk):
    group = _group(request)
    hide_inv = _hides_investments(request)
    statement = get_object_or_404(
        CardStatement.objects.defer('pdf_blob')
        .annotate(
            has_pdf_blob=Case(
                When(pdf_blob__isnull=False, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .select_related('payment_source', 'duplicate_of'),
        pk=pk,
        group=group,
    )
    lines = _load_visible_lines_for_statement(statement, hide_inv=hide_inv)
    if hide_inv and statement.status == 'PARSED':
        _apply_masked_statement_counts(statement, lines)
    debits = [ln for ln in lines if not ln.is_credit]
    payments = [ln for ln in lines if ln.is_credit and ln.match_method == 'SKIP']
    refunds = [ln for ln in lines if ln.is_credit and ln.match_method != 'SKIP']
    total_debits = sum((ln.amount for ln in debits), Decimal('0.00'))
    total_payments = sum((ln.amount for ln in payments), Decimal('0.00'))
    total_refunds = sum((ln.amount for ln in refunds), Decimal('0.00'))
    math = {
        'total_debits': total_debits,
        'debit_count': len(debits),
        'total_payments': total_payments,
        'payment_count': len(payments),
        'total_refunds': total_refunds,
        'refund_count': len(refunds),
        'net_new_spends': total_debits - total_refunds,
    }
    return render(request, 'expenses/statement_detail.html', {
        'statement': statement,
        'has_pdf_blob': statement.has_pdf_blob,
        'lines': lines,
        'math': math,
        'today': timezone.localdate(),
    })


@_require_expenses
@require_POST
def statement_upload(request):
    group = _group(request)
    form = StatementUploadForm(request.POST, request.FILES, group=group)
    if not form.is_valid():
        messages.error(request, 'Could not upload statement — ' + _form_errors(form))
        return redirect('expenses_statements')
    card = form.cleaned_data['payment_source']
    password = form.cleaned_data.get('password', '')
    pdf_bytes = form.cleaned_data['pdf'].read()
    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest() if pdf_bytes else ''
    existing_locked = (
        CardStatement.objects.defer('pdf_blob')
        .filter(group=group, pdf_sha256=pdf_sha256, status='NEEDS_PASSWORD')
        .order_by('-created_at')
        .first()
        if pdf_sha256
        else None
    )
    if existing_locked is not None:
        remaining = _unlock_lockout_remaining(existing_locked.pk, request.user.pk, request=request)
        if remaining:
            messages.error(
                request,
                f'Too many failed PDF password attempts. Try again in {remaining // 60}m {remaining % 60}s.',
            )
            return redirect('expenses_statement_detail', pk=existing_locked.pk)
        statement = existing_locked
    else:
        statement = CardStatement.objects.create(group=group, payment_source=card, pdf_sha256=pdf_sha256)

    _read_pdf(statement, pdf_bytes, password)
    if statement.status == 'NEEDS_PASSWORD':
        if (password or existing_locked is not None) and _record_unlock_failure(
            statement.pk, request.user.pk, request=request
        ):
            messages.error(
                request,
                f'Too many failed PDF password attempts. Locked for {_STATEMENT_LOCKOUT_SECONDS // 60} minutes.',
            )
            return redirect('expenses_statement_detail', pk=statement.pk)
    else:
        _clear_unlock_lockout(statement.pk, request.user.pk, request=request)
        if password and form.cleaned_data.get('save_password') and statement.status == 'PARSED':
            card.statement_password = password
            card.save(update_fields=['statement_password_enc'])
        if statement.status == 'PARSED':
            run_post_statement_pipeline(
                group,
                statement=statement,
                has_new_expenses=bool(statement.added_count),
            )
    _statement_message(request, statement)
    target_pk = statement.duplicate_of_id if (statement.status == 'DUPLICATE' and statement.duplicate_of_id) else statement.pk
    return redirect('expenses_statement_detail', pk=target_pk)


@_require_expenses
@require_POST
def statement_unlock(request, pk):
    statement = get_object_or_404(CardStatement, pk=pk, group=_group(request), status='NEEDS_PASSWORD')
    remaining = _unlock_lockout_remaining(statement.pk, request.user.pk, request=request)
    if remaining:
        messages.error(request, f'Too many failed PDF password attempts. Try again in {remaining // 60}m {remaining % 60}s.')
        return redirect('expenses_statement_detail', pk=statement.pk)

    if not statement.pdf_blob:
        messages.error(request, 'This statement no longer has an encrypted PDF stored. Upload the PDF again to unlock.')
        return redirect('expenses_statement_detail', pk=statement.pk)

    password = request.POST.get('password', '')
    _read_pdf(statement, crypto.decrypt_bytes(statement.pdf_blob), password)
    if statement.status == 'NEEDS_PASSWORD':
        if _record_unlock_failure(statement.pk, request.user.pk, request=request):
            messages.error(request, f'Too many failed PDF password attempts. Locked for {_STATEMENT_LOCKOUT_SECONDS // 60} minutes.')
            return redirect('expenses_statement_detail', pk=statement.pk)
    else:
        _clear_unlock_lockout(statement.pk, request.user.pk, request=request)
        if request.POST.get('save_password') and password and statement.payment_source_id and statement.status == 'PARSED':
            statement.payment_source.statement_password = password
            statement.payment_source.save(update_fields=['statement_password_enc'])
        if statement.status == 'PARSED':
            run_post_statement_pipeline(
                statement.group,
                statement=statement,
                has_new_expenses=bool(statement.added_count),
            )
    _statement_message(request, statement)
    target_pk = statement.duplicate_of_id if (statement.status == 'DUPLICATE' and statement.duplicate_of_id) else statement.pk
    return redirect('expenses_statement_detail', pk=target_pk)


def _statement_message(request, statement):
    if statement.status == 'NEEDS_PASSWORD':
        messages.error(request, 'That password did not open the PDF.')
    elif statement.status == 'FAILED':
        messages.error(request, 'Could not read transactions from this PDF. Totals were saved if found.')
    elif statement.status == 'DUPLICATE':
        orig_date = f" from {statement.duplicate_of.statement_date}" if statement.duplicate_of and statement.duplicate_of.statement_date else ""
        messages.info(request, f'This statement was already imported{orig_date}. Showing existing record.')
    else:
        if _hides_investments(request):
            visible_lines = _load_visible_lines_for_statement(statement, hide_inv=True)
            line_count, matched_count, added_count, review_count = _visible_statement_counts(visible_lines)
        else:
            line_count = statement.line_count
            matched_count = statement.matched_count
            added_count = statement.added_count
            review_count = statement.review_count
        msg = (
            f'Read {line_count} lines: {matched_count} matched email alerts, '
            f'{added_count} were missing and have been added.'
        )
        if review_count:
            msg += f' {review_count} lines need your confirmation.'
        messages.success(request, msg)


@_require_expenses
@require_POST
def statement_paid(request, pk):
    statement = get_object_or_404(CardStatement, pk=pk, group=_group(request))
    target = statement.duplicate_of if (statement.status == 'DUPLICATE' and statement.duplicate_of) else statement
    target.is_paid = not target.is_paid
    target.paid_at = timezone.localdate() if target.is_paid else None
    target.save(update_fields=['is_paid', 'paid_at'])
    if target.pk != statement.pk:
        statement.is_paid = target.is_paid
        statement.paid_at = target.paid_at
        statement.save(update_fields=['is_paid', 'paid_at'])
    messages.success(request, 'Marked as paid.' if target.is_paid else 'Marked as unpaid.')
    return safe_redirect(request, 'expenses_statements')


@_require_expenses
@require_POST
def statement_reconcile(request, pk):
    statement = get_object_or_404(CardStatement, pk=pk, group=_group(request))
    target = statement.duplicate_of if (statement.status == 'DUPLICATE' and statement.duplicate_of) else statement
    if target.status == 'FAILED' and target.pdf_blob:
        data = crypto.decrypt_bytes(target.pdf_blob)
        if data:
            _read_pdf(target, data)
            if target.status == 'PARSED':
                run_post_statement_pipeline(
                    target.group,
                    statement=target,
                    has_new_expenses=bool(target.added_count),
                )
            _statement_message(request, target)
            return redirect('expenses_statement_detail', pk=target.pk)
    if target.status != 'PARSED':
        messages.error(request, 'Only parsed statements can be reconciled.')
        return redirect('expenses_statement_detail', pk=target.pk)
    matched, added = reconcile(target)
    run_post_statement_pipeline(
        target.group,
        statement=target,
        has_new_expenses=bool(added),
    )
    if _hides_investments(request):
        visible_lines = _load_visible_lines_for_statement(target, hide_inv=True)
        _, vis_matched, vis_added, vis_review = _visible_statement_counts(visible_lines)
        msg = f'Re-checked: {vis_matched} matched, {vis_added} added from statement.'
        if vis_review:
            msg += f' {vis_review} lines need your confirmation.'
    else:
        msg = f'Re-checked: {matched} matched, {added} newly added.'
        if target.review_count:
            msg += f' {target.review_count} lines need your confirmation.'
    messages.success(request, msg)
    return redirect('expenses_statement_detail', pk=target.pk)


@_require_expenses
@require_POST
def statement_delete(request, pk):
    """Dismiss a failed, locked, duplicate, or totals-only statement (preserves reconciled parsed bills)."""
    group = _group(request)
    statement = get_object_or_404(CardStatement, pk=pk, group=group)
    if statement.status == 'PARSED' and statement.lines.exists():
        messages.error(request, 'Parsed statements with reconciled lines cannot be deleted here.')
        return redirect('expenses_statement_detail', pk=statement.pk)
    label = str(statement)
    statement.delete()
    messages.success(request, f'Dismissed statement record ({label}).')
    return redirect('expenses_statements')


@_require_expenses
@require_POST
def statement_line_resolve(request, pk):
    group = _group(request)
    line = get_object_or_404(
        StatementLine.objects.select_related('statement', 'matched_expense__category', 'suggested_expense__category'),
        pk=pk, statement__group=group,
    )
    if _hides_investments(request) and _is_investment_statement_line(line):
        raise Http404
    action = request.POST.get('action', '').strip().lower()
    if action not in ('link', 'add'):
        messages.error(request, 'Invalid action.')
        return redirect('expenses_statement_detail', pk=line.statement_id)

    ok = resolve_line(line, action)
    if ok:
        if action == 'link':
            messages.success(request, f'Linked "{line.description}" to existing expense.')
        else:
            messages.success(request, f'Added "{line.description}" as a new expense.')
    else:
        messages.error(request, 'Could not resolve line: target expense may have been deleted or matched elsewhere.')
    return redirect('expenses_statement_detail', pk=line.statement_id)
