"""Credit card statement register, PDF upload/unlock, reconciliation, dismissal, and line resolution views."""
from __future__ import annotations

import datetime
from decimal import Decimal
import hashlib
import sys

from django.contrib import messages
from django.db.models import BooleanField, Case, Q, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from pftracker.utils import safe_redirect

from .. import crypto
from ..forms import StatementUploadForm
from ..models import CardStatement, PaymentSource, StatementLine
from ..services import INVESTMENT_CATEGORY, ai_categorise_pending, reconcile_refunds, settle_internal_movements
from ..statements import (
    auto_track_statement_payments,
    read_pdf as _default_read_pdf,
    reconcile,
    resolve_line,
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


def _statement_settle_since(statement: CardStatement) -> datetime.date:
    fallback = timezone.localdate() - datetime.timedelta(days=45)
    anchor = statement.period_start or statement.statement_date
    if anchor:
        return min(fallback, anchor - datetime.timedelta(days=10))
    return fallback


def _read_pdf(statement, data, password=''):
    """Resolve through expenses.views so tests patching expenses.views.read_pdf work."""
    pkg = sys.modules.get('expenses.views')
    fn = getattr(pkg, 'read_pdf', _default_read_pdf) if pkg else _default_read_pdf
    return fn(statement, data, password)


@_require_expenses
def statements_list(request):
    group = _group(request)
    all_statements = list(CardStatement.objects.defer('pdf_blob').filter(group=group).select_related('payment_source'))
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
    lines_qs = statement.lines.select_related(
        'matched_expense', 'matched_expense__category',
        'suggested_expense', 'suggested_expense__category',
    )
    if _hides_investments(request):
        lines_qs = lines_qs.exclude(
            Q(matched_expense__category__name=INVESTMENT_CATEGORY)
            | Q(suggested_expense__category__name=INVESTMENT_CATEGORY)
        )
    lines = list(lines_qs)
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
            if statement.added_count:
                reconcile_refunds(group)
            settle_internal_movements(group, _statement_settle_since(statement))
            auto_track_statement_payments(group)
            if statement.added_count:
                ai_categorise_pending(group)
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
            if statement.added_count:
                reconcile_refunds(statement.group)
            settle_internal_movements(statement.group, _statement_settle_since(statement))
            auto_track_statement_payments(statement.group)
            if statement.added_count:
                ai_categorise_pending(statement.group)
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
        msg = (
            f'Read {statement.line_count} lines: {statement.matched_count} matched email alerts, '
            f'{statement.added_count} were missing and have been added.'
        )
        if statement.review_count:
            msg += f' {statement.review_count} lines need your confirmation.'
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
                if target.added_count:
                    reconcile_refunds(target.group)
                settle_internal_movements(target.group, _statement_settle_since(target))
                auto_track_statement_payments(target.group)
                if target.added_count:
                    ai_categorise_pending(target.group)
            _statement_message(request, target)
            return redirect('expenses_statement_detail', pk=target.pk)
    if target.status != 'PARSED':
        messages.error(request, 'Only parsed statements can be reconciled.')
        return redirect('expenses_statement_detail', pk=target.pk)
    matched, added = reconcile(target)
    if added:
        reconcile_refunds(target.group)
    settle_internal_movements(target.group, _statement_settle_since(target))
    auto_track_statement_payments(target.group)
    if added:
        ai_categorise_pending(target.group)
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
    if _hides_investments(request):
        for exp in (line.matched_expense, line.suggested_expense):
            if exp and exp.category and exp.category.name == INVESTMENT_CATEGORY:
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
