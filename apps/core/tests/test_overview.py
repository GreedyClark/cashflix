import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.budgets.models import Limit
from apps.core.dashboard import Overview
from apps.money.models import Account, AccountValuation, Transaction
from apps.recurring.models import RecurringPayment

TODAY = datetime.date(2026, 10, 10)


def add(home, account, amount, date, **fields):
    fields.setdefault("title", "Покупка")
    return Transaction.objects.create(household=home, account=account, amount=Decimal(amount), date=date, **fields)


@pytest.fixture
def october(home, mono, food, salary, yura, olya):
    add(home, mono, "1000", datetime.date(2026, 10, 2), category=food, member=yura)
    add(home, mono, "500", datetime.date(2026, 10, 5), category=food, member=olya)
    add(home, mono, "20000", datetime.date(2026, 10, 1), type="income", category=salary, member=yura)
    add(home, mono, "1200", datetime.date(2026, 9, 3), category=food, member=yura)


def test_kpis_and_spending(home, october):
    overview = Overview(home, today=TODAY)
    kpis = overview.kpis()
    spending = overview.spending()

    assert kpis["spent"] == Decimal("1500")
    assert kpis["earned"] == Decimal("20000")
    assert kpis["spent_change"] == 25
    assert spending["per_day"] == Decimal("150")
    assert spending["biggest_day"] == (datetime.date(2026, 10, 2), Decimal("1000"))
    assert spending["chart"]["current"][9] == 1500.0
    assert spending["chart"]["forecast"][-1] == 4650.0


def test_member_view_counts_only_their_operations(home, october, olya):
    overview = Overview(home, member=olya, today=TODAY)

    assert overview.kpis()["spent"] == Decimal("500")
    assert [item["amount"] for item in overview.categories()] == [Decimal("500")]


def test_balance_includes_opening_balance(home, mono, october):
    assert Overview(home, today=TODAY).total_balance == Decimal("1000") + Decimal("20000") - Decimal("2700")


def test_page_renders_for_empty_family(auth_client):
    response = auth_client.get(reverse("core:home"))

    assert response.status_code == 200
    assert "overview-data" in response.content.decode()


def test_other_family_member_param_is_ignored(client, yura, olya, user_household):
    stranger = user_household.memberships.get()
    client.force_login(yura.user)

    response = client.get(reverse("core:home"), {"member": stranger.pk})

    assert response.context["member"] is None


def test_left_for_month_subtracts_savings(home, mono, food, salary):
    import datetime
    from decimal import Decimal

    from apps.core.dashboard import Overview
    from apps.money.models import Account, Transaction

    jar = Account.objects.create(household=home, name="Банка", kind=Account.Kind.SAVINGS)
    today = datetime.date(2026, 10, 20)
    Transaction.objects.create(household=home, account=mono, category=salary, type="income", amount=Decimal("30000"), date=datetime.date(2026, 10, 2), title="ЗП")
    Transaction.objects.create(household=home, account=mono, category=food, amount=Decimal("8000"), date=datetime.date(2026, 10, 5), title="x")
    Transaction.objects.create(household=home, account=mono, to_account=jar, type="transfer", amount=Decimal("5000"), date=datetime.date(2026, 10, 6), title="У банку")

    kpis = Overview(home, today=today).kpis()

    assert (kpis["left"], kpis["saved"]) == (Decimal("17000"), Decimal("5000"))
    assert kpis["live"] == Decimal("18000") and kpis["capital"] == Decimal("23000")


def test_forecast_adds_unpaid_recurring(home, mono, food):
    add(home, mono, "1000", datetime.date(2026, 10, 5), category=food)
    RecurringPayment.objects.create(household=home, title="Квартира", amount=Decimal("12000"), account=mono, category=food, start_date=datetime.date(2026, 10, 28))

    overview = Overview(home, today=TODAY)

    assert overview.forecast_total == Decimal("1000") + Decimal("100") * 21 + Decimal("12000")


def test_savings_forecast_counts_expected_salary(home, mono, food, salary, yura):
    add(home, mono, "20000", datetime.date(2026, 10, 1), type="income", category=salary, member=yura)
    add(home, mono, "2000", datetime.date(2026, 10, 5), category=food, member=yura)
    RecurringPayment.objects.create(
        household=home, title="Зарплата Олі", type="income", amount=Decimal("20000"), account=mono,
        category=salary, start_date=datetime.date(2026, 10, 25),
    )

    kpis = Overview(home, today=TODAY).kpis()

    assert kpis["expected"] == Decimal("20000")
    assert kpis["savings"] == round((Decimal("40000") - Decimal("6200")) / Decimal("40000") * 100)


