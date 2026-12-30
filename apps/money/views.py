import json
from decimal import Decimal

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.budgets.months import settle_all
from apps.core.htmx import toast_response
from apps.core.params import parse_id
from apps.goals.jars import add_jars
from apps.goals.services import moved_to_savings
from apps.recurring import matching

from .account_groups import group_accounts
from .accounts import load_accounts, month_flows, rate_changes
from .categorize import remember
from .export import build_workbook, file_name
from .forms import REVIEW, AccountForm, TransactionFilterForm, TransactionForm, ValuationForm
from .models import Account, Transaction
from .rates import RateNotFound
from .services import absorb_halves, choose_category, looks_like_transfer, restore, snapshot
from .totals import by_day

UNDO_KEY = "undo_transaction"
FOUND_LIMIT = 100


def daily_bars(period, spent_by_day, selected):
    today = timezone.localdate()
    highest = max(spent_by_day.values(), default=0)
    bars = []
    for date in period.dates():
        amount = spent_by_day.get(date, 0)
        bars.append({
            "date": date,
            "day": date.day,
            "amount": amount,
            "height": max(4, round(amount / highest * 100)) if highest and amount else 0,
            "is_today": date == today,
            "is_future": date > today,
            "is_selected": date == selected,
        })
    return bars


def transaction_list(request):
    household = request.household
    data = request.GET.copy()
    if not data.get("month"):
        data["month"] = household.period().key
    form = TransactionFilterForm(data, household=household)
    form.is_valid()
    period = form.period
    searching = bool(form.cleaned_data.get("q"))
    selected_day = None if searching else form.selected_day()

    base = household.transactions.select_related("category", "account", "to_account", "member__user", "payment_match")
    month_transactions = form.filter(base, by_day=False)
    transactions = form.filter(base)

    spent_by_day = {} if searching else by_day(month_transactions.expenses())

    days = []
    for tx in transactions[:FOUND_LIMIT] if searching else transactions:
        if not days or days[-1]["date"] != tx.date:
            days.append({"date": tx.date, "spent": Decimal("0"), "items": []})
        days[-1]["items"].append(tx)
        if tx.type == tx.Type.EXPENSE:
            days[-1]["spent"] += tx.amount_base

    spent = transactions.expenses().total_base()
    earned = transactions.incomes().total_base()
    saved = moved_to_savings(household, period.start, period.end)
    bars = daily_bars(period, spent_by_day, selected_day)
    filter_names = ("q", "type", "category", "member", "account", "day", "review")
    context = {
        "form": form,
        "days": days,
        "searching": searching,
        "found": transactions.count() if searching else 0,
        "found_limit": FOUND_LIMIT,
        "period": period,
        "selected_day": selected_day,
        "bars": bars,
        "axis": [bars[0], bars[6], bars[13], bars[20], bars[-1]],
        "previous_month": period.previous().key,
        "next_month": period.next().key,
        "has_next": period.next().start <= timezone.localdate(),
        "spent": spent,
        "earned": earned,
        "balance": earned - spent - saved,
        "is_filtered": any(form.cleaned_data.get(name) for name in filter_names),
        "has_any": household.transactions.exists(),
        "has_accounts": household.accounts.filter(is_archived=False).exists(),
        "review_count": household.transactions.filter(REVIEW).count(),
        "refresh_filters": bool(request.headers.get("HX-Request")),
    }
    template = "money/_transaction_results.html" if request.headers.get("HX-Request") else "money/transaction_list.html"
    return render(request, template, context)


