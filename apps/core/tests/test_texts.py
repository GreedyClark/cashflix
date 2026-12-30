import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.assistant.briefing import build_briefing
from apps.core.templatetags.money import plural
from apps.households.services import create_household
from apps.money.models import ExchangeRate, Transaction


@pytest.mark.parametrize("number, text", [
    (0, "0 днів"), (1, "1 день"), (2, "2 дні"), (4, "4 дні"), (5, "5 днів"), (11, "11 днів"), (12, "12 днів"),
    (21, "21 день"), (22, "22 дні"), (111, "111 днів"), (114, "114 днів"),
])
def test_ukrainian_plural(number, text):
    assert plural(number, "день,дні,днів") == text


def test_error_pages_are_ukrainian(client, yura, settings):
    settings.DEBUG = False
    client.force_login(yura.user)
    missing = client.get("/operations/999999/", secure=True)

    assert missing.status_code == 404
    assert "Сторінку не знайдено" in missing.content.decode()


def test_forbidden_page_is_ukrainian(client, olya, settings):
    settings.DEBUG = False
    client.force_login(olya.user)
    response = client.post(reverse("households:invitation_create"), secure=True)

    assert response.status_code == 403
    assert "Немає доступу" in response.content.decode()


def test_server_error_page_needs_nothing(yura, client, monkeypatch, settings):
    settings.DEBUG = False
    client.force_login(yura.user)
    client.raise_request_exception = False
    monkeypatch.setattr("apps.core.views.Overview", lambda *args, **kwargs: 1 / 0)

    response = client.get("/", secure=True)

    assert response.status_code == 500
    assert "Щось зламалося" in response.content.decode()


def test_goal_date_is_genitive(client, home, yura):
    home.goals.create(name="Море", target_amount=Decimal("90000"), deadline=datetime.date(timezone.localdate().year + 1, 1, 15))
    client.force_login(yura.user)

    assert f"щоб встигнути до січня {timezone.localdate().year + 1}" in client.get("/").content.decode()


def test_money_taken_from_savings_is_said_plainly(client, home, yura, mono, salary):
    jar = home.accounts.create(name="Банка", kind="savings", opening_balance=Decimal("900"))
    home.transactions.create(account=jar, to_account=mono, type="transfer", amount=Decimal("500"), title="x")
    home.transactions.create(account=mono, category=salary, type="income", amount=Decimal("1"), title="x", date=datetime.date(2020, 1, 1))
    client.force_login(yura.user)

    assert 'Взято із заощаджень</dt><dd class="num">+500 ₴' in " ".join(client.get("/").content.decode().split())


def test_new_family_is_not_told_it_lacks_money(client, home, yura):
    client.force_login(yura.user)

    assert "Не вистачає до кінця місяця" not in client.get("/").content.decode()


def test_limit_form_shows_family_currency(client, home, yura):
    home.base_currency = "EUR"
    home.save()
    client.force_login(yura.user)

    html = client.get(reverse("budgets:limit_create")).content.decode()

    assert "€ / міс." in html and "₴ / міс." not in html


def test_assistant_does_not_get_goal_names(home):
    home.goals.create(name="Секретна мрія", target_amount=Decimal("60000"))

    text = build_briefing(home, timezone.localdate())

    assert "Секретна мрія" not in text
    assert "ціль на 60" in text


def test_renaming_keeps_exact_total_in_dollar_family(user):
    family = create_household(user, "Dollar", base_currency="USD")
    day = datetime.date(2026, 10, 1)
    ExchangeRate.objects.create(currency="USD", date=day, rate=Decimal("41.32"))
    card = family.accounts.create(name="Гривнева", currency="UAH")
    tx = Transaction.objects.create(household=family, account=card, amount=Decimal("1000000"), title="Авто", date=day)
    assert tx.amount_base == Decimal("24201.36")

    tx = Transaction.objects.get(pk=tx.pk)
    tx.title = "Машина"
    tx.save()
    tx.refresh_from_db()
    assert tx.amount_base == Decimal("24201.36")

    tx.amount = Decimal("500000")
    tx.save()
    assert abs(tx.amount_base - Decimal("12100.68")) < 1
