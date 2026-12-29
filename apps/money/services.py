import datetime
from decimal import Decimal

from django.db import transaction

from apps.budgets.months import settle_all
from apps.households.models import Membership

from .categorize import remember
from .models import Category, MerchantRule, Transaction

# titles that a bank or Apple Pay sends instead of the shop, so there is nothing to remember
NAMELESS = ("Apple Pay", "Monobank")

DEFAULT_EXPENSE_CATEGORIES = [
    ("Продукти", "shopping-cart", 1),
    ("Кафе", "coffee", 2),
    ("Транспорт", "car", 3),
    ("Комуналка", "home-bolt", 4),
    ("Підписки", "repeat", 5),
    ("Розваги", "device-gamepad-2", 6),
    ("Одяг", "shirt", 7),
    ("Здоров'я", "heart", 1),
    ("Інше", "dots", Category.OTHER_COLOR),
]

DEFAULT_INCOME_CATEGORIES = [
    ("Зарплата", "cash", 3),
    ("Подарунки", "gift", 5),
    ("Інвестиційний дохід", "chart-line", 7),
    ("Інше", "dots", Category.OTHER_COLOR),
]


def create_default_categories(household):
    rows = []
    for kind, items in (
        (Category.Kind.EXPENSE, DEFAULT_EXPENSE_CATEGORIES),
        (Category.Kind.INCOME, DEFAULT_INCOME_CATEGORIES),
    ):
        for order, (name, icon, color) in enumerate(items):
            rows.append(
                Category(household=household, kind=kind, name=name, icon=icon, color_slot=color, order=order)
            )
    return Category.objects.bulk_create(rows)

SNAPSHOT_FIELDS = [
    "type", "date", "title", "note", "account_id", "amount", "currency", "rate", "amount_base",
    "to_account_id", "to_amount", "category_id", "member_id", "source", "created_by_id", "created_at",
    "external_id", "needs_review", "occurred_at", "month_choice",
]


def snapshot(transaction):
    data = {name: getattr(transaction, name) for name in SNAPSHOT_FIELDS}
    data = {name: str(value) if value is not None else None for name, value in data.items()}
    data["pk"] = transaction.pk
    data["household_id"] = transaction.household_id
    contribution = getattr(transaction, "goal_contribution", None)
    if contribution:
        data["contribution"] = {
            "goal_id": contribution.goal_id,
            "member_id": contribution.member_id,
            "date": contribution.date.isoformat(),
            "amount": str(contribution.amount),
            "currency": contribution.currency,
            "note": contribution.note,
        }
    match = getattr(transaction, "payment_match", None)
    if match and match.is_confirmed:
        data["payment_id"] = match.payment_id
    return data


def links_exist(household, data):
    accounts = {data["account_id"], data["to_account_id"]} - {None}
    if household.accounts.filter(pk__in=accounts).count() != len(accounts):
        return False
    return data["category_id"] is None or household.categories.filter(pk=data["category_id"]).exists()


def restore_contribution(transaction, data):
    goal = transaction.household.goals.filter(pk=data["goal_id"]).first()
    if goal is None:
        return
    goal.contributions.create(
        member_id=data["member_id"],
        date=datetime.date.fromisoformat(data["date"]),
        amount=Decimal(data["amount"]),
        currency=data["currency"],
        note=data["note"],
        transaction=transaction,
    )


@transaction.atomic
def restore(household, data):
    from .models import Transaction

    pk = data["pk"]
    if data["household_id"] != household.pk or household.transactions.filter(pk=pk).exists():
        return None
    if not links_exist(household, data):
        return None
    if data.get("external_id"):
        sent_again = household.transactions.filter(source=data["source"], external_id=data["external_id"]).first()
        if sent_again:
            return sent_again
    transaction = Transaction(pk=pk, household=household)
    for field in Transaction._meta.concrete_fields:
        if field.attname in data:
            value = data[field.attname]
            setattr(transaction, field.attname, None if value is None else field.to_python(value))
    created_at = transaction.created_at
    transaction.save()
    Transaction.objects.filter(pk=pk).update(created_at=created_at)
    transaction.created_at = created_at
    if data.get("contribution"):
        restore_contribution(transaction, data["contribution"])
    if data.get("payment_id"):
        from apps.recurring.matching import close

        payment = household.recurring_payments.filter(pk=data["payment_id"]).first()
        if payment:
            close(payment, transaction)
    return transaction


@transaction.atomic
def merge_categories(source, target):
    moved = source.transactions.update(category=target)
    source.recurring_payments.update(category=target)
    MerchantRule.objects.filter(category=source).update(category=target)
    for membership in Membership.objects.filter(income_categories=source):
        membership.income_categories.add(target)
    household = source.household
    for limit in source.limits.all():
        if target.limits.filter(member=limit.member).exists():
            limit.delete()
        else:
            limit.category = target
            limit.save(update_fields=["category"])
    source.delete()
    settle_all(household)
    return moved


def choose_category(operation, category):
    operation.category, operation.needs_review = category, False
    operation.save()
    if operation.title not in NAMELESS:
        remember(operation)


TRANSFER_WORDS = ("переказ", "з картки", "на картку", "від:", "поповнення", "transfer")
PAIR_WINDOW = datetime.timedelta(days=2)


def looks_like_transfer(operation):
    title = (operation.title or "").lower()
    return any(word in title for word in TRANSFER_WORDS)


def absorb_halves(transfer):
    window = (transfer.date - PAIR_WINDOW, transfer.date + PAIR_WINDOW)
    candidates = Transaction.objects.filter(household=transfer.household, date__range=window).exclude(pk=transfer.pk)
    halves = list(
        candidates.filter(type=Transaction.Type.EXPENSE, account=transfer.account, amount=transfer.amount)
    ) + list(
        candidates.filter(type=Transaction.Type.INCOME, account=transfer.to_account, amount=transfer.to_amount)
    )
    removed = 0
    for half in halves:
        if half.needs_review or looks_like_transfer(half):
            half.delete()
            removed += 1
    return removed
