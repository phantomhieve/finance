from django.contrib import admin
from unfold.admin import ModelAdmin, TabularInline

from .models import (
    BrandKnowledge, CardStatement, CashParkAllocation, CategoryTemplate, Expense, ExpenseAuditRun,
    ExpenseCategory, GmailAccount, KeywordKnowledge, ManualSubscription, MerchantRule,
    PaymentSource, ProcessedEmail, StatementLine,
)


@admin.register(ExpenseCategory)
class ExpenseCategoryAdmin(ModelAdmin):
    list_display = ('name', 'group', 'kind', 'icon', 'hue', 'sort_order')
    list_filter = ('kind', 'group')
    search_fields = ('name',)


@admin.register(GmailAccount)
class GmailAccountAdmin(ModelAdmin):
    list_display = ('email', 'user', 'group', 'is_active', 'last_synced_at', 'last_sync_new', 'connected_at')
    list_filter = ('is_active', 'group')
    search_fields = ('email',)
    exclude = ('refresh_token_enc',)
    readonly_fields = ('email', 'user', 'group', 'last_synced_at', 'last_sync_new', 'last_error', 'connected_at')


@admin.register(PaymentSource)
class PaymentSourceAdmin(ModelAdmin):
    list_display = ('__str__', 'group', 'kind', 'institution', 'last4', 'owner', 'is_auto', 'has_password')
    list_filter = ('kind', 'institution', 'group')
    exclude = ('statement_password_enc',)

    @admin.display(boolean=True, description='PDF password')
    def has_password(self, obj):
        return bool(obj.statement_password_enc)


class StatementLineInline(TabularInline):
    model = StatementLine
    extra = 0
    fields = ('txn_date', 'description', 'amount', 'is_credit', 'matched_expense', 'was_added')
    readonly_fields = fields
    can_delete = False


@admin.register(CardStatement)
class CardStatementAdmin(ModelAdmin):
    list_display = ('payment_source', 'statement_date', 'due_date', 'total_due', 'status',
                    'matched_count', 'added_count', 'is_paid')
    list_filter = ('status', 'is_paid', 'group')
    exclude = ('pdf_blob',)
    inlines = [StatementLineInline]


@admin.register(Expense)
class ExpenseAdmin(ModelAdmin):
    list_display = ('txn_date', 'merchant', 'amount', 'direction', 'category', 'category_source',
                    'payment_source', 'member', 'source', 'is_flagged', 'is_deleted')
    list_filter = ('source', 'direction', 'category_source', 'is_cash_park', 'is_flagged', 'is_deleted', 'category', 'group')
    search_fields = ('merchant', 'merchant_raw', 'notes', 'reference')
    date_hierarchy = 'txn_date'
    raw_id_fields = ('statement',)
    readonly_fields = ('gmail_account', 'gmail_message_id', 'email_subject', 'dedupe_key', 'merchant_key',
                       'created_by', 'created_at', 'updated_at')

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = obj.created_by or request.user
            if obj.category_id and 'category_source' not in form.changed_data:
                obj.category_source = 'USER'
                obj.category_confidence = 1.0
        elif 'category' in form.changed_data and 'category_source' not in form.changed_data:
            obj.category_source = 'USER'
            obj.category_confidence = 1.0 if obj.category_id else None
        super().save_model(request, obj, form, change)


@admin.register(MerchantRule)
class MerchantRuleAdmin(ModelAdmin):
    list_display = ('merchant_label', 'merchant_key', 'category', 'source', 'hits', 'group')
    list_filter = ('source', 'group')
    search_fields = ('merchant_key', 'merchant_label')


@admin.register(ProcessedEmail)
class ProcessedEmailAdmin(ModelAdmin):
    list_display = ('subject', 'kind', 'gmail_account', 'processed_at')
    list_filter = ('kind', 'gmail_account')
    search_fields = ('subject',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(CategoryTemplate)
class CategoryTemplateAdmin(ModelAdmin):
    list_display = ('name', 'kind', 'icon', 'hue', 'sort_order')
    list_filter = ('kind',)
    search_fields = ('name',)


@admin.register(BrandKnowledge)
class BrandKnowledgeAdmin(ModelAdmin):
    list_display = ('display_name', 'merchant_key', 'category_name', 'icon', 'source', 'confidence', 'hits')
    list_filter = ('source', 'category_name')
    search_fields = ('display_name', 'merchant_key', 'category_name')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(KeywordKnowledge)
class KeywordKnowledgeAdmin(ModelAdmin):
    list_display = ('keyword', 'category_name', 'icon', 'sort_order')
    list_filter = ('category_name',)
    search_fields = ('keyword', 'category_name')


@admin.register(ExpenseAuditRun)
class ExpenseAuditRunAdmin(ModelAdmin):
    list_display = ('created_at', 'group', 'run_by', 'expenses_scanned', 'anomalies_flagged')
    list_filter = ('group',)
    readonly_fields = ('created_at', 'group', 'run_by', 'expenses_scanned', 'anomalies_flagged', 'flagged_ids')

    def has_add_permission(self, request):
        return False


@admin.register(ManualSubscription)
class ManualSubscriptionAdmin(ModelAdmin):
    list_display = (
        'name', 'group', 'amount', 'frequency', 'payment_mode', 'category',
        'billing_day', 'auto_log', 'is_active',
    )
    list_filter = ('is_active', 'frequency', 'payment_mode', 'auto_log', 'group')
    search_fields = ('name', 'match_keyword', 'notes')


@admin.register(CashParkAllocation)
class CashParkAllocationAdmin(ModelAdmin):
    list_display = ('id', 'group', 'withdrawal', 'expense', 'amount', 'created_by', 'created_at')
    list_filter = ('group',)
    raw_id_fields = ('withdrawal', 'expense')
    readonly_fields = ('created_by', 'created_at')


