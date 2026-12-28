"""Expense settings views: Gmail OAuth/sync, categories, payment sources (edit/merge/delete), learned rules."""
from __future__ import annotations

import datetime
import secrets
import sys
import time

from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from pftracker.utils import safe_redirect
from portfolio.emails import app_url

from .. import gmail
from ..categories import SYSTEM_CATEGORIES
from ..forms import CategoryForm, PaymentSourceForm
from ..models import (
    CardStatement,
    Expense,
    ExpenseCategory,
    GmailAccount,
    ManualSubscription,
    MerchantRule,
    PaymentSource,
)
from ..services import (
    INVESTMENT_CATEGORY,
    ensure_default_categories,
)
from ..statements import (
    card_family_ids,
    retry_locked_statements as _default_retry_locked_statements,
    run_post_statement_pipeline,
)
from ..sync import sync_account
from ._common import (
    INLINE_SYNC_SECONDS,
    _OAUTH_STATE_KEY,
    _OAUTH_STATE_TTL,
    _STATEMENT_LOCKOUT_SECONDS,
    _clear_unlock_lockout,
    _form_errors,
    _group,
    _hides_investments,
    _record_unlock_failure,
    _require_expenses,
    _unlock_lockout_remaining,
    _visible_categories,
)


def _retry_locked_statements(group, card=None):
    """Resolve through expenses.views so tests patching expenses.views.retry_locked_statements work."""
    pkg = sys.modules.get('expenses.views')
    fn = getattr(pkg, 'retry_locked_statements', _default_retry_locked_statements) if pkg else _default_retry_locked_statements
    return fn(group, card=card)


@_require_expenses
def expenses_settings(request):
    group = _group(request)
    ensure_default_categories(group)
    categories_qs = _visible_categories(request).annotate(
        n=Count('expenses', filter=Q(expenses__is_deleted=False))
    )
    rules_qs = (
        MerchantRule.objects.filter(group=group)
        .select_related('category')
        .order_by('-is_conflicted', 'source', 'merchant_label')
    )
    hide_inv = _hides_investments(request)
    if hide_inv:
        rules_qs = rules_qs.exclude(category__name=INVESTMENT_CATEGORY)

    accounts_list = list(GmailAccount.objects.filter(group=group).select_related('user'))
    exp_count_filter = Q(expenses__is_deleted=False)
    if hide_inv:
        exp_count_filter &= ~Q(expenses__category__name=INVESTMENT_CATEGORY)
    sources_list = list(
        PaymentSource.objects.filter(group=group)
        .select_related('owner')
        .annotate(
            n=Count('expenses', filter=exp_count_filter, distinct=True),
            stmt_n=Count('statements', distinct=True),
        )
    )
    categories_list = list(categories_qs)
    rules_list = list(rules_qs)
    if hide_inv:
        rules_list = [r for r in rules_list if INVESTMENT_CATEGORY not in (r.conflict_categories or ())]

    reconnect_count = sum(1 for a in accounts_list if a.needs_reconnect)
    cards_count = sum(1 for s in sources_list if s.kind == 'CREDIT_CARD')
    cards_with_pwd_count = sum(1 for s in sources_list if s.kind == 'CREDIT_CARD' and s.statement_password_enc)
    conflicted_rules_count = sum(1 for r in rules_list if r.is_conflicted)
    user_rules_count = sum(1 for r in rules_list if not r.is_conflicted and r.source == 'USER')
    ai_rules_count = len(rules_list) - conflicted_rules_count - user_rules_count

    return render(request, 'expenses/settings.html', {
        'accounts': accounts_list,
        'reconnect_count': reconnect_count,
        'active_accounts_count': len(accounts_list) - reconnect_count,
        'gmail_configured': gmail.is_configured(),
        'sources': sources_list,
        'cards_count': cards_count,
        'cards_with_pwd_count': cards_with_pwd_count,
        'bank_accounts_count': len(sources_list) - cards_count,
        'categories': categories_list,
        'system_categories': SYSTEM_CATEGORIES,
        'rules': rules_list,
        'conflicted_rules_count': conflicted_rules_count,
        'user_rules_count': user_rules_count,
        'ai_rules_count': ai_rules_count,
        'members': group.members.filter(user_type__in=('PRIMARY', 'ACCOUNT_HOLDER')),
        'kind_choices': PaymentSource.KIND_CHOICES,
        'category_kinds': ExpenseCategory.KIND_CHOICES,
        'redirect_uri': _redirect_uri(request),
    })


def _redirect_uri(request):
    path = reverse('expenses_gmail_callback')
    return app_url(path) or request.build_absolute_uri(path)