def test_no_savings_forecast_in_first_days(home, october):
    assert Overview(home, today=datetime.date(2026, 10, 3)).kpis()["savings"] is None


def test_one_big_purchase_is_not_repeated_in_forecast(home, mono, food):
    add(home, mono, "300", datetime.date(2026, 10, 2), category=food)
    add(home, mono, "300", datetime.date(2026, 10, 3), category=food)
    add(home, mono, "30000", datetime.date(2026, 10, 4), category=food)

    overview = Overview(home, today=TODAY)

    assert overview.daily_pace == Decimal("150")
    assert overview.forecast_total == Decimal("30600") + Decimal("150") * 21


def test_personal_view_skips_shared_payments_and_accounts(home, mono, food, yura):
    mono.owner = None
    mono.save()
    RecurringPayment.objects.create(household=home, title="Квартира", amount=Decimal("12000"), account=mono, category=food, start_date=datetime.date(2026, 10, 28))
    RecurringPayment.objects.create(household=home, title="Спортзал", amount=Decimal("900"), account=mono, category=food, member=yura, start_date=datetime.date(2026, 10, 28))

    overview = Overview(home, member=yura, today=TODAY)

    assert overview.recurring_left == Decimal("900")
    assert [p.title for p in overview.upcoming(days=30)] == ["Спортзал"]
    assert overview.kpis()["live"] == Decimal("0")


@pytest.mark.parametrize("mode", ["auto", "remind"])
def test_overdue_payment_stays_in_forecast(home, mono, food, salary, mode):
    add(home, mono, "20000", datetime.date(2026, 10, 1), type="income", category=salary)
    RecurringPayment.objects.create(
        household=home, title="Оренда", amount=Decimal("5000"), account=mono, category=food,
        start_date=TODAY - datetime.timedelta(days=3), mode=mode,
    )

    overview = Overview(home, today=TODAY)

    assert overview.recurring_left == Decimal("5000")
    assert overview.spending()["room"] == Decimal("15000")


def test_query_count_does_not_grow_with_investments(client, home, yura, mono, django_assert_max_num_queries):
    client.force_login(yura.user)
    for number in range(12):
        fund = Account.objects.create(household=home, name=f"Фонд {number}", kind="investment", opening_balance=Decimal("100"))
        add(home, mono, "10", TODAY, type="transfer", to_account=fund)
        AccountValuation.objects.create(account=fund, date=TODAY, value=Decimal("120"))
        home.goals.create(name=f"Ціль {number}", target_amount=Decimal("500"), account=fund)

    for name, limit in (("core:home", 60), ("money:accounts", 30), ("goals:goals", 40)):
        with django_assert_max_num_queries(limit):
            client.get(reverse(name))


def test_limit_of_archived_category_is_hidden(home, food):
    Limit.objects.create(household=home, category=food, amount=Decimal("100"))
    food.is_archived = True
    food.save()

    assert Overview(home, today=TODAY).limits() == []


def test_left_waits_for_the_first_income(client, home, yura, mono, food, salary):
    client.force_login(yura.user)
    today = timezone.localdate()
    home.transactions.create(account=mono, category=food, member=yura, amount=Decimal("85"), date=today, title="Кава")
    html = client.get(reverse("core:home")).content.decode()
    assert "Записати дохід" in html and "Лишилось на місяць" not in html

    home.transactions.create(type="income", account=mono, category=salary, member=yura, amount=Decimal("1000"), date=today, title="ЗП")
    page = client.get(reverse("core:home"))
    assert "Записати дохід" not in page.content.decode() and "Як пораховано" in page.content.decode()
    assert page.context["kpis"]["left"] == Decimal("915")


def test_small_categories_are_folded(client, home, yura, mono):
    client.force_login(yura.user)
    for number in range(8):
        category = home.categories.create(name=f"К{number}", kind="expense")
        home.transactions.create(account=mono, category=category, amount=Decimal(100 - number), date=timezone.localdate(), title="x")
        if number == 6:
            assert not client.get(reverse("core:home")).context["more_categories"]

    page = client.get(reverse("core:home"))
    assert len(page.context["categories"]) == 6
    assert page.context["more_total"] == Decimal("187")
    assert "Ще 2 категорії" in page.content.decode()
