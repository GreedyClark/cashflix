import datetime
import re
from decimal import Decimal

from django import forms
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.budgets.months import can_choose, moves_by_itself, next_month_start
from apps.budgets.periods import Period

from .account_groups import EVERYDAY, account_picker, recent_accounts
from .models import Account, AccountValuation, Category, Transaction
from .skins import SKINS, guess_skin

MonthChoice = Transaction.MonthChoice
REVIEW = Q(needs_review=True) | Q(duplicate_of__isnull=False) | Q(payment_match__is_confirmed=False)
SAVING_TITLE = re.compile(r"купівл\w*\s+(валют|долар|євро|злот|usd|eur)|обмін\w*\s+валют|заощадж|накопич|відклад", re.IGNORECASE)
MAX_AMOUNT = Decimal("999999999.99")
SAVING_CATEGORY = re.compile(r"заощадж|накопич|відклад", re.IGNORECASE)


def looks_like_saving(title, category):
    if title and SAVING_TITLE.search(title):
        return True
    return bool(category and SAVING_CATEGORY.search(category.name))


class AmountField(forms.DecimalField):
    def __init__(self, **kwargs):
        if "max_value" not in kwargs:
            kwargs["max_value"] = MAX_AMOUNT
            too_big = {"max_value": _("Завелика сума, найбільше 999 999 999,99.")}
            kwargs["error_messages"] = {**too_big, **kwargs.get("error_messages", {})}
        kwargs["error_messages"] = {"required": _("Вкажіть суму."), **kwargs.get("error_messages", {})}
        kwargs.setdefault("max_digits", 14)
        kwargs.setdefault("decimal_places", 2)
        kwargs.setdefault("localize", True)
        kwargs.setdefault(
            "widget", forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off", "placeholder": "0"})
        )
        super().__init__(**kwargs)

    def to_python(self, value):
        if isinstance(value, str):
            value = value.replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
        return super().to_python(value)


