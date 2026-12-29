import datetime
import json
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.budgets.models import Limit
from apps.core.daily import run_daily
from apps.households.services import remove_member
from apps.notifications import limits, push
from apps.notifications.models import LimitAlert, NotifySettings, PushSubscription
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

YURA, OLYA = 555, 556


@pytest.fixture(autouse=True)
def clean_waiting():
    limits.waiting.households = set()


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def fake(method, payload=None):
        sent.append(payload or {})
        return {"message_id": 1}

    monkeypatch.setattr(telegram, "call", fake)
    return sent


@pytest.fixture
def people(yura, olya):
    for member, chat in ((yura, YURA), (olya, OLYA)):
        factor = SecondFactor.of(member.user)
        factor.telegram_chat_id = chat
        factor.save()


@pytest.fixture
def limit(home, food):
    return Limit.objects.create(household=home, category=food, amount=Decimal("1000"))


@pytest.fixture
def buy(home, mono, food, yura):
    def add(amount, member=yura, category=food, check=True):
        tx = home.transactions.create(
            account=mono, category=category, member=member, amount=Decimal(amount), date=timezone.localdate(), title="Сільпо",
        )
        if check:
            limits.check(home)
        return tx

    return add


def texts(outbox, chat=YURA):
    return [payload["text"].replace("\xa0", " ") for payload in outbox if payload.get("chat_id") == chat]


def test_warning_then_exceeded_each_once(people, limit, buy, outbox):
    buy(700)
    assert not outbox
    buy(120)
    buy(10)
    assert len(texts(outbox)) == 1
    assert "🟡" in texts(outbox)[0] and "82%" in texts(outbox)[0] and "180 ₴" in texts(outbox)[0]
    buy(400)
    buy(50)

    assert len(texts(outbox)) == 2
    assert "🔴" in texts(outbox)[1] and "перевищено на 230 ₴" in texts(outbox)[1]
    assert len(texts(outbox, OLYA)) == 2


def test_exactly_used_up(people, limit, buy, outbox):
    buy(1000)
    assert "ліміт вичерпано" in texts(outbox)[0]


def test_jump_over_limit_sends_only_exceeded(people, limit, buy, outbox):
    tx = buy(1500)
    tx.amount = Decimal("900")
    tx.save()
    limits.check(limit.household)

    assert len(texts(outbox)) == 1


def test_personal_limit_is_told_only_to_its_owner(people, home, food, yura, olya, buy, outbox):
    Limit.objects.create(household=home, category=food, member=olya, amount=Decimal("1000"))

    buy(900, member=yura)
    assert not outbox
    buy(900, member=olya)
    assert not texts(outbox, YURA)
    assert "ваш ліміт" in texts(outbox, OLYA)[0]


def test_new_month_starts_again(people, limit, buy, outbox):
    buy(1200)
    LimitAlert.objects.update(month=datetime.date(2020, 1, 1))
    limits.check(limit.household)

    assert len(texts(outbox)) == 2


def test_several_limits_come_in_one_message(people, home, limit, buy, outbox):
    cafe = home.categories.get(kind="expense", name="Кафе")
    Limit.objects.create(household=home, category=cafe, amount=Decimal("100"))
    buy(900, check=False)
    buy(300, category=cafe)

    assert len(texts(outbox)) == 1
    assert "Продукти" in texts(outbox)[0] and "Кафе" in texts(outbox)[0]


def test_percent_limit_waits_for_expected_salary(people, home, mono, food, yura, buy, outbox):
    Limit.objects.create(household=home, category=food, percent=Decimal("10"))
    buy(500)
    assert not outbox

    salary = home.categories.get(kind="income", name="Зарплата")
    home.transactions.create(type="income", account=mono, category=salary, member=yura, amount=Decimal("6000"), date=timezone.localdate(), title="ЗП")
    limits.check(home)
    assert "83%" in texts(outbox)[0]


