import re
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.budgets.models import Limit
from apps.core.templatetags.money import money
from apps.households.services import create_household
from apps.integrations.bot_reports import MAX_LENGTH, shorten
from apps.twofactor import telegram


@pytest.fixture
def spent(home, mono, cash, food, yura):
    salary = home.categories.get(kind="income", name="Зарплата")
    today = timezone.localdate()
    home.transactions.create(type="income", account=mono, category=salary, member=yura, amount=Decimal("30000"), date=today, title="Зарплата")
    home.transactions.create(account=mono, category=food, member=yura, amount=Decimal("4500"), date=today, title="Сільпо")


def numbers(text):
    return {re.sub(r"<.*?>", "", line).split(": ")[0]: re.sub(r"<.*?>", "", line).split(": ")[1] for line in text.split("\n") if ": " in line}


def test_month_matches_overview_page(bot, client, home, yura, spent):
    found = numbers(bot.say("/month")["text"])

    assert (found["Витрачено"], found["Дохід"]) == (money(4500), money(30000))
    assert (found["Лишилось на місяць"], found["Продукти"]) == (money(25500), money(4500))
    client.force_login(yura.user)
    page = client.get(reverse("core:home"))
    assert found["Лишилось на місяць"] == money(page.context["kpis"]["left"])
    assert money(page.context["spending"]["room_per_day"]) in bot.say("/month")["text"]


def test_month_moves_and_shortage(bot, home, mono, food, yura):
    pillow = home.accounts.create(name="Подушка", kind="savings")
    today = timezone.localdate()
    home.transactions.create(type="transfer", account=mono, to_account=pillow, amount=Decimal("700"), to_amount=Decimal("700"), date=today, title="")
    home.transactions.create(account=mono, category=food, member=yura, amount=Decimal("100"), date=today, title="Сільпо")

    text = bot.say("/month")["text"]

    assert numbers(text)["Відкладено"] == money(700)
    assert f"не вистачає {money(800)}" in text


def test_limits_show_what_is_left(bot, home, spent, food, yura, outbox):
    cafe = home.categories.get(kind="expense", name="Кафе")
    Limit.objects.create(household=home, category=cafe, member=yura, amount=Decimal("1000"))
    Limit.objects.create(household=home, category=food, amount=Decimal("4000"))

    bot.say("/limits")
    # the alert about the exceeded limit comes after the answer
    lines = outbox[0][1]["text"].split("\n")[2:]

    assert lines[0].startswith("🔴 Продукти: понад ліміт") and money(500) in lines[0]
    assert lines[1].startswith(f"🟢 Кафе ({yura.user.name}): лишилось") and money(1000) in lines[1]


def test_balance_matches_accounts_page(bot, client, home, yura, spent, usd_account, usd_rate):
    home.accounts.create(name="Старий", is_archived=True, opening_balance=Decimal("9"))

    text = bot.say("/balance")["text"]

    found = numbers(text)
    assert found["Монобанк"] == money(26500)
    assert found["Доларовий"] == money(0, "USD")
    assert "Старий" not in text
    client.force_login(yura.user)
    assert found["Капітал"] == money(client.get(reverse("money:accounts")).context["total"])


def test_currency_without_rate_is_named(bot, home, mono, usd_account):
    assert "у підсумок не входить: USD" in bot.say("/balance")["text"]


def test_empty_family_gets_an_answer(bot, home):
    assert "Рахунків ще немає" in bot.say("/balance")["text"]
    assert "Лімітів ще немає" in bot.say("/limits")["text"]
    assert "Витрачено" in bot.say("/month")["text"]


@pytest.mark.parametrize("command", ["/balance@cashflix_bot", "/BALANCE", "/balance зараз"])
def test_command_spellings(bot, home, mono, command):
    assert "Капітал" in bot.say(command)["text"]


@pytest.mark.parametrize("command", ["/month", "/limits", "/balance"])
def test_stranger_sees_no_numbers(bot, home, mono, spent, command):
    text = bot.say(command, chat=999)["text"]

    assert "підключіть" in text and "₴" not in text


def test_other_family_is_not_shown(bot, home, mono, user):
    create_household(user, "Чужий дім").accounts.create(name="Чужий рахунок")

    assert "Чужий" not in bot.say("/balance")["text"]


def test_names_are_escaped(bot, home):
    home.accounts.create(name="<b>A&B")

    assert "&lt;b&gt;A&amp;B" in bot.say("/balance")["text"]


def test_menu_is_set_once_and_its_failure_is_harmless(bot, home, mono, outbox, monkeypatch):
    cache.delete("telegram_menu")
    bot.say("/balance")
    bot.say("/balance")
    assert [method for method, _payload in outbox].count("setMyCommands") == 1

    cache.delete("telegram_menu")
    ok = telegram.call

    def broken(method, payload=None):
        if method == "setMyCommands":
            raise telegram.TelegramError("down")
        return ok(method, payload)

    monkeypatch.setattr(telegram, "call", broken)
    assert "Капітал" in bot.say("/balance")["text"]


def test_long_answer_is_cut_between_lines():
    text = "\n".join(["<b>рядок</b>"] * 1000)

    short = shorten(text)

    assert len(short) <= MAX_LENGTH + 2
    assert short.endswith("</b>\n…")
    assert shorten("a\nb") == "a\nb"