class TransactionFilterForm(forms.Form):
    SHARED = "shared"
    TYPE_CHOICES = [
        ("", _("Усі")),
        (Transaction.Type.EXPENSE, _("Витрати")),
        (Transaction.Type.INCOME, _("Доходи")),
        (Transaction.Type.TRANSFER, _("Перекази")),
    ]

    month = forms.CharField(required=False, widget=forms.HiddenInput)
    day = forms.IntegerField(required=False, min_value=1, max_value=31, widget=forms.HiddenInput)
    q = forms.CharField(
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"placeholder": _("Назва або сума, за весь час"), "autocomplete": "off", "type": "search"}),
    )
    type = forms.ChoiceField(required=False, choices=TYPE_CHOICES, widget=forms.RadioSelect)
    category = forms.TypedChoiceField(required=False, coerce=int, empty_value=None)
    member = forms.ChoiceField(required=False)
    account = forms.TypedChoiceField(required=False, coerce=int, empty_value=None)
    review = forms.BooleanField(required=False)

    def __init__(self, data, household):
        super().__init__(data)
        self.household = household
        self.categories = list(household.categories.filter(is_archived=False))
        self.members = list(household.memberships.select_related("user"))
        self.accounts = list(household.accounts.filter(is_archived=False))
        self.fields["category"].choices = [("", "")] + [(c.pk, c.name) for c in self.categories]
        self.fields["member"].choices = [("", ""), (self.SHARED, "")] + [(str(m.pk), m.user.name) for m in self.members]
        self.fields["account"].choices = [("", "")] + [(a.pk, a.name) for a in self.accounts]

    def clean(self):
        cleaned = super().clean()
        self.period = Period.from_key(cleaned.get("month"), self.household.month_start_day, timezone.localdate())
        return cleaned

    def selected_day(self):
        # a budget month is never longer than 31 days, so a day number belongs to one date only
        day = self.cleaned_data.get("day")
        return next((date for date in self.period.dates() if date.day == day), None)

    def filter(self, queryset, by_day=True):
        data = self.cleaned_data
        day = self.selected_day() if by_day else None
        if day and not data.get("q"):
            queryset = queryset.filter(budget_date=day)
        elif not data.get("review") and not data.get("q"):
            queryset = queryset.between(self.period.start, self.period.end)

        if data.get("q"):
            queryset = queryset.filter(self.search_query(data["q"]))
        if data.get("type"):
            queryset = queryset.filter(type=data["type"])
        if data.get("category"):
            queryset = queryset.filter(category_id=data["category"])
        if data.get("member") == self.SHARED:
            queryset = queryset.filter(member__isnull=True)
        elif data.get("member"):
            queryset = queryset.filter(member_id=data["member"])
        if data.get("account"):
            queryset = queryset.filter(Q(account_id=data["account"]) | Q(to_account_id=data["account"]))
        if data.get("review"):
            queryset = queryset.filter(REVIEW)
        return queryset

    @staticmethod
    def search_query(text):
        # SQLite compares Cyrillic case-sensitively, so try the common spellings too
        text = text.strip()
        query = Q()
        for variant in {text, text.lower(), text.capitalize()}:
            query |= Q(title__icontains=variant) | Q(note__icontains=variant)
        number = re.sub(r"\s", "", text).replace(",", ".")
        if re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", number):
            query |= Q(amount__in=(Decimal(number), -Decimal(number)))
        return query

    def menus(self):
        category = self.cleaned_data.get("category")
        member = self.cleaned_data.get("member") or ""
        account = self.cleaned_data.get("account")

        category_options = [option("", _("Усі категорії"), not category)]
        for kind, heading in ((Category.Kind.EXPENSE, _("Витрати")), (Category.Kind.INCOME, _("Доходи"))):
            category_options.append({"heading": heading})
            category_options += [
                option(c.pk, c.name, c.pk == category, category=c, tone=c.color_slot)
                for c in self.categories
                if c.kind == kind
            ]

        member_options = [
            option("", _("Усі люди"), not member),
            option(self.SHARED, _("Спільне"), member == self.SHARED, initial="С", color="shared"),
            *[
                option(m.pk, m.user.name, str(m.pk) == member, initial=m.user.initial, color=m.color_slot)
                for m in self.members
            ],
        ]
        account_options = [
            option("", _("Усі рахунки"), not account),
            *[option(a.pk, a.name, a.pk == account, icon=a.icon, tone=0) for a in self.accounts],
        ]

        return [
            menu("category", "category", _("Категорія"), category_options),
            menu("member", "user", _("Хто платив"), member_options),
            menu("account", "credit-card", _("Рахунок"), account_options, align="end"),
        ]


def option(value, label, checked, **extra):
    return {"value": value, "label": label, "checked": checked, **extra}


def menu(name, icon, placeholder, options, align="start"):
    selected = next((o for o in options if o.get("checked") and o["value"] != ""), None)
    return {
        "name": name,
        "icon": icon,
        "placeholder": placeholder,
        "label": selected["label"] if selected else "",
        "options": options,
        "align": align,
    }


