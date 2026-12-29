import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.integrations import bot_category
from apps.integrations.models import ShortcutToken
from apps.money.ingest import ingest
from apps.money.models import MerchantRule, Transaction
from apps.notifications import push
from apps.notifications.models import NotifySettings, PushSubscription
from apps.recurring.models import RecurringPayment
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor


@pytest.fixture(autouse=True)
def clean_waiting():
    bot_category.waiting.operations = []


@pytest.fixture
def pay(home, mono, linked, outbox):
    def add(title, amount="250", ask=True, **fields):
        data = {"account": mono, "source": "monobank", "member": linked, **fields}
        tx, _status = ingest(home, amount=Decimal(amount), title=title, **data)
        if ask:
            bot_category.ask_waiting()
        return tx

    return add


def questions(outbox):
    return [payload for method, payload in outbox if method == "sendMessage"]


def buttons(payload):
    return {button["text"]: button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for button in row}


def test_unknown_shop_is_asked_and_remembered(bot, pay, outbox, home):
    tx = pay("Barber Club")

    asked = questions(outbox)[0]
    assert "Barber Club" in asked["text"] and "250 ₴" in asked["text"]
    done = bot.press(buttons(asked)["Розваги"])
    tx.refresh_from_db()
    assert (tx.category.name, tx.needs_review) == ("Розваги", False)
    assert "Категорія: Розваги" in done["text"]
    assert pay("Barber Club", "300").category.name == "Розваги"
    assert len(questions(outbox)) == 1


def test_choice_can_be_changed(bot, pay, outbox):
    tx = pay("Barber Club")
    done = bot.press(buttons(questions(outbox)[0])["Розваги"])
    again = bot.press(buttons(done)["Змінити"])
    bot.press(buttons(again)["Одяг"])

    tx.refresh_from_db()
    assert tx.category.name == "Одяг"
    assert MerchantRule.objects.get().category.name == "Одяг"


@pytest.mark.parametrize("title, fields", [
    ("Сільпо", {}),
    ("Переказ на картку", {}),
    ("Barber Club", {"occurred_at": timezone.now() - timedelta(days=3)}),
    ("Barber Club", {"source": "manual"}),
    ("Barber Club", {"member": None}),
])
def test_no_question(pay, outbox, title, fields):
    pay(title, **fields)
    assert not questions(outbox)


def test_many_operations_give_one_message(pay, outbox):
    for number in range(4):
        pay(f"Крамниця{number}", str(100 + number), ask=False)
    bot_category.ask_waiting()

    assert [payload["text"] for payload in questions(outbox)][0].startswith("Без категорії: 4")
    assert len(questions(outbox)) == 1


def test_switched_off(pay, outbox, yura):
    NotifySettings.objects.create(user=yura.user, ask_category=False)
    pay("Barber Club")
    assert not questions(outbox)


def test_owner_of_the_purchase_is_asked(pay, outbox, olya):
    factor = SecondFactor.of(olya.user)
    factor.telegram_chat_id = 556
    factor.save()
    pay("Barber Club", member=olya)

    assert [payload["chat_id"] for payload in questions(outbox)] == [556]


def test_possible_recurring_payment_is_asked_on_the_site_only(pay, outbox, home, mono, food):
    RecurringPayment.objects.create(
        household=home, title="Інтернет", amount=Decimal("250"), account=mono, category=food,
        start_date=timezone.localdate(), mode="remind",
    )
    pay("Barber Club")
    assert not questions(outbox)


def test_nameless_payment_is_not_remembered(bot, pay, outbox):
    pay("Apple Pay", source="shortcut")
    bot.press(buttons(questions(outbox)[0])["Розваги"])

    assert not MerchantRule.objects.exists()


def test_operation_that_became_transfer(bot, pay, outbox, cash):
    tx = pay("Barber Club")
    pick = buttons(questions(outbox)[0])["Розваги"]
    tx.type, tx.to_account, tx.to_amount, tx.category = "transfer", cash, tx.amount, None
    tx.save()

    assert "Переказ" in bot.press(pick)["text"]
    tx.refresh_from_db()
    assert tx.category is None


