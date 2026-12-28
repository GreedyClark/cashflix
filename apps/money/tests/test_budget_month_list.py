import datetime
from decimal import Decimal
from io import BytesIO

import pytest
from django.urls import reverse
from openpyxl import load_workbook

from apps.budgets.periods import Period
from apps.core.dashboard import Overview
from apps.money.models import Transaction

URL = reverse("money:transactions")
OCTOBER = {"month": "2026-10"}


def day(month, number):
    return datetime.date(2026, month, number)


@pytest.fixture
def yura_client(client, yura):
    client.force_login(yura.user)
    return client


@pytest.fixture
def twentieth(home, mono, food, salary):
    home.month_start_day = 20
    home.save()

    def add(title, amount, date, category=food, type="expense"):
        home.transactions.create(account=mono, title=title, amount=Decimal(amount), date=date, category=category, type=type)

    add("До початку", "7", day(10, 19))
    add("Перший день", "100", day(10, 20))
    add("Останній день", "200", day(11, 19))
    add("Наступний місяць", "9", day(11, 20))
    add("Рання зарплата", "1000", day(10, 18), salary, "income")
    add("Зарплата в кінці", "5000", day(11, 18), salary, "income")
    return home


def titles(response):
    return [tx.title for group in response.context["days"] for tx in group["items"]]


def test_list_covers_budget_month(yura_client, twentieth):
    response = yura_client.get(URL, OCTOBER)

    assert titles(response) == ["Останній день", "Перший день", "Рання зарплата"]
    assert (response.context["spent"], response.context["earned"]) == (Decimal("300"), Decimal("1000"))
    assert "20 жовтня – 19 листопада" in response.content.decode()
    assert (response.context["previous_month"], response.context["next_month"]) == ("2026-09", "2026-11")


def test_every_operation_is_in_exactly_one_month(yura_client, twentieth):
    shown = sum((titles(yura_client.get(URL, {"month": f"2026-{number:02}"})) for number in range(8, 13)), [])

    assert sorted(shown) == sorted(twentieth.transactions.values_list("title", flat=True))


def test_chart_has_bar_for_each_day_of_period(yura_client, twentieth):
    bars = yura_client.get(URL, OCTOBER).context["bars"]

    assert (len(bars), bars[0]["date"], bars[-1]["date"]) == (31, day(10, 20), day(11, 19))
    assert (bars[0]["amount"], bars[-1]["amount"]) == (Decimal("100"), Decimal("200"))


def test_day_filter_picks_date_inside_period(yura_client, twentieth):
    first = yura_client.get(URL, {**OCTOBER, "day": 20})
    late = yura_client.get(URL, {**OCTOBER, "day": 18})

    assert (first.context["selected_day"], titles(first)) == (day(10, 20), ["Перший день"])
    assert (late.context["selected_day"], titles(late)) == (day(11, 18), ["Зарплата в кінці"])


@pytest.mark.parametrize("start_day", [1, 5, 20, 28])
def test_totals_match_overview(yura_client, home, mono, cash, food, salary, start_day):
    home.month_start_day = start_day
    home.save()
    today = datetime.date.today()
    for back in range(70):
        date = today - datetime.timedelta(days=back)
        Transaction.objects.create(household=home, account=mono, category=food, amount=Decimal(10 + back), date=date, title="x")
        Transaction.objects.create(household=home, account=mono, category=salary, type="income", amount=Decimal(100 + back), date=date, title="y")
    jar = home.accounts.create(name="Банка", kind="savings")
    Transaction.objects.create(household=home, account=mono, to_account=jar, type="transfer", amount=Decimal("55"), date=today, title="z")

    context = yura_client.get(URL).context
    overview = Overview(home)

    assert (context["spent"], context["earned"], context["balance"]) == (overview.spent, overview.earned, overview.left)


def test_excel_follows_budget_month(yura_client, twentieth):
    response = yura_client.get(reverse("money:transaction_export"), OCTOBER)
    book = load_workbook(BytesIO(response.content))

    shown = [row[2] for row in book["Операції"].iter_rows(min_row=2, values_only=True) if row[2]]
    assert shown == ["Рання зарплата", "Перший день", "Останній день"]
    months = {row[0]: row[1:3] for row in book["По місяцях"].iter_rows(min_row=2, values_only=True)}
    label = Period.starting(day(10, 20), 20).label
    assert months[label] == (1000, 300)