class TransactionForm(forms.ModelForm):
    WHEN_CHOICES = [("today", _("Сьогодні")), ("yesterday", _("Вчора")), ("other", _("Інша дата"))]

    when = forms.ChoiceField(choices=WHEN_CHOICES, widget=forms.RadioSelect, required=False)
    amount = AmountField(
        label=_("Сума"),
        min_value=Decimal("0.01"),
        error_messages={"min_value": _("Вкажіть суму більше нуля.")},
    )
    to_amount = AmountField(label=_("Зараховано"), required=False, min_value=Decimal("0.01"))
    member = forms.ModelChoiceField(queryset=None, required=False, empty_label=None)
    is_refund = forms.BooleanField(required=False)
    keep_expense = forms.BooleanField(required=False)

    class Meta:
        model = Transaction
        fields = ["type", "amount", "title", "category", "account", "to_account", "to_amount", "member", "date", "note"]
        widgets = {
            "type": forms.RadioSelect,
            "title": forms.TextInput(attrs={"placeholder": _("Сільпо, таксі, зарплата"), "autocomplete": "off"}),
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "note": forms.Textarea(attrs={"rows": 2, "placeholder": _("Нотатка, необов'язково")}),
        }
        error_messages = {
            "account": {"required": _("Оберіть рахунок.")},
        }

    def __init__(self, *args, household, membership, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.household = household
        self.membership = membership
        self.saved_category = self.instance.category.name if self.instance.category_id else ""
        self.saving_warning = False
        current = Q(pk=self.instance.category_id) if self.instance.category_id else Q(pk__in=[])
        self.fields["category"].queryset = household.categories.filter(Q(is_archived=False) | current)
        self.saved_date, self.saved_account = self.instance.date, self.instance.account_id
        accounts = household.accounts
        self.fields["account"].queryset = accounts.filter(Q(is_archived=False) | Q(pk=self.instance.account_id))
        self.fields["to_account"].queryset = accounts.filter(Q(is_archived=False) | Q(pk=self.instance.to_account_id))
        self.fields["member"].queryset = household.memberships.selectable(self.instance.member_id)

        self.fields["date"].required = False
        self.fields["title"].required = False

        if self.instance.pk:
            self.initial["amount"] = format_amount(abs(self.instance.amount))
            self.initial["is_refund"] = self.instance.is_refund
            self.initial["when"] = when_for(self.instance.date)
            if self.instance.to_amount and self.instance.to_amount != self.instance.amount:
                self.initial["to_amount"] = format_amount(self.instance.to_amount)
            else:
                self.initial["to_amount"] = ""
        else:
            self.initial.setdefault("member", membership)
            self.initial.setdefault("account", last_used_account(household, membership) or default_account(household, membership))
            self.initial["when"] = "today"

    def clean(self):
        cleaned = super().clean()
        today = timezone.localdate()
        when = cleaned.get("when") or "other"
        if when == "today":
            cleaned["date"] = today
        elif when == "yesterday":
            cleaned["date"] = today - datetime.timedelta(days=1)
        elif not cleaned.get("date"):
            self.add_error("date", _("Оберіть дату."))

        category = cleaned.get("category")
        if category and category.kind != cleaned.get("type"):
            cleaned["category"] = None
            category = None

        named_after_category = self.saved_category and cleaned.get("title") == self.saved_category
        if (not cleaned.get("title") or named_after_category) and "title" not in self.errors:
            if cleaned.get("type") == Transaction.Type.TRANSFER:
                cleaned["title"] = _("Переказ")
            elif category:
                cleaned["title"] = category.name

        self.saving_warning = (
            cleaned.get("type") == Transaction.Type.EXPENSE
            and not cleaned.get("keep_expense")
            and {"type", "title", "category"} & set(self.changed_data)
            and looks_like_saving(cleaned.get("title"), category)
        )
        if self.saving_warning:
            self.add_error(None, _("Схоже на купівлю валюти або відкладення: дивіться підказку вгорі."))

        if cleaned.get("type") == Transaction.Type.TRANSFER:
            cleaned["category"] = None
            self.instance.category = None
        else:
            cleaned["to_account"] = None
            cleaned["to_amount"] = None
            self.instance.to_account = None
        return cleaned

    def month_choice(self):
        tx = self.instance
        start_day = tx.household.month_start_day
        if self.is_bound and "date" in self.errors or not can_choose(tx.date, start_day):
            return None
        auto = MonthChoice.NEXT if self.moves_by_itself() else MonthChoice.THIS
        picked = self.data.get("month_choice") if self.is_bound else tx.month_choice
        if picked not in MonthChoice.values or picked == self.data.get("month_auto"):
            picked = auto
        start = next_month_start(tx.date, start_day)
        return {"auto": auto, "picked": picked, "start": start, "end": start - datetime.timedelta(days=1)}

    def moves_by_itself(self):
        transfer_without_account = self.instance.is_transfer and not (self.instance.account_id and self.instance.to_account_id)
        return not transfer_without_account and moves_by_itself(self.instance.household, self.instance)

    def save(self, commit=True):
        if "month_choice" in self.data:
            month = self.month_choice()
            self.instance.month_choice = month["picked"] if month and month["picked"] != month["auto"] else ""
        if (self.instance.date, self.instance.account_id) != (self.saved_date, self.saved_account):
            self.instance.rate = None
        refund = self.cleaned_data.get("is_refund") and self.instance.type == Transaction.Type.EXPENSE
        self.instance.amount = -abs(self.instance.amount) if refund else abs(self.instance.amount)
        return super().save(commit)

    def has_savings(self):
        savings = (Account.Kind.SAVINGS, Account.Kind.INVESTMENT)
        return self.instance.household.accounts.filter(is_archived=False, kind__in=savings).exists()

    def category_options(self):
        return self.pills("category")

    def account_picker(self):
        return self.picker("account")

    def to_account_picker(self):
        return self.picker("to_account")

    def picker(self, name):
        household = self.instance.household
        return account_picker(self[name], household, self.membership, recent_accounts(household, self.membership, name))

    def shown_date(self):
        return self.cleaned_data.get("date") if self.is_bound and hasattr(self, "cleaned_data") else self.instance.date

    def more_is_open(self):
        return bool(self["note"].value() or self["is_refund"].value() or "date" in self.errors)

    def member_options(self):
        return self.pills("member")

    def pills(self, name):
        selected = str(self[name].value() or "")
        return [{"object": obj, "checked": str(obj.pk) == selected} for obj in self.fields[name].queryset]


def when_for(date):
    today = timezone.localdate()
    if date == today:
        return "today"
    if date == today - datetime.timedelta(days=1):
        return "yesterday"
    return "other"


def format_amount(value):
    text = f"{value:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")


