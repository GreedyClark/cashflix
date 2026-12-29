import datetime
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.budgets.models import Limit
from apps.core.daily import run_daily
from apps.households.services import remove_member
from apps.notifications import push
from apps.notifications.models import NotifySettings, PushSubscription
from apps.notifications.summary import Summary, send_summaries
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

NOV_19 = datetime.date(2026, 11, 19)


def moment(day, hour=9, month=11):
    return timezone.make_aware(datetime.datetime(2026, month, day, hour, 5))


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def fake(method, payload=None):
        sent.append(payload or {})
        return {"message_id": 1}

    monkeypatch.setattr(telegram, "call", fake)
    return sent


@pytest.fixture
def linked(yura):
    factor = SecondFactor.of(yura.user)
    factor.telegram_chat_id = 555
    factor.save()
    return yura


@pytest.fixture
def october(home, mono, food, yura):
    home.month_start_day = 20
    home.save()

    def add(amount, day, kind="expense", category=food, **fields):
        return home.transactions.create(
            type=kind, account=mono, category=category, member=yura, amount=Decimal(amount), date=day, title="x", **fields
        )

    salary = home.categories.get(kind="income", name="Зарплата")
    add("30000", datetime.date(2026, 10, 21), "income", salary)
    add("6000", datetime.date(2026, 10, 20))
    add("4000", NOV_19)
    add("8000", datetime.date(2026, 10, 1))
    add("777", datetime.date(2026, 11, 20))
    return add


def plain(text):
    return text.replace("\xa0", " ").replace("\u202f", " ")


def test_numbers_of_the_finished_month(home, october):
    text = plain(Summary(home, datetime.date(2026, 11, 20)).text())

    assert "20 жовтня – 19 листопада" in text
    assert "Витрачено: <b>10 000 ₴</b>, на 25% більше, ніж попереднього місяця" in text
    assert "Дохід: <b>30 000 ₴</b>" in text and "Залишилось: <b>20 000 ₴</b>" in text
    assert "Продукти: 10 000 ₴ (100%)" in text
    assert "777" not in text and "Ліміти" not in text


def test_limits_in_summary(home, october, food, yura):
    Limit.objects.create(household=home, category=food, amount=Decimal("9000"))
    Limit.objects.create(household=home, category=home.categories.get(kind="expense", name="Кафе"), amount=Decimal("100"))

    text = plain(Summary(home, datetime.date(2026, 11, 20)).text())
    assert "Ліміти: перевищено 1 з 2" in text and "🔴 Продукти: на 1 000 ₴" in text

    Limit.objects.update(amount=Decimal("50000"))
    assert "вклалися в усі, їх 2" in Summary(home, datetime.date(2026, 11, 20)).text()


def test_shortage(home, october):
    october("25000", NOV_19)
    assert "Не вистачило: <b>5 000 ₴</b>" in plain(Summary(home, datetime.date(2026, 11, 20)).text())


def test_sent_once_after_chosen_hour(linked, october, outbox):
    assert send_summaries(moment(19)) == 0
    assert send_summaries(moment(20, hour=8)) == 0
    assert send_summaries(moment(20)) == 1
    assert send_summaries(moment(20, hour=10)) == 0
    assert send_summaries(moment(21)) == 0

    assert len(outbox) == 1


def test_missed_day_is_caught_up_but_not_forever(linked, october, outbox):
    assert send_summaries(moment(25)) == 0
    assert send_summaries(moment(24)) == 1


def test_failure_is_repeated(linked, october, outbox, monkeypatch):
    working = telegram.call

    def broken(method, payload=None):
        raise telegram.TelegramError("down")

    monkeypatch.setattr(telegram, "call", broken)
    assert send_summaries(moment(20)) == 0
    monkeypatch.setattr(telegram, "call", working)
    assert send_summaries(moment(20, hour=10)) == 1


def test_not_sent_for_empty_month(linked, home, outbox):
    assert send_summaries(moment(1)) == 0


def test_not_sent_when_off_or_left(linked, olya, october, outbox):
    NotifySettings.objects.create(user=linked.user, summary=False)
    factor = SecondFactor.of(olya.user)
    factor.telegram_chat_id = 556
    factor.save()
    remove_member(olya)

    assert send_summaries(moment(20)) == 0
    assert not outbox


def test_push_only(yura, october, settings, monkeypatch):
    settings.VAPID_PUBLIC_KEY = settings.VAPID_PRIVATE_KEY = "x"
    PushSubscription.objects.create(user=yura.user, endpoint="https://web.push.apple.com/1", p256dh="a", auth="b")
    sent = []
    monkeypatch.setattr(push, "send_all", lambda user, *message: sent.append(message) or 1)
    send_summaries(moment(20))

    assert sent[0][0].startswith("Підсумок: 20 жовтня") and "10 000 ₴" in plain(sent[0][1])


def test_schedule_reports_it(linked, home, outbox, usd_rate):
    assert any(line.startswith("Summaries: sent to") for line in run_daily())
