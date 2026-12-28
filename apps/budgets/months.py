"""Decides in which budget month an operation counts.

`budget_date` is the operation's own date, or the first day of the next month when it is moved there.
"""
import datetime

from .periods import Period

EARLY_SALARY_DAYS = 3
CHOICE_DAYS = 10
LIVE_KINDS = ("card", "cash")


def next_month_start(date, start_day):
    return Period.containing(date, start_day).end + datetime.timedelta(days=1)


def days_before_next(date, start_day):
    return (next_month_start(date, start_day) - date).days


def can_choose(date, start_day):
    return days_before_next(date, start_day) <= CHOICE_DAYS


def salary_categories(household):
    from .income import counted_categories

    incomes = list(household.categories.filter(kind="income"))
    members = household.memberships.prefetch_related("income_categories")
    chosen = {membership.pk: counted_categories(household, membership, incomes) for membership in members}
    chosen[None] = set().union(*chosen.values()) if chosen else set()
    return chosen


def is_salary(tx, salaries):
    return tx.type == "income" and tx.category_id in salaries.get(tx.member_id, ())


def is_saving(tx):
    return tx.type == "transfer" and tx.account.kind in LIVE_KINDS and tx.to_account.kind not in LIVE_KINDS


def moved(tx, start_day, salaries, early):
    if tx.month_choice:
        return tx.month_choice == "next"
    if start_day == 1:
        return False
    if is_salary(tx, salaries):
        return days_before_next(tx.date, start_day) <= EARLY_SALARY_DAYS
    return is_saving(tx) and any(
        salary.date <= tx.date and (salary.member_id == tx.member_id or None in (salary.member_id, tx.member_id))
        for salary in early
    )


def settle(household, date, salaries=None):
    """Recounts the last days of the budget month that contains `date`."""
    start_day = household.month_start_day
    next_start = next_month_start(date, start_day)
    first = next_start - datetime.timedelta(days=CHOICE_DAYS)
    if date < first:
        return
    salaries = salary_categories(household) if salaries is None else salaries
    rows = list(
        household.transactions.filter(date__gte=first, date__lt=next_start)
        .select_related("account", "to_account")
        .only("type", "date", "budget_date", "month_choice", "category", "member", "account__kind", "to_account__kind")
    )
    early = [tx for tx in rows if is_salary(tx, salaries) and moved(tx, start_day, salaries, ())]
    for tx in rows:
        budget_date = next_start if moved(tx, start_day, salaries, early) else tx.date
        if tx.budget_date != budget_date:
            household.transactions.filter(pk=tx.pk).update(budget_date=budget_date)


def settle_all(household):
    from django.db.models import F

    household.transactions.exclude(budget_date=F("date")).update(budget_date=F("date"))
    household.transactions.filter(budget_date__isnull=True).update(budget_date=F("date"))
    salaries = salary_categories(household)
    seen = set()
    for date in household.transactions.order_by().values_list("date", flat=True).distinct():
        next_start = next_month_start(date, household.month_start_day)
        if next_start not in seen and can_choose(date, household.month_start_day):
            seen.add(next_start)
            settle(household, date, salaries)


def moves_by_itself(household, tx):
    """What the automatic rule says about an operation that may not be saved yet."""
    start_day = household.month_start_day
    if start_day == 1 or not can_choose(tx.date, start_day):
        return False
    salaries = salary_categories(household)
    first = next_month_start(tx.date, start_day) - datetime.timedelta(days=CHOICE_DAYS)
    incomes = household.transactions.filter(type="income", date__gte=first, date__lte=tx.date).exclude(pk=tx.pk)
    early = [income for income in incomes if is_salary(income, salaries) and moved(income, start_day, salaries, ())]
    chosen, tx.month_choice = tx.month_choice, ""
    try:
        return moved(tx, start_day, salaries, early)
    finally:
        tx.month_choice = chosen