def last_used_account(household, membership):
    """The card or cash the person chose last when adding an operation by hand."""
    if membership is None:
        return None
    operations = household.transactions.filter(
        created_by=membership.user_id, source=Transaction.Source.MANUAL, account__is_archived=False,
        account__kind__in=EVERYDAY,
    )
    last = operations.exclude(type=Transaction.Type.TRANSFER).select_related("account").order_by("-created_at").first()
    return last.account if last else None


def default_account(household, membership):
    accounts = household.accounts.filter(is_archived=False)
    cards = accounts.filter(kind=Account.Kind.CARD)
    return cards.filter(owner=membership).first() or cards.first() or accounts.first()


class AccountForm(forms.ModelForm):
    SUGGESTIONS = [_("ОВДП"), _("Депозит"), _("Фонд нерухомості"), _("Акції"), _("Криптовалюта")]
    FIXED_FIELDS = ["annual_rate", "starts_on", "ends_on", "payout"]

    opening_balance = AmountField(label=_("Початковий залишок"), required=False)
    balance_now = AmountField(label=_("Скільки там зараз"), required=False)
    balance_shown = AmountField(required=False, widget=forms.HiddenInput)
    annual_rate = AmountField(label=_("Ставка"), required=False, min_value=Decimal("0.01"), max_value=Decimal("100"))
    owner = forms.ModelChoiceField(queryset=None, required=False, empty_label=None)

    class Meta:
        model = Account
        fields = [
            "name", "kind", "investment_type", "yield_mode", "annual_rate", "starts_on", "ends_on", "payout",
            "currency", "owner", "opening_balance", "skin",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": _("Наприклад, Монобанк"), "autocomplete": "off"}),
            "kind": forms.RadioSelect,
            "investment_type": forms.TextInput(
                attrs={"list": "investment-suggestions", "placeholder": _("Наприклад, ОВДП"), "autocomplete": "off"}
            ),
            "yield_mode": forms.RadioSelect,
            "starts_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "ends_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "payout": forms.RadioSelect,
            "currency": forms.RadioSelect,
        }
        error_messages = {"name": {"required": _("Вкажіть назву рахунку.")}}

    def __init__(self, *args, household, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.household = household
        self.fields["owner"].queryset = household.memberships.active().select_related("user")
        self.fields["yield_mode"].choices = Account.YieldMode.choices
        self.fields["payout"].choices = Account.Payout.choices
        self.initial.setdefault("yield_mode", self.instance.yield_mode or Account.YieldMode.FIXED)
        self.initial.setdefault("payout", self.instance.payout or Account.Payout.END)
        if self.instance.pk:
            self.initial["opening_balance"] = format_amount(self.instance.opening_balance)
            now = format_amount(Account.objects.with_balance().get(pk=self.instance.pk).balance)
            self.initial["balance_now"] = self.initial["balance_shown"] = now
            if self.instance.annual_rate:
                self.initial["annual_rate"] = format_amount(self.instance.annual_rate)
            if self.instance.transactions.exists() or self.instance.incoming_transfers.exists():
                self.fields["currency"].disabled = True
        else:
            self.initial.setdefault("starts_on", timezone.localdate())

    def clean_opening_balance(self):
        return self.cleaned_data["opening_balance"] or Decimal("0")

    def correct_balance(self, cleaned):
        # the difference goes to the opening balance, so an operation that came meanwhile is not lost
        shown, now = cleaned.get("balance_shown"), cleaned.get("balance_now")
        if shown is None or "balance_now" in self.errors:
            return
        if now is None:
            self.add_error("balance_now", _("Вкажіть суму, хоча б 0."))
            return
        cleaned["opening_balance"] = self.instance.opening_balance + now - shown

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk and cleaned.get("kind") != Account.Kind.INVESTMENT:
            self.correct_balance(cleaned)
        if cleaned.get("kind") != Account.Kind.INVESTMENT:
            cleaned["investment_type"] = ""
            cleaned["yield_mode"] = ""
        if cleaned.get("yield_mode") != Account.YieldMode.FIXED:
            for name in self.FIXED_FIELDS:
                cleaned[name] = None if name != "payout" else ""
            return cleaned
        if not cleaned.get("annual_rate") and "annual_rate" not in self.errors:
            self.add_error("annual_rate", _("Вкажіть ставку."))
        if not cleaned.get("starts_on") and "starts_on" not in self.errors:
            self.add_error("starts_on", _("Вкажіть дату початку."))
        if not cleaned.get("payout"):
            cleaned["payout"] = Account.Payout.END
        starts, ends = cleaned.get("starts_on"), cleaned.get("ends_on")
        if starts and ends and ends <= starts:
            self.add_error("ends_on", _("Дата закінчення має бути пізніше за початок."))
        return cleaned

    def skin_options(self):
        picked = self["skin"].value() or ""
        return [{"value": "", "label": _("Авто"), "look": guess_skin(self.instance), "checked": not picked}] + [
            {"value": value, "label": label, "look": value, "checked": value == picked} for value, label in SKINS
        ]

    def owner_options(self):
        selected = str(self["owner"].value() or "")
        return [{"object": m, "checked": str(m.pk) == selected} for m in self.fields["owner"].queryset]


class ValuationForm(forms.ModelForm):
    value = AmountField(label=_("Поточна вартість"), min_value=Decimal("0"))

    class Meta:
        model = AccountValuation
        fields = ["value", "date"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def __init__(self, *args, account, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.account = account
        self.initial.setdefault("date", timezone.localdate())

    def save(self, commit=True):
        valuation, created = AccountValuation.objects.update_or_create(
            account=self.instance.account,
            date=self.cleaned_data["date"],
            defaults={"value": self.cleaned_data["value"], "created_at": timezone.now()},
        )
        return valuation

    def validate_unique(self):
        pass
