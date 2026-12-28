import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.budgets.months import settle_all
from apps.core.dashboard import Overview
from apps.money.models import Category, Transaction


def day(month, number):
    return datetime.date(2026, month, number)


NEW_MONTH = day(12, 20)


@pytest.fixture
def family(home):
    home.month_start_day = 20
    home.save()
    return home


@pytest.fixture
def jar(family):
    return family.accounts.create(name="Банка", kind="savings")


@pytest.fixture
def add(family, mono, salary):
    def create(date, type="income", amount="1000", **fields):
        if type == "income":
            fields.setdefault("category", salary)
        return Transaction.objects.create(household=family, account=mono, type=type, amount=Decimal(amount), title="x", date=date, **fields)

    return create


def counted(tx):
    return Transaction.objects.get(pk=tx.pk).budget_date


@pytest.mark.parametrize("number, moves", [(16, False), (17, True), (18, True), (19, True), (20, False)])
def test_only_last_three_days_of_salary_move(add, number, moves):
    tx = add(day(12, number))

    assert counted(tx) == (NEW_MONTH if moves else day(12, number))


def test_gift_and_expense_stay(add, family, food):
    gift = family.categories.get(kind="income", name="Подарунки")

    assert counted(add(day(12, 18), category=gift)) == day(12, 18)
    assert counted(add(day(12, 18), type="expense", category=food)) == day(12, 18)


def test_own_choice_of_income_categories_decides(add, family, yura):
    gift = family.categories.get(kind="income", name="Подарунки")
    yura.income_categories.set([gift])
    settle_all(family)

    assert counted(add(day(12, 18), category=gift, member=yura)) == NEW_MONTH
    assert counted(add(day(12, 18), member=yura)) == day(12, 18)


def test_savings_follow_salary_whichever_is_added_first(add, jar, yura):
    saved = add(day(12, 19), type="transfer", to_account=jar, member=yura)
    assert counted(saved) == day(12, 19)

    salary = add(day(12, 18), member=yura)
    assert counted(saved) == NEW_MONTH

    salary.date = day(12, 10)
    salary.save()
    assert counted(saved) == day(12, 19)

    salary.date = day(12, 18)
    salary.save()
    salary.delete()
    assert counted(saved) == day(12, 19)


def test_savings_before_salary_or_of_other_person_stay(add, jar, yura, olya):
    add(day(12, 18), member=yura)

    assert counted(add(day(12, 17), type="transfer", to_account=jar, member=yura)) == day(12, 17)
    assert counted(add(day(12, 19), type="transfer", to_account=jar, member=olya)) == day(12, 19)
    assert counted(add(day(12, 19), type="transfer", to_account=jar)) == NEW_MONTH


def test_transfer_between_cards_and_from_savings_stay(add, jar, cash, mono):
    add(day(12, 18))
    back = Transaction.objects.create(
        household=mono.household, account=jar, to_account=mono, type="transfer", amount=5, title="x", date=day(12, 19)
    )

    assert counted(add(day(12, 19), type="transfer", to_account=cash)) == day(12, 19)
    assert counted(back) == day(12, 19)


def test_manual_choice_wins_and_savings_follow_it(add, jar):
    early = add(day(12, 16), month_choice="next")
    saved = add(day(12, 16), type="transfer", to_account=jar)
    assert (counted(early), counted(saved)) == (NEW_MONTH, NEW_MONTH)

    early.month_choice = ""
    early.save()
    assert (counted(early), counted(saved)) == (day(12, 16), day(12, 16))

    kept = add(day(12, 18), month_choice="this")
    assert counted(kept) == day(12, 18)


def test_new_month_is_not_richer_by_saved_money(add, family, jar):
    add(day(12, 18), amount="40000")
    add(day(12, 19), type="transfer", amount="10000", to_account=jar)

    new, old = Overview(family, today=day(12, 28)), Overview(family, today=day(12, 19))

    assert (new.earned, new.saved, new.left) == (Decimal("40000"), Decimal("10000"), Decimal("30000"))
    assert (old.earned, old.saved, old.left) == (0, 0, 0)


def test_settings_change_recounts_history(client, add, family, yura):
    tx = add(day(12, 18), member=yura)
    client.force_login(yura.user)

    client.post(reverse("households:month_start"), {"day": "1"})
    assert counted(tx) == day(12, 18)

    client.post(reverse("households:month_start"), {"day": "20"})
    assert counted(tx) == NEW_MONTH


def test_merging_salary_category_recounts(client, add, family, yura, salary):
    bonus = family.categories.create(kind=Category.Kind.INCOME, name="Премія")
    tx = add(day(12, 18), category=bonus, member=yura)
    assert counted(tx) == day(12, 18)
    client.force_login(yura.user)

    client.post(reverse("money:category_merge", args=[bonus.pk]), {"target": salary.pk})

    assert counted(tx) == NEW_MONTH


def form_data(mono, category, date, **fields):
    return {
        "type": "income", "amount": "9500", "title": "Аванс", "category": category.pk, "account": mono.pk,
        "when": "other", "date": date.isoformat(), "member": "", **fields,
    }


def test_choice_in_form(client, family, yura, mono, salary):
    client.force_login(yura.user)
    url = reverse("money:transaction_create")

    client.post(url, form_data(mono, salary, day(12, 16), month_auto="this", month_choice="next"))
    tx = family.transactions.get()
    assert (tx.month_choice, tx.budget_date) == ("next", NEW_MONTH)

    edit = reverse("money:transaction_edit", args=[tx.pk])
    assert 'value="next" checked' in client.get(edit).content.decode()
    client.post(edit, form_data(mono, salary, day(12, 16), month_auto="this", month_choice="this"))
    tx.refresh_from_db()
    assert (tx.month_choice, tx.budget_date) == ("", day(12, 16))


def test_form_keeps_automatic_choice_empty(client, family, yura, mono, salary):
    client.force_login(yura.user)

    client.post(reverse("money:transaction_create"), form_data(mono, salary, day(12, 18), month_auto="next", month_choice="next"))

    tx = family.transactions.get()
    assert (tx.month_choice, tx.budget_date) == ("", NEW_MONTH)


@pytest.mark.parametrize("date, picked", [(day(12, 18), "next"), (day(12, 16), "this"), (day(12, 5), None)])
def test_choice_is_offered_near_the_border(client, family, yura, mono, salary, date, picked):
    client.force_login(yura.user)

    html = client.get(reverse("money:transaction_month"), form_data(mono, salary, date)).content.decode()

    if picked:
        assert f'value="{picked}" checked' in html
        assert "до 19 грудня" in html and "з 20 грудня" in html
    else:
        assert "month_choice" not in html


def test_choice_part_survives_bad_input(client, family, yura, mono):
    client.force_login(yura.user)

    for query in ({}, {"date": "abc", "when": "other"}, {"transaction": "abc"}, {"type": "transfer", "when": "today"}, {"category": "x", "account": "\x00"}):
        assert client.get(reverse("money:transaction_month"), query).status_code == 200


def test_undo_keeps_choice(client, add, family, yura):
    tx = add(day(12, 16), month_choice="next")
    client.force_login(yura.user)

    client.post(reverse("money:transaction_delete", args=[tx.pk]))
    client.post(reverse("money:transaction_undo"))

    assert counted(tx) == NEW_MONTH


def test_daily_job_fills_rows_saved_by_old_version(add, family):
    from apps.core.daily import run_daily

    tx = add(day(12, 18))
    Transaction.objects.update(budget_date=None)

    run_daily()

    assert counted(tx) == NEW_MONTH