@_require_expenses
def gmail_connect(request):
    try:
        state = secrets.token_urlsafe(24)
        request.session[_OAUTH_STATE_KEY] = {
            'state': state,
            'uid': request.user.pk,
            'ts': time.time(),
        }
        url = gmail.build_auth_url(_redirect_uri(request), state, login_hint=request.GET.get('hint', ''))
    except gmail.GmailError as exc:
        messages.error(request, str(exc))
        return redirect('expenses_settings')
    return redirect(url)


@_require_expenses
def gmail_callback(request):
    raw_expected = request.session.pop(_OAUTH_STATE_KEY, None)
    incoming_state = str(request.GET.get('state') or '')
    state_ok = False
    if isinstance(raw_expected, dict):
        exp_state = str(raw_expected.get('state') or '')
        exp_uid = raw_expected.get('uid')
        exp_ts = raw_expected.get('ts', 0)
        if (
            exp_state
            and exp_uid == request.user.pk
            and (time.time() - float(exp_ts)) <= _OAUTH_STATE_TTL
            and secrets.compare_digest(exp_state, incoming_state)
        ):
            state_ok = True
    elif isinstance(raw_expected, str) and raw_expected:
        state_ok = secrets.compare_digest(raw_expected, incoming_state)

    if not state_ok:
        messages.error(request, 'Gmail connection expired or was tampered with — please try again.')
        return redirect('expenses_settings')
    if request.GET.get('error'):
        messages.error(request, 'Gmail access was not granted.')
        return redirect('expenses_settings')
    group = _group(request)
    try:
        tokens = gmail.exchange_code(request.GET.get('code', ''), _redirect_uri(request))
        client = gmail.GmailClient(tokens['refresh_token'])
        email = client.profile()['emailAddress'].lower()
    except (gmail.GmailError, gmail.GmailAuthError, KeyError) as exc:
        messages.error(request, f'Could not connect Gmail: {exc}')
        return redirect('expenses_settings')

    account, created = GmailAccount.objects.get_or_create(group=group, email=email, defaults={'user': request.user})
    if not created and account.user_id != request.user.pk and not request.user.is_primary:
        messages.error(request, f'{email} is already connected by another household member.')
        return redirect('expenses_settings')
    account.refresh_token = tokens['refresh_token']
    account.is_active = True
    account.last_error = ''
    account.save(update_fields=['refresh_token_enc', 'is_active', 'last_error'])

    result = sync_account(account, time_budget=INLINE_SYNC_SECONDS)
    tail = '' if result.complete else ' The rest of your history will import in the background.'
    messages.success(request, f'Connected {email}. Imported {result.transactions} transaction'
                              f'{"s" if result.transactions != 1 else ""} and {result.statements} statement'
                              f'{"s" if result.statements != 1 else ""}.{tail}')
    return redirect('expenses_home')


@_require_expenses
@require_POST
def gmail_sync(request, pk):
    account = get_object_or_404(GmailAccount, pk=pk, group=_group(request))
    if account.needs_reconnect:
        messages.error(request, f'{account.email} needs to be reconnected first.')
        return safe_redirect(request, 'expenses_settings')
    result = sync_account(account, time_budget=INLINE_SYNC_SECONDS)
    if result.error:
        messages.error(request, f'Sync failed for {account.email}: {result.error}')
    else:
        tail = '' if result.complete else ' More will import in the background.'
        messages.success(request, f'Synced {account.email}: {result.transactions} new transaction'
                                  f'{"s" if result.transactions != 1 else ""}.{tail}')
    return safe_redirect(request, 'expenses_settings')


@_require_expenses
@require_POST
def gmail_disconnect(request, pk):
    account = get_object_or_404(GmailAccount, pk=pk, group=_group(request))
    if account.user_id != request.user.pk and not request.user.is_primary:
        return HttpResponseForbidden('Only the person who connected this mailbox can disconnect it.')
    gmail.revoke(account.refresh_token)
    email = account.email
    account.delete()
    messages.success(request, f'Disconnected {email}. Imported transactions were kept.')
    return redirect('expenses_settings')


