import pytest
from django.urls import reverse
from django.utils import timezone

MONTHS = ["0001-01", "9999-12", "abc", "%00", "2026-13"]
IDS = ["abc", "%00", "²", "-1", "9" * 40]


@pytest.mark.parametrize("url", [
    *[f"/?member={value}" for value in IDS],
    *[f"/operations/?month={value}" for value in MONTHS],
    *[f"/operations/export/?month={value}" for value in MONTHS],
    *[f"/budget/?month={value}" for value in MONTHS],
    *[f"/budget/hints/?category={value}" for value in IDS],
    *[f"/budget/hints/?category=1&member={value}" for value in IDS],
    *[f"/budget/percent/?percent=10&member={value}" for value in IDS],
    *[f"/budget/percent/?percent=10&category={value}" for value in IDS],
    *[f"/budget/percent/?percent={value}" for value in ("NaN", "sNaN", "Infinity", "-5", "abc")],
])
def test_bad_parameters_do_not_break_pages(auth_client, url):
    assert auth_client.get(url).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("url", ["/join/%00/", "/join/я/", "/tasks/daily/я/", "/tasks/daily/%00/", "/api/monobank/%00/"])
def test_bad_links_are_not_found(client, settings, url):
    settings.CRON_SECRET = "secret"

    assert client.get(url).status_code == 404


def test_far_month_falls_back_to_current(auth_client):
    response = auth_client.get(reverse("money:transactions"), {"month": "9999-12"})

    assert response.context["period"].start == timezone.localdate().replace(day=1)


def test_normal_month_still_opens(auth_client):
    assert auth_client.get(reverse("money:transactions"), {"month": "2026-03"}).context["period"].start.month == 3
    assert auth_client.get(reverse("budgets:budget"), {"month": "2026-03"}).context["period"].start.month == 3


@pytest.mark.parametrize("value", ["abc", "\x00", "²", "9" * 40])
@pytest.mark.parametrize("name, data", [
    ("budgets:limit_create", {"kind": "amount", "amount": "100"}),
    ("recurring:payment_create", {"type": "expense", "title": "Дім", "amount": "5", "period": "monthly", "start_date": "2026-11-01"}),
    ("money:transaction_create", {"type": "expense", "title": "Кава", "amount": "5", "when": "today"}),
    ("goals:goal_create", {"name": "Море", "target_amount": "100", "mode": "account"}),
])
def test_forged_form_fields_are_form_errors(client, yura, mono, name, data, value):
    client.force_login(yura.user)

    response = client.post(reverse(name), {**data, "category": value, "account": value, "member": value})

    assert response.status_code == 200
    assert response.context["form"].errors


@pytest.mark.parametrize("value", ["abc", "\x00", "²", "9" * 40])
def test_forged_income_categories_are_ignored(client, yura, salary, value):
    client.force_login(yura.user)

    client.post(reverse("households:income_categories"), {"category": [value, salary.pk]})

    assert list(yura.income_categories.all()) == [salary]


@pytest.mark.parametrize("value, shown", [
    ("3500", "3500"), ("3500.00", "3500"), ("1e100000000", ""), ("1e9", ""), ("9" * 5000, ""), ("NaN", ""), ("abc", ""), ("-5", ""),
])
def test_limit_amount_hint_takes_only_normal_amounts(auth_client, value, shown):
    response = auth_client.get(reverse("budgets:limit_amount"), {"value": value})

    assert response.status_code == 200
    assert response.context["form"].initial["amount"] == shown
