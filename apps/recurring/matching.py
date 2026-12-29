"""Recognises operations that pay a recurring payment, so one event is not counted twice."""
import datetime
import re
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.money.categorize import merchant_key
from apps.money.models import Transaction
from apps.money.rates import RateNotFound

from .models import PaymentAlias, PaymentMatch, RecurringPayment
from .services import lock

EARLY = datetime.timedelta(days=3)
LATE = datetime.timedelta(days=5)
APPROXIMATE = Decimal("0.15")
FOREIGN = Decimal("0.05")
SITE_ENDINGS = {"com", "ua", "net", "org", "www"}


def on_time(date, due):
    return due - EARLY <= date <= due + LATE


def words_of(title):
    return {word for word in re.split(r"[\s.&]+", merchant_key(title)) if word and word not in SITE_ENDINGS}


def same_name(payment, title, aliases):
    key = merchant_key(title)
    if not key:
        return False
    if key in aliases.get(payment.pk, ()):
        return True
    words, wanted = words_of(title), words_of(payment.title)
    return bool(words and wanted) and (wanted <= words or words <= wanted)


def close_amount(payment, amount, date, category_id, named):
    try:
        expected = payment.account_amount(date)
    except RateNotFound:
        return False
    if amount == expected:
        return True
    limit = APPROXIMATE if payment.is_approximate else FOREIGN if payment.is_foreign else Decimal("0")
    # a rough amount alone says too little about an operation with another name
    return abs(amount - expected) <= expected * limit and (named or category_id == payment.category_id)


def recorded(payment, date):
    """The operation CashFlix created for this payment around the given date."""
    return payment.household.transactions.filter(
        source=Transaction.Source.RECURRING, account=payment.account, type=payment.type, title=payment.title,
        date__gte=date - LATE, date__lte=date + EARLY,
    ).order_by("-date").first()


def find(household, *, account, kind, amount, title, date, category_id=None):
    """Returns (payment, recorded operation or None, whether the name matches), the best candidate first."""
    if amount <= 0 or kind == Transaction.Type.TRANSFER:
        return None
    payments = list(
        household.recurring_payments.filter(account=account, type=kind).select_related("account", "household", "category")
    )
    aliases = {}
    for alias in PaymentAlias.objects.filter(payment__in=payments):
        aliases.setdefault(alias.payment_id, set()).add(alias.key)
    found = []
    for payment in payments:
        named = same_name(payment, title, aliases)
        if not close_amount(payment, amount, date, category_id, named):
            continue
        if payment.is_active and on_time(date, payment.next_date):
            found.append((not named, abs((date - payment.next_date).days), payment.pk, payment, None))
        operation = recorded(payment, date)
        if operation:
            found.append((not named, abs((date - operation.date).days), payment.pk, payment, operation))
    if not found:
        return None
    other_name, _days, _pk, payment, operation = min(found, key=lambda row: row[:3])
    return payment, operation, not other_name


def take_category(payment, operation):
    if operation.needs_review and operation.category_id != payment.category_id:
        operation.category = payment.category
        operation.needs_review = False
        operation.save()


@transaction.atomic
def close(payment, operation):
    """Marks the payment as paid by the operation."""
    payment = lock(payment.pk)
    if payment is None or not on_time(operation.date, payment.next_date):
        return False
    due = payment.next_date
    payment.next_date = payment.following_date(due)
    payment.save(update_fields=["next_date"])
    PaymentMatch.objects.update_or_create(
        transaction=operation, defaults={"payment": payment, "due": due, "is_confirmed": True}
    )
    take_category(payment, operation)
    return True


def merge_into_recorded(household, *, account, kind, amount, title, source, occurred_at, external_id):
    """The bank has sent an operation that CashFlix already wrote down by schedule: keep one of them."""
    date = timezone.localdate(occurred_at)
    match = find(household, account=account, kind=kind, amount=amount, title=title, date=date)
    if not match or not match[1] or not match[2]:
        return None
    payment, operation, _named = match
    due = operation.date
    operation.source, operation.external_id, operation.occurred_at = source, external_id, occurred_at
    if (operation.date, operation.amount) != (date, amount):
        operation.date, operation.amount, operation.rate = date, amount, None
    with transaction.atomic():
        operation.save()
        PaymentMatch.objects.update_or_create(
            transaction=operation, defaults={"payment": payment, "due": due, "is_confirmed": True}
        )
    return operation


def recognise(operation):
    """Closes the payment a new operation pays for, or leaves a question. Returns the closed payment."""
    match = find(
        operation.household, account=operation.account, kind=operation.type, amount=operation.amount,
        title=operation.title, date=operation.date, category_id=operation.category_id,
    )
    if not match:
        return None
    payment, written, named = match
    if named and written is None and close(payment, operation):
        return payment
    PaymentMatch.objects.get_or_create(
        transaction=operation, defaults={"payment": payment, "due": written.date if written else payment.next_date}
    )
    return None


@transaction.atomic
def confirm(match):
    payment, operation = match.payment, match.transaction
    written = recorded(payment, operation.date)
    if payment.is_active and match.due == payment.next_date:
        done = close(payment, operation)
    elif written and written.pk != operation.pk:
        written.delete()
        match.is_confirmed = True
        match.save(update_fields=["is_confirmed"])
        take_category(payment, operation)
        done = True
    else:
        done = False
    if not done:
        match.delete()
        return False
    key = merchant_key(operation.title)
    if key:
        PaymentAlias.objects.get_or_create(payment=payment, key=key)
    return True


@transaction.atomic
def undo(match, forget=True):
    """The operation did not pay this payment, so the payment is due again."""
    payment = RecurringPayment.objects.select_for_update(of=("self",)).get(pk=match.payment_id)
    if match.is_confirmed and payment.next_date == payment.following_date(match.due):
        payment.next_date = match.due
        payment.save(update_fields=["next_date"])
    if forget:
        PaymentAlias.objects.filter(payment=payment, key=merchant_key(match.transaction.title)).delete()
    match.delete()


@transaction.atomic
def remove(operation):
    """Deletes an operation; a payment that a person marks as paid by hand becomes due again."""
    match = PaymentMatch.objects.filter(transaction=operation).select_related("payment", "transaction").first()
    if match and match.payment.is_manual:
        undo(match, forget=False)
    Transaction.objects.select_related("household").get(pk=operation.pk).delete()