def test_strangers_and_wrong_data_change_nothing(bot, pay, home, mono, food):
    tx = pay("Barber Club")
    manual = home.transactions.create(account=mono, category=food, amount=Decimal("5"), date=timezone.localdate(), title="x")
    other = home.categories.get(kind="expense", name="Розваги")
    income = home.categories.filter(kind="income").first()

    bot.press(f"pick:{tx.pk}:{other.pk}", chat=999)
    for data in (f"pick:{manual.pk}:{other.pk}", f"pick:{tx.pk}:{income.pk}", f"pick:{tx.pk}", "pick:abc:1", "ask:", "pick:²:²"):
        bot.press(data)

    tx.refresh_from_db()
    manual.refresh_from_db()
    assert (tx.category.name, manual.category) == ("Інше", food)


def test_shortcut_request_asks_after_the_answer(client, linked, mono, outbox):
    _token, raw = ShortcutToken.issue(linked)
    ShortcutToken.objects.update(account=mono)
    response = client.post(
        reverse("integrations:shortcut_api"), json.dumps({"amount": "250", "merchant": "Barber Club"}),
        content_type="application/json", headers={"Authorization": f"Bearer {raw}"},
    )

    assert response.status_code == 201
    assert len(questions(outbox)) == 1


def test_telegram_failure_is_harmless(pay, monkeypatch):
    def broken(method, payload=None):
        raise telegram.TelegramError("down")

    monkeypatch.setattr(telegram, "call", broken)
    assert Transaction.objects.filter(pk=pay("Barber Club").pk).exists()


@pytest.fixture
def pushed(yura, settings, monkeypatch):
    settings.VAPID_PUBLIC_KEY = settings.VAPID_PRIVATE_KEY = "x"
    PushSubscription.objects.create(user=yura.user, endpoint="https://web.push.apple.com/1", p256dh="a", auth="b")
    sent = []
    monkeypatch.setattr(push, "send_all", lambda user, *message: sent.append((user, *message)) or 1)
    return sent


def test_push_opens_the_category_page(client, pay, outbox, pushed, yura, home):
    NotifySettings.objects.create(user=yura.user, telegram=False)
    tx = pay("Barber Club")

    assert not questions(outbox)
    user, title, body, url = pushed[0]
    assert (user, title) == (yura.user, "Яка це категорія?")
    assert body.replace("\xa0", " ") == "Barber Club · 250 ₴"
    client.force_login(yura.user)
    page = client.get(url)
    assert "Barber Club" in page.content.decode()
    fun = home.categories.get(kind="expense", name="Розваги")
    after = client.post(url, {"category": fun.pk}, follow=True)

    tx.refresh_from_db()
    assert (tx.category, tx.needs_review) == (fun, False)
    assert "Записано: Розваги" in after.content.decode()
    assert pay("Barber Club", "300").category == fun
    assert len(pushed) == 1


def test_push_for_many_operations_opens_the_list(client, pay, pushed, yura):
    for number in range(4):
        pay(f"Крамниця{number}", str(100 + number), ask=False)
    bot_category.ask_waiting()

    assert len(pushed) == 1 and pushed[0][1] == "Без категорії: 4"
    client.force_login(yura.user)
    page = client.get(pushed[0][3]).content.decode()
    assert page.count("Крамниця") >= 4


def test_push_is_switched_off_with_the_question(pay, pushed, yura):
    NotifySettings.objects.create(user=yura.user, ask_category=False)
    pay("Barber Club")
    assert not pushed


def test_category_page_guards(client, pay, home, mono, cash, food, yura, user):
    tx = pay("Barber Club")
    url = reverse("money:transaction_category", args=[tx.pk])
    assert client.get(url).status_code == 302
    client.force_login(yura.user)
    income = home.categories.filter(kind="income").first()
    for value in (income.pk, "", "abc", "99999999999999999999"):
        client.post(url, {"category": value})
    tx.refresh_from_db()
    assert tx.category.name == "Інше" and tx.needs_review

    client.force_login(user)
    assert client.post(url, {"category": food.pk}).status_code in (302, 404)
    tx.refresh_from_db()
    assert tx.category.name == "Інше"


def test_category_page_of_deleted_operation(client, pay, yura):
    tx = pay("Barber Club")
    url = reverse("money:transaction_category", args=[tx.pk])
    tx.delete()
    client.force_login(yura.user)

    assert "вже видалили" in client.get(url, follow=True).content.decode()