@_require_expenses
@require_POST
def category_save(request, pk=None):
    group = _group(request)
    instance = get_object_or_404(_visible_categories(request), pk=pk) if pk else ExpenseCategory(group=group)
    orig_name = instance.name if pk else ''
    orig_kind = instance.kind if pk else ''
    form = CategoryForm(request.POST, instance=instance, group=group)
    if form.is_valid():
        if _hides_investments(request) and form.cleaned_data.get('name', '').strip().lower() == INVESTMENT_CATEGORY.lower():
            return HttpResponseForbidden('You cannot create or modify the Investments category.')
        if pk and orig_name in SYSTEM_CATEGORIES:
            if form.cleaned_data.get('name', '').strip() != orig_name or form.cleaned_data.get('kind') != orig_kind:
                messages.error(
                    request,
                    f'{orig_name} is a protected system category and cannot be renamed or reclassified.',
                )
                return redirect(reverse('expenses_settings') + '#categories')
        form.save()
        messages.success(request, f'Saved category {form.instance.name}.')
    else:
        messages.error(request, 'Could not save category — ' + _form_errors(form))
    return redirect(reverse('expenses_settings') + '#categories')


@_require_expenses
@require_POST
def category_delete(request, pk):
    category = get_object_or_404(_visible_categories(request), pk=pk)
    if category.name in SYSTEM_CATEGORIES:
        messages.error(request, f'{category.name} is a protected system category and cannot be deleted.')
        return redirect(reverse('expenses_settings') + '#categories')
    category.expenses.update(category=None, category_source='NONE')
    name = category.name
    category.delete()
    messages.success(request, f'Deleted {name}. Its transactions are now uncategorised.')
    return redirect(reverse('expenses_settings') + '#categories')


@_require_expenses
@require_POST
def source_save(request, pk=None):
    group = _group(request)
    instance = get_object_or_404(PaymentSource, pk=pk, group=group) if pk else PaymentSource(group=group, is_auto=False)
    form = PaymentSourceForm(request.POST, instance=instance, group=group)
    if form.is_valid():
        saved = form.save()
        unlocked = 0
        locked_out_remaining = 0
        newly_locked = False
        if form.cleaned_data.get('statement_password') and saved.kind == 'CREDIT_CARD':
            family_ids = card_family_ids(saved)
            candidate_ids = list(
                CardStatement.objects.filter(
                    group=group, status='NEEDS_PASSWORD', pdf_blob__isnull=False,
                    payment_source_id__in=family_ids,
                )
                .values_list('pk', flat=True)
            )
            if candidate_ids:
                lockouts = [_unlock_lockout_remaining(sid, request.user.pk, request=request) for sid in candidate_ids]
                if any(lockouts):
                    locked_out_remaining = max(lockouts)
                else:
                    unlocked = _retry_locked_statements(group, card=saved)
                    still_locked = set(
                        CardStatement.objects.filter(pk__in=candidate_ids, status='NEEDS_PASSWORD')
                        .values_list('pk', flat=True)
                    )
                    for sid in candidate_ids:
                        if sid in still_locked:
                            if _record_unlock_failure(sid, request.user.pk, request=request):
                                newly_locked = True
                        else:
                            _clear_unlock_lockout(sid, request.user.pk, request=request)
                    if unlocked:
                        run_post_statement_pipeline(
                            group,
                            timezone.localdate() - datetime.timedelta(days=60),
                        )
        if locked_out_remaining:
            messages.error(
                request,
                f'Saved {saved.display_name}, but PDF unlock is temporarily locked. '
                f'Try again in {locked_out_remaining // 60}m {locked_out_remaining % 60}s.',
            )
        elif newly_locked and not unlocked:
            messages.error(
                request,
                f'Saved {saved.display_name}, but too many failed PDF password attempts occurred. '
                f'Locked for {_STATEMENT_LOCKOUT_SECONDS // 60} minutes.',
            )
        elif unlocked:
            messages.success(
                request,
                f'Saved {saved.display_name} and unlocked {unlocked} pending statement{"s" if unlocked != 1 else ""}.',
            )
        else:
            messages.success(request, f'Saved {saved.display_name}.')
    else:
        messages.error(request, 'Could not save — ' + _form_errors(form))
    return redirect(reverse('expenses_settings') + '#cards')


@_require_expenses
@require_POST
def source_delete(request, pk):
    group = _group(request)
    source = get_object_or_404(PaymentSource, pk=pk, group=group)
    has_expenses = Expense.objects.filter(group=group, payment_source=source, is_deleted=False).exists()
    has_statements = CardStatement.objects.filter(group=group, payment_source=source).exists()
    if has_expenses or has_statements:
        messages.error(
            request,
            f'Cannot delete {source.display_name} while transactions or statements are linked. Merge it into another card/account instead.',
        )
        return redirect(reverse('expenses_settings') + '#cards')
    name = source.display_name
    source.delete()
    messages.success(request, f'Removed unused source {name}.')
    return redirect(reverse('expenses_settings') + '#cards')


