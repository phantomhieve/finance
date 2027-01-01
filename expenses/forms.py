from django import forms
from django.db.models import Q

from .analytics import INVESTMENT_CATEGORY
from .models import Expense, ExpenseCategory, ManualSubscription, PaymentSource

MAX_STATEMENT_BYTES = 10 * 1024 * 1024


class ExpenseForm(forms.ModelForm):
    remember = forms.BooleanField(required=False, initial=False)
    is_emi = forms.BooleanField(required=False, initial=False)
    learn_sub_keyword = forms.BooleanField(required=False, initial=False)
    adjust_sub_placeholder = forms.BooleanField(required=False, initial=True)

    class Meta:
        model = Expense
        fields = [
            'amount', 'direction', 'txn_date', 'merchant', 'category',
            'manual_subscription', 'payment_source', 'member', 'notes', 'is_emi',
            'emi_installment_num', 'emi_total_installments',
        ]
        widgets = {'txn_date': forms.DateInput(attrs={'type': 'date'})}

    def __init__(self, *args, group=None, hide_investments=False, **kwargs):
        super().__init__(*args, **kwargs)
        cats = ExpenseCategory.objects.filter(group=group)
        if hide_investments:
            cats = cats.exclude(name=INVESTMENT_CATEGORY)
        self.fields['category'].queryset = cats
        subs = ManualSubscription.objects.filter(group=group)
        if self.instance and self.instance.pk and self.instance.manual_subscription_id:
            subs = subs.filter(Q(is_active=True) | Q(pk=self.instance.manual_subscription_id))
        else:
            subs = subs.filter(is_active=True)
        if hide_investments:
            subs = subs.exclude(category__name=INVESTMENT_CATEGORY)
        self.fields['manual_subscription'].queryset = subs.select_related('category')
        self.fields['payment_source'].queryset = PaymentSource.objects.filter(group=group)
        self.fields['member'].queryset = group.members.all() if group else self.fields['member'].queryset.none()
        for name in (
            'category', 'manual_subscription', 'payment_source', 'member', 'notes',
            'is_emi', 'emi_installment_num', 'emi_total_installments',
        ):
            self.fields[name].required = False
        self.fields['merchant'].required = True

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if amount is None or amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        return amount


class CategoryForm(forms.ModelForm):
    class Meta:
        model = ExpenseCategory
        fields = ['name', 'kind', 'icon', 'hue']

    def __init__(self, *args, group=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.group = group
        self.fields['icon'].required = False
        self.fields['hue'].required = False

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        clash = ExpenseCategory.objects.filter(group=self.group, name__iexact=name)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError('A category with this name already exists.')
        return name

    def clean_icon(self):
        icon = (self.cleaned_data.get('icon') or '').strip().lower()
        return icon if icon.replace('_', '').isalnum() else 'category'

    def clean_hue(self):
        hue = self.cleaned_data.get('hue')
        return 230 if hue is None else max(0, min(360, hue))


class PaymentSourceForm(forms.ModelForm):
    statement_password = forms.CharField(
        required=False, widget=forms.PasswordInput(render_value=False, attrs={'autocomplete': 'new-password'}),
        help_text='Used to open password-protected statement PDFs. Leave blank to keep the saved one.',
    )
    clear_password = forms.BooleanField(required=False)

    class Meta:
        model = PaymentSource
        fields = ['nickname', 'kind', 'institution', 'last4', 'owner']

    def __init__(self, *args, group=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['owner'].queryset = group.members.all() if group else self.fields['owner'].queryset.none()
        self.fields['owner'].required = False

    def clean_last4(self):
        last4 = (self.cleaned_data.get('last4') or '').strip()
        if last4 and (not last4.isdigit() or len(last4) != 4):
            raise forms.ValidationError('Enter the last 4 digits.')
        return last4

    def save(self, commit=True):
        source = super().save(commit=False)
        if self.cleaned_data.get('clear_password'):
            source.statement_password = ''
        elif self.cleaned_data.get('statement_password'):
            source.statement_password = self.cleaned_data['statement_password']
        if commit:
            source.save()
        return source


class StatementUploadForm(forms.Form):
    payment_source = forms.ModelChoiceField(queryset=PaymentSource.objects.none())
    pdf = forms.FileField()
    password = forms.CharField(required=False, widget=forms.PasswordInput(attrs={'autocomplete': 'off'}))
    save_password = forms.BooleanField(required=False, initial=True)

    def __init__(self, *args, group=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['payment_source'].queryset = PaymentSource.objects.filter(group=group, kind='CREDIT_CARD')

    def clean_pdf(self):
        pdf = self.cleaned_data['pdf']
        if pdf.size > MAX_STATEMENT_BYTES:
            raise forms.ValidationError('PDF is too large (maximum 10 MB).')
        head = pdf.read(5)
        pdf.seek(0)
        if head != b'%PDF-':
            raise forms.ValidationError('Upload the statement as a PDF file.')
        return pdf


class ManualSubscriptionForm(forms.ModelForm):
    log_current_month = forms.BooleanField(required=False, initial=False)

    class Meta:
        model = ManualSubscription
        fields = [
            'name', 'amount', 'category', 'frequency', 'payment_mode',
            'match_keyword', 'auto_log', 'billing_day',
            'start_date', 'payment_source', 'notes', 'is_active',
        ]
        widgets = {'start_date': forms.DateInput(attrs={'type': 'date'})}

    def __init__(self, *args, group=None, hide_investments=False, **kwargs):
        super().__init__(*args, **kwargs)
        cats = ExpenseCategory.objects.filter(group=group, kind='SPEND')
        if hide_investments:
            cats = cats.exclude(name=INVESTMENT_CATEGORY)
        self.fields['category'].queryset = cats
        self.fields['payment_source'].queryset = PaymentSource.objects.filter(group=group)
        for fname in (
            'category', 'payment_mode', 'match_keyword', 'auto_log',
            'billing_day', 'start_date', 'payment_source', 'notes', 'is_active',
        ):
            self.fields[fname].required = False

    def clean_payment_mode(self):
        mode = (self.cleaned_data.get('payment_mode') or 'CASH').upper()
        return mode if mode in ('ONLINE', 'CASH') else 'CASH'

    def clean_match_keyword(self):
        return (self.cleaned_data.get('match_keyword') or '').strip()

    def clean_name(self):
        name = (self.cleaned_data.get('name') or '').strip()
        if not name:
            raise forms.ValidationError('Enter a subscription name (e.g. Maid, Car Cleaning, Maintenance).')
        return name

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount is None or amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        return amount

    def clean_billing_day(self):
        day = self.cleaned_data.get('billing_day')
        return 1 if day is None else max(1, min(31, int(day)))
