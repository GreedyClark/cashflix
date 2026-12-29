from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.recurring.models import RecurringPayment


@pytest.fixture
def plan(home, mono, food):
    def add(title, days=3, **fields):
        data = {"account": mono, "category": food, "amount": Decimal("500"), "mode": "remind", **fields}
        date = timezone.localdate() + timedelta(days=days)
        return RecurringPayment.objects.create(household=home, title=title, start_date=date, **data)

    return add


def buttons(payload):
    rows = payload.get("reply_markup", {}).get("inline_keyboard", [])
    return {button["text"]: button["callback_data"] for row in rows for button in row}


def test_list_and_pay(bot, home, plan, outbox):
    rent = plan("Оренда")
    plan("Netflix", days=1, mode="auto")
    due = rent.next_date

    reply = bot.say("/pay")

    assert reply["text"].index("Netflix") < reply["text"].index("Оренда")
    assert "Netflix" in reply["text"] and "запишеться сам" in reply["text"]
    assert set(buttons(reply)) == {"✅ Оплатив: Оренда"}
    bot.press(buttons(reply)["✅ Оплатив: Оренда"])
    bot.press(buttons(reply)["✅ Оплатив: Оренда"])
    rent.refresh_from_db()
    assert rent.next_date > due
    assert home.transactions.count() == 1


def test_income_is_named_received(bot, home, plan):
    salary = home.categories.get(kind="income", name="Зарплата")
    plan("Зарплата", type="income", category=salary)

    reply = bot.say("/pay")

    assert "+500" in reply["text"]
    assert "✅ Отримав: Зарплата" in buttons(reply)


def test_far_stopped_and_other_persons_payments_are_hidden(bot, plan, olya):
    plan("Далекий", days=60)
    plan("Зупинений", is_active=False)
    plan("Олин", member=olya)

    assert "платежів немає" in bot.say("/pay")["text"]


def test_overdue_and_long_list(bot, plan):
    plan("Прострочений", days=-2)
    for number in range(16):
        plan(f"Платіж {number}")

    reply = bot.say("/pay")

    assert "Прострочено 2 дн." in reply["text"] and "І ще 2 на сайті" in reply["text"]
    assert len(buttons(reply)) == 15


def test_stranger_sees_no_payments(bot, plan):
    plan("Оренда")
    assert "Оренда" not in bot.say("/pay", chat=999)["text"]


def test_summary_command(bot, home, mono, food):
    assert "операцій немає" in bot.say("/summary")["text"]
    last = home.period().previous().end
    home.transactions.create(account=mono, category=food, amount=Decimal("250"), date=last, title="x")

    assert "250" in bot.say("/summary")["text"]