def test_failed_message_is_sent_later(people, limit, buy, outbox, monkeypatch):
    working = telegram.call

    def broken(method, payload=None):
        raise telegram.TelegramError("down")

    monkeypatch.setattr(telegram, "call", broken)
    buy(900)
    assert not LimitAlert.objects.exists()
    monkeypatch.setattr(telegram, "call", working)
    limits.check(limit.household)

    assert len(texts(outbox)) == 1


def test_switched_off_and_former_member(people, limit, yura, olya, buy, outbox):
    NotifySettings.objects.create(user=yura.user, limits=False)
    remove_member(olya)
    buy(900)

    assert not outbox


def test_push_without_telegram(limit, yura, buy, settings, monkeypatch):
    settings.VAPID_PUBLIC_KEY = settings.VAPID_PRIVATE_KEY = "x"
    PushSubscription.objects.create(user=yura.user, endpoint="https://web.push.apple.com/1", p256dh="a", auth="b")
    sent = []
    monkeypatch.setattr(push, "send_all", lambda user, *message: sent.append(message) or 1)
    buy(900)

    assert sent[0][0] == "Продукти"
    assert sent[0][1].startswith("Витрачено 90%") and sent[0][2] == reverse("budgets:budget")
    assert len(sent) == 1


def test_saving_on_the_site_alerts(client, people, limit, yura, mono, food, outbox):
    client.force_login(yura.user)
    response = client.post(reverse("money:transaction_create"), {
        "type": "expense", "amount": "900", "title": "Сільпо", "when": "today", "account": mono.pk, "category": food.pk,
        "member": yura.pk, "note": "",
    })

    assert response.status_code in (200, 204) and limit.household.transactions.count() == 1
    assert "90%" in texts(outbox)[0]


def test_expense_written_to_bot_alerts_after_the_answer(client, people, home, cash, food, limit, outbox, settings):
    settings.TELEGRAM_BOT_TOKEN = "123:abc"
    message = {"message_id": 1, "chat": {"id": YURA, "type": "private"}, "text": "Сільпо 900"}
    client.post(
        reverse("twofactor:telegram_webhook"), json.dumps({"message": message}), content_type="application/json",
        headers={"X-Telegram-Bot-Api-Secret-Token": telegram.webhook_secret()},
    )

    assert ["✅" in text for text in texts(outbox)] == [True, False]


def test_schedule_waits_for_the_morning(people, limit, buy, outbox, usd_rate):
    buy(900, check=False)
    night = timezone.localtime().replace(hour=0, minute=5)

    limits.check_all(night)
    assert not outbox
    limits.check_waiting()
    assert not outbox
    assert any("Limits: sent to 2" in line for line in run_daily(night.replace(hour=9)))


def test_changed_limit_can_alert_again(client, people, limit, yura, buy, outbox):
    buy(1200)
    client.force_login(yura.user)
    data = {"category": limit.category_id, "member": "", "kind": "amount", "amount": "1400", "percent": ""}
    client.post(reverse("budgets:limit_edit", args=[limit.pk]), data)
    limit.refresh_from_db()
    assert limit.amount == Decimal("1400")
    limits.check(limit.household)

    assert "85%" in texts(outbox)[1]


def test_names_are_escaped(people, home, limit, food, buy, outbox):
    food.name = "<b>A&B"
    food.save()
    buy(900)

    assert "&lt;b&gt;A&amp;B" in texts(outbox)[0]


def test_error_does_not_break_saving(client, people, limit, buy, monkeypatch):
    def crash(*args):
        raise RuntimeError

    monkeypatch.setattr(limits, "spent_limits", crash)

    assert buy(900).pk


def test_settings_page_saves_choice(client, yura):
    client.force_login(yura.user)
    client.post(reverse("notifications:settings"), {"remind_at": "09:00"})

    assert NotifySettings.of(yura.user).limits is False