def transaction_export(request):
    household = request.household
    data = request.GET.copy()
    if not data.get("month"):
        data["month"] = household.period().key
    form = TransactionFilterForm(data, household=household)
    form.is_valid()
    base = household.transactions.select_related("category", "account", "to_account", "member__user", "payment_match")
    transactions = form.filter(base).order_by("date", "created_at")
    content = build_workbook(household, transactions, timezone.localdate())
    response = HttpResponse(content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{file_name(form.period)}"'
    return response


CHANGED = ("transactionsChanged", "accountsChanged", "paymentsChanged", "closeModal")


def transaction_form(request, transaction=None, initial=None):
    form = TransactionForm(
        request.POST or None,
        instance=transaction,
        initial=initial,
        household=request.household,
        membership=request.membership,
    )
    if request.method == "POST" and form.is_valid():
        is_new = form.instance.pk is None
        if is_new:
            form.instance.created_by = request.user
        form.instance.needs_review = False
        try:
            tx = form.save()
        except RateNotFound:
            form.add_error("amount", _("Немає курсу валюти на цю дату. Спробуйте пізніше."))
        else:
            if tx.category and tx.title != tx.category.name:
                remember(tx)
            message = _("Операцію додано") if is_new else _("Зміни збережено")
            if tx.is_transfer and absorb_halves(tx):
                message = _("Збережено як переказ і об'єднано з другою половиною")
            closed = matching.recognise(tx) if is_new else None
            if closed:
                message = _("Операцію додано, платіж «%(name)s» закрито") % {"name": closed.title}
            return toast_response(request, message, events=CHANGED)
    context = {
        "match": getattr(transaction, "payment_match", None),
        "form": form,
        "transaction": transaction,
        "maybe_transfer": transaction is not None and not transaction.is_transfer and looks_like_transfer(transaction),
    }
    return render(request, "money/_transaction_form.html", context)


def transaction_create(request):
    if not request.household.accounts.filter(is_archived=False).exists():
        return render(request, "money/_need_account.html")
    initial = {name: request.GET[name] for name in ("type", "account", "to_account") if request.GET.get(name)}
    return transaction_form(request, initial=initial)


def transaction_month(request):
    pk = parse_id(request.GET.get("transaction"))
    transaction = request.household.transactions.filter(pk=pk).first() if pk else None
    form = TransactionForm(request.GET, instance=transaction, household=request.household, membership=request.membership)
    form.is_valid()
    return render(request, "money/_month_choice.html", {"month": form.month_choice()})


def transaction_edit(request, pk):
    transaction = get_object_or_404(request.household.transactions.select_related("created_by"), pk=pk)
    return transaction_form(request, transaction)


def transaction_category(request, pk):
    operations = request.household.transactions.select_related("category", "account").exclude(type=Transaction.Type.TRANSFER)
    operation = operations.filter(pk=pk).first()
    if operation is None:
        messages.info(request, _("Цю операцію вже видалили або вона стала переказом."))
        return redirect("money:transactions")
    categories = request.household.categories.filter(kind=operation.type, is_archived=False)
    if request.method == "POST":
        category = categories.filter(pk=parse_id(request.POST.get("category"))).first()
        if category:
            choose_category(operation, category)
        return redirect("money:transaction_category", pk=pk)
    return render(request, "money/transaction_category.html", {"tx": operation, "categories": categories})


def transaction_delete(request, pk):
    transaction = get_object_or_404(request.household.transactions, pk=pk)
    if request.method != "POST":
        return render(request, "money/_transaction_delete.html", {"transaction": transaction})

    request.session[UNDO_KEY] = snapshot(transaction)
    matching.remove(transaction)
    return toast_response(request, _("Операцію видалено"), reverse("money:transaction_undo"), events=CHANGED)


@require_POST
def transaction_not_duplicate(request, pk):
    transaction = get_object_or_404(request.household.transactions, pk=pk)
    transaction.duplicate_of = None
    transaction.save(update_fields=["duplicate_of"])
    return toast_response(request, _("Позначено як окрему операцію"), events=CHANGED)


@require_POST
def transaction_undo(request):
    data = request.session.pop(UNDO_KEY, None)
    if data is None:
        return toast_response(request, _("Цю операцію вже не можна повернути"))
    if restore(request.household, data) is None:
        return toast_response(request, _("Не вдалося повернути: рахунок або категорію вже видалено"))
    return toast_response(request, _("Операцію повернуто"), events=CHANGED)


def account_list(request):
    household = request.household
    today = timezone.localdate()
    archived = request.GET.get("archived") == "1"
    accounts = load_accounts(household, today, archived=archived)

    month_start = today.replace(day=1)
    used = used_account_ids(household)
    received, spent = month_flows(household, month_start, today)
    for index, account in enumerate(accounts):
        account.tone = tone_for(index)
        account.can_delete = account.pk not in used
        account.received, account.spent = received[account.pk], spent[account.pk]

    active = accounts if not archived else []
    total = sum((a.converted for a in active if a.converted is not None), Decimal("0"))
    add_jars(household, accounts)
    groups = group_accounts(accounts, request.membership)
    for index, group in enumerate(groups):
        group.tone = tone_for(index)
        group.percent = round(group.total / total * 100) if total > 0 else 0
    context = {
        "accounts": accounts,
        "groups": groups,
        "archived": archived,
        "archived_count": household.accounts.filter(is_archived=True).count(),
        "total": total,
        "rates": rate_changes(today),
        "today": today,
    }
    template = "money/_account_list.html" if request.headers.get("HX-Request") else "money/account_list.html"
    return render(request, template, context)


def tone_for(index):
    return ACCOUNT_TONES[index % len(ACCOUNT_TONES)]


ACCOUNT_TONES = [1, 2, 3, 5, 7, 4, 6]
ACCOUNTS_CHANGED = ("accountsChanged", "closeModal")


def first_operation(request, account):
    """The account was only needed to add an operation, so go on with that form."""
    form = TransactionForm(initial={"account": account.pk}, household=request.household, membership=request.membership)
    response = render(request, "money/_transaction_form.html", {"form": form})
    response["HX-Trigger"] = json.dumps({"accountsChanged": True})
    return response


def account_form(request, account=None, initial=None):
    then_operation = request.GET.get("then") == "operation"
    form = AccountForm(request.POST or None, instance=account, initial=initial, household=request.household)
    if request.method == "POST" and form.is_valid():
        form.save()
        if "kind" in form.changed_data:
            settle_all(request.household)
        if account is None and then_operation:
            return first_operation(request, form.instance)
        message = _("Рахунок додано") if account is None else _("Зміни збережено")
        return toast_response(request, message, events=ACCOUNTS_CHANGED)
    return render(request, "money/_account_form.html", {"form": form, "account": account, "then_operation": then_operation})


def account_create(request):
    kind = request.GET.get("kind")
    return account_form(request, initial={"kind": kind} if kind in Account.Kind.values else None)


def account_edit(request, pk):
    return account_form(request, get_object_or_404(request.household.accounts, pk=pk))


def account_archive(request, pk):
    account = get_object_or_404(request.household.accounts, pk=pk)
    if request.method != "POST":
        shown = load_accounts(request.household, timezone.localdate(), archived=account.is_archived)
        account = next(item for item in shown if item.pk == account.pk)
        return render(request, "money/_account_archive.html", {"account": account})
    account.is_archived = not account.is_archived
    account.save(update_fields=["is_archived"])
    message = _("Рахунок перенесено в архів") if account.is_archived else _("Рахунок повернуто з архіву")
    return toast_response(request, message, events=ACCOUNTS_CHANGED)


def used_account_ids(household):
    used = set(household.transactions.values_list("account_id", flat=True))
    used |= set(household.transactions.exclude(to_account=None).values_list("to_account_id", flat=True))
    used |= set(household.recurring_payments.values_list("account_id", flat=True))
    used |= set(household.goals.exclude(account=None).values_list("account_id", flat=True))
    return used


@require_POST
def account_delete(request, pk):
    account = get_object_or_404(request.household.accounts, pk=pk)
    goal = account.goals.first()
    if goal:
        return toast_response(request, _("Рахунок рахує ціль «%(name)s», спершу змініть її") % {"name": goal.name})
    if account.pk in used_account_ids(request.household):
        return toast_response(request, _("По рахунку є операції або регулярні платежі, його можна лише сховати в архів"))
    account.delete()
    return toast_response(request, _("Рахунок видалено"), events=ACCOUNTS_CHANGED)


def valuation_create(request, pk):
    account = get_object_or_404(request.household.accounts, pk=pk, kind=Account.Kind.INVESTMENT)
    form = ValuationForm(request.POST or None, account=account)
    if request.method == "POST" and form.is_valid():
        form.save()
        return toast_response(request, _("Вартість оновлено"), events=ACCOUNTS_CHANGED)
    return render(request, "money/_valuation_form.html", {"form": form, "account": account})