@_require_expenses
@require_POST
def source_merge(request, pk):
    group = _group(request)
    source = get_object_or_404(PaymentSource, pk=pk, group=group)
    target_raw = (request.POST.get('target_id') or '').strip()
    if not target_raw.isdigit() or int(target_raw) == source.pk:
        messages.error(request, 'Choose a different card or account to merge into.')
        return redirect(reverse('expenses_settings') + '#cards')
    target = get_object_or_404(PaymentSource, pk=int(target_raw), group=group)
    hide_inv = _hides_investments(request)
    with transaction.atomic():
        visible_exp_count = None
        if hide_inv:
            visible_exp_count = (
                Expense.objects.filter(group=group, payment_source=source, is_deleted=False)
                .exclude(category__name=INVESTMENT_CATEGORY)
                .count()
            )
        moved_exp = Expense.objects.filter(group=group, payment_source=source).update(payment_source=target)
        moved_st = CardStatement.objects.filter(group=group, payment_source=source).update(payment_source=target)
        ManualSubscription.objects.filter(group=group, payment_source=source).update(payment_source=target)
        if source.statement_password_enc and not target.statement_password_enc:
            target.statement_password_enc = source.statement_password_enc
            target.save(update_fields=['statement_password_enc'])
        src_name = source.display_name
        source.delete()
    shown_exp = visible_exp_count if hide_inv else moved_exp
    messages.success(
        request,
        f'Merged {src_name} into {target.display_name} ({shown_exp} transaction{"s" if shown_exp != 1 else ""}, {moved_st} statement{"s" if moved_st != 1 else ""}).',
    )
    return redirect(reverse('expenses_settings') + '#cards')


@_require_expenses
@require_POST
def rule_edit(request, pk):
    group = _group(request)
    hide_inv = _hides_investments(request)
    rules = MerchantRule.objects.filter(group=group)
    if hide_inv:
        rules = rules.exclude(category__name=INVESTMENT_CATEGORY)
    rule = get_object_or_404(rules, pk=pk)
    if hide_inv and INVESTMENT_CATEGORY in (rule.conflict_categories or ()):
        raise Http404
    cat_raw = (request.POST.get('category') or '').strip()
    if not cat_raw.isdigit():
        messages.error(request, 'Choose a valid category for this rule.')
        return redirect(reverse('expenses_settings') + '#rules')
    new_cat = get_object_or_404(_visible_categories(request), pk=int(cat_raw))
    if new_cat.kind == 'INCOME':
        messages.error(request, 'Merchant rules apply to debit transactions only and cannot use a Refund / Income category.')
        return redirect(reverse('expenses_settings') + '#rules')
    was_conflicted = bool(rule.is_conflicted)
    rule.category = new_cat
    rule.source = 'USER'
    rule.created_by = request.user
    rule.is_conflicted = False
    rule.conflict_categories = []
    rule.last_expense = None
    rule.save(update_fields=[
        'category', 'source', 'created_by', 'is_conflicted', 'conflict_categories', 'last_expense', 'updated_at',
    ])
    re_filed = 0
    if request.POST.get('apply_past') in ('1', 'true', 'on', 'yes'):
        past_qs = (
            Expense.objects.filter(
                group=group, merchant_key=rule.merchant_key, direction='DEBIT', is_deleted=False,
            )
            .exclude(category_source__in=('USER', 'MATCH'))
        )
        if hide_inv or new_cat.name != INVESTMENT_CATEGORY:
            past_qs = past_qs.exclude(category__name=INVESTMENT_CATEGORY)
        re_filed = past_qs.update(
            category=new_cat,
            category_source='RULE',
            category_confidence=1.0,
            review_reason='',
            updated_at=timezone.now(),
        )
    verb = 'Re-enabled' if was_conflicted else 'Updated'
    msg = f'{verb} rule {rule.merchant_label or rule.merchant_key} → {new_cat.name}.'
    if re_filed:
        msg += f' Re-filed {re_filed} past transaction{"s" if re_filed != 1 else ""}.'
    messages.success(request, msg)
    return redirect(reverse('expenses_settings') + '#rules')


@_require_expenses
@require_POST
def rule_delete(request, pk):
    hide_inv = _hides_investments(request)
    rules = MerchantRule.objects.filter(group=_group(request))
    if hide_inv:
        rules = rules.exclude(category__name=INVESTMENT_CATEGORY)
    rule = get_object_or_404(rules, pk=pk)
    if hide_inv and INVESTMENT_CATEGORY in (rule.conflict_categories or ()):
        raise Http404
    rule.delete()
    messages.success(request, f'Forgot the rule for {rule.merchant_label or rule.merchant_key}.')
    return redirect(reverse('expenses_settings') + '#rules')
