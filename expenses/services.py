"""Business logic facade for the expense tracker: categories, ingestion, settlement, and analytics.

This module unifies:
- .categories: Default household categories, automated rules, and AI batch categorisation.
- .ingestion: Transaction creation and payment source resolution.
- .settlement: Self-transfer settlement, CC bill pairing, and feed leg collapsing.
- .cash_park: Cash Park withdrawal lots and FIFO/targeted cash spend allocation.
- .analytics & .analytics_subs: Monthly summaries, Indian FY metrics, trend curves, and subscriptions.
"""
from __future__ import annotations

from .analytics import (
    FIXED_CATEGORIES,
    INVESTMENT_CATEGORY,
    RISER_FLOOR,
    STACK_CATEGORIES,
    ZERO,
    _canonical_merchant_key,
    _same_day_last_year,
    _spend,
    _sum,
    all_refunds_q,
    available_fys,
    credit_refunds_q,
    fy_summary,
    live,
    merchant_key_variants,
    merchant_period_breakdown,
    month_bounds,
    month_summary,
    monthly_trend,
    range_summary,
    shift_month,
    spend_q,
)
from .analytics_subs import (
    SUBSCRIPTION_BRANDS,
    _is_meaningful_price_change,
    _is_tier_amount_token,
    _prev_token_bounds,
    _resolve_subscription_service,
    _strip_tier_suffix,
    subscription_q,
    subscription_summary,
)
from .cash_park import (
    CashParkError,
    allocate_new_expenses_from_cash_park,
    annotate_feed_cash_park,
    cash_park_summary,
    cleanup_allocations_for_soft_deleted_expense,
    cleanup_allocations_for_soft_deleted_expenses,
    close_cash_park_remainder,
    get_or_create_cash_payment_source,
    link_existing_expense_to_cash_park,
    linkable_cash_expenses,
    open_cash_park_lots,
    park_withdrawal,
    trim_cash_park_allocations_to,
    unlink_cash_park_allocation,
    unpark_withdrawal,
)
from .categories import (
    DEFAULT_CATEGORIES,
    _rule_for,
    ai_categorise_pending,
    categories_by_name,
    categorise_expense,
    ensure_default_categories,
    learn_category,
)
from .ingestion import (
    build_expense,
    manual_merchant,
    resolve_payment_source,
)
from .settlement import (
    EXACT_AMOUNT_TOLERANCE,
    SETTLE_WINDOW_DAYS,
    TRANSFER_CATEGORY_NAMES,
    _collapse_transfer_legs,
    _statement_paid_by,
    is_transfer_category,
    score_cc_bill_candidates,
    settle_internal_movements,
    transfer_category_q,
)
from .statements import reconcile_refunds

__all__ = [
    # Analytics & Math constants
    "ZERO",
    "RISER_FLOOR",
    "FIXED_CATEGORIES",
    "INVESTMENT_CATEGORY",
    "STACK_CATEGORIES",
    "_canonical_merchant_key",
    "spend_q",
    "credit_refunds_q",
    "all_refunds_q",
    "live",
    "merchant_key_variants",
    "merchant_period_breakdown",
    "month_bounds",
    "shift_month",
    "_sum",
    "_spend",
    "_same_day_last_year",
    "month_summary",
    "range_summary",
    "monthly_trend",
    "fy_summary",
    "available_fys",
    # Subscription Analytics
    "SUBSCRIPTION_BRANDS",
    "_is_meaningful_price_change",
    "_is_tier_amount_token",
    "_prev_token_bounds",
    "_strip_tier_suffix",
    "_resolve_subscription_service",
    "subscription_q",
    "subscription_summary",
    # Categories & Learning
    "DEFAULT_CATEGORIES",
    "ensure_default_categories",
    "categories_by_name",
    "_rule_for",
    "categorise_expense",
    "ai_categorise_pending",
    "learn_category",
    # Ingestion & Settlement
    "SETTLE_WINDOW_DAYS",
    "EXACT_AMOUNT_TOLERANCE",
    "TRANSFER_CATEGORY_NAMES",
    "is_transfer_category",
    "transfer_category_q",
    "_statement_paid_by",
    "score_cc_bill_candidates",
    "settle_internal_movements",
    "_collapse_transfer_legs",
    "resolve_payment_source",
    "build_expense",
    "manual_merchant",
    "reconcile_refunds",
    # Cash Park
    "CashParkError",
    "get_or_create_cash_payment_source",
    "park_withdrawal",
    "unpark_withdrawal",
    "open_cash_park_lots",
    "cash_park_summary",
    "allocate_new_expenses_from_cash_park",
    "link_existing_expense_to_cash_park",
    "unlink_cash_park_allocation",
    "trim_cash_park_allocations_to",
    "cleanup_allocations_for_soft_deleted_expense",
    "cleanup_allocations_for_soft_deleted_expenses",
    "close_cash_park_remainder",
    "annotate_feed_cash_park",
    "linkable_cash_expenses",
]
