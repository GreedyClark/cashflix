import json
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.households.services import create_household, remove_member
from apps.integrations.bot_expense import Unclear, read
from apps.integrations.models import MonobankAccount, MonobankConnection
from apps.money.models import MerchantRule, Transaction
from apps.recurring.models import RecurringPayment
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

CHAT = 555


@pytest.fixture(autouse=True)
def bot_token(settings):
    settings.TELEGRAM_BOT_TOKEN = "123:abc"


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def fake(method, payload=None):
        sent.append((method, payload or {}))
        return {"message_id": 1}

    monkeypatch.setattr(telegram, "call", fake)
    return sent


@pytest.fixture
def linked(yura):
    factor = SecondFactor.of(yura.user)
    factor.telegram_chat_id = CHAT
    factor.save()
    return yura


@pytest.fixture
def bot(client, linked, outbox):
    class Bot:
        number = 0

        def post(self, update):
            response = client.post(
                reverse("twofactor:telegram_webhook"), json.dumps(update), content_type="application/json",
                headers={"X-Telegram-Bot-Api-Secret-Token": telegram.webhook_secret()},
            )
            assert response.status_code == 200
            return outbox[-1][1] if outbox else {}

        def say(self, text, chat=CHAT, number=None):
            Bot.number += 1
            chat_info = {"id": chat, "type": "private"}
            return self.post({"message": {"message_id": number or Bot.number, "chat": chat_info, "from": {"id": chat}, "text": text}})

        def press(self, data, chat=CHAT):
            return self.post({"callback_query": {"id": "q", "data": data, "from": {"id": chat}, "message": {"message_id": 1}}})

    return Bot()


def buttons(payload):
    return {button["text"]: button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for button in row}


@pytest.mark.parametrize("text, title, amount, currency", [
    ("кава 85", "Кава", "85", None),
    ("85 кава", "Кава", "85", None),
    ("Сільпо 450,50", "Сільпо", "450.50", None),
    ("таксі 120.5 грн", "Таксі", "120.50", "UAH"),
    ("обід 230₴", "Обід", "230", "UAH"),
    ("подарунок $20", "Подарунок", "20", "USD"),
    ("підписка 9,99 usd", "Підписка", "9.99", "USD"),
    ("Бензин 95 1200", "Бензин 95", "1200", None),
    ("7up 40", "7up", "40", None),
    ("85", "", "85", None),
    ("-85 кава", "Кава", "85", None),
    ("кава - 85", "Кава", "85", None),
])
def test_reading_text(text, title, amount, currency):
    note = read(text)

    assert (note.title, note.amount, note.currency, note.kind) == (title, Decimal(amount), currency, "expense")


@pytest.mark.parametrize("text", ["кава", "привіт!", "ремонт 1 200", "кава 0", "дім 99999999999", "кава 1.234.567"])
def test_unclear_text_is_not_guessed(text):
    with pytest.raises(Unclear):
        read(text)


def test_expense_goes_to_cash_with_guessed_category(bot, home, mono, cash, yura):
    reply = bot.say("кава 85,50")

    tx = home.transactions.get()
    assert (tx.title, tx.amount, tx.category.name, tx.account, tx.member) == ("Кава", Decimal("85.50"), "Кафе", cash, yura)
    assert (tx.source, tx.date) == ("bot", timezone.localdate())
    assert "85,50 ₴" in reply["text"] and "Кафе · Готівка" in reply["text"]
    assert set(buttons(reply)) == {"Категорія", "Рахунок", "Скасувати"}


def test_income_with_plus(bot, home, cash):
    bot.say("+500 повернув борг")

    tx = home.transactions.get()
    assert (tx.type, tx.amount, tx.title) == ("income", Decimal("500"), "Повернув борг")


def test_same_message_twice_is_one_expense(bot, home, cash, outbox):
    bot.say("кава 85", number=77)
    bot.say("кава 85", number=77)

    assert home.transactions.count() == 1
    assert len(outbox) == 1


def test_two_equal_coffees_are_two_expenses(bot, home, cash):
    bot.say("кава 85")
    bot.say("кава 85")

    assert home.transactions.count() == 2


def test_changing_category_is_remembered(bot, home, cash):
    reply = bot.say("Щось нове 100")
    assert home.transactions.get().needs_review

    menu = buttons(bot.press(buttons(reply)["Категорія"]))
    after = bot.press(menu["Розваги"])

    tx = home.transactions.get()
    assert (tx.category.name, tx.needs_review) == ("Розваги", False)
    assert "Розваги" in after["text"]
    assert MerchantRule.objects.get(household=home).category.name == "Розваги"
    bot.say("щось нове 50")
    assert home.transactions.order_by("-pk").first().category.name == "Розваги"


def test_changed_account_becomes_usual(bot, home, mono, cash, usd_account):
    reply = bot.say("кава 85")

    menu = buttons(bot.press(buttons(reply)["Рахунок"]))
    assert usd_account.name not in menu
    bot.press(menu["Монобанк"])
    bot.say("таксі 100")

    assert set(home.transactions.values_list("account__name", flat=True)) == {"Монобанк"}


def test_cancel_deletes(bot, home, cash):
    reply = bot.say("кава 85")
    cancel = buttons(reply)["Скасувати"]

    assert "Скасовано" in bot.press(cancel)["text"]
    assert not home.transactions.exists()
    assert "не знайдено" in bot.press(cancel)["text"]


def test_dollars_go_to_dollar_account_or_are_converted(bot, home, cash, usd_rate):
    bot.say("подарунок $20")
    converted = home.transactions.get()
    assert (converted.account, converted.amount) == (cash, Decimal("826.40"))
    assert "за курсом НБУ" in converted.note

    dollars = home.accounts.create(name="Долари", kind="cash", currency="USD")
    bot.say("книга $10")
    direct = home.transactions.order_by("-pk").first()
    assert (direct.account, direct.amount) == (dollars, Decimal("10"))
    bot.say("кава 85")
    assert home.transactions.order_by("-pk").first().account == cash


def test_hryvnias_are_not_written_as_dollars(bot, home, usd_account, usd_rate):
    bot.say("кава 413,20")

    tx = home.transactions.get()
    assert (tx.account, tx.amount) == (usd_account, Decimal("10.00"))


def test_savings_are_never_chosen_by_default(bot, home, cash, usd_rate):
    home.accounts.create(name="Подушка", kind="savings", currency="USD")

    assert "Готівка" in bot.say("подарунок $20")["text"]


def test_missing_rate_is_explained(bot, home, cash):
    assert "Немає курсу" in bot.say("подарунок $20")["text"]
    assert not home.transactions.exists()


def test_linked_bank_card_is_never_used(bot, home, mono, yura):
    connection = MonobankConnection.objects.create(membership=yura, token_encrypted="x")
    MonobankAccount.objects.create(connection=connection, account=mono, mono_id="1", title="Чорна", currency="UAH")

    assert "Готівка" in bot.say("кава 85")["text"]
    assert not home.transactions.exists()


def test_help_and_commands_write_nothing(bot, home, cash):
    for text in ("/help", "/start", "кава"):
        assert "кава 85" in bot.say(text)["text"]
    assert not home.transactions.exists()


def test_stranger_and_former_member_write_nothing(bot, home, cash, olya):
    factor = SecondFactor.of(olya.user)
    factor.telegram_chat_id = 556
    factor.save()
    remove_member(olya)

    for chat in (999, 556):
        assert "підключіть" in bot.say("кава 85", chat=chat)["text"]

    assert not home.transactions.exists()


def test_buttons_of_other_family_do_nothing(bot, home, cash, user, client):
    reply = bot.say("кава 85")
    create_household(user, "Чужий дім")
    factor = SecondFactor.of(user)
    factor.telegram_chat_id = 777
    factor.save()

    for data in [*buttons(reply).values(), f"setcat:{home.transactions.get().pk}:1"]:
        bot.press(data, chat=777)

    assert home.transactions.count() == 1


def test_only_bot_operations_can_be_changed(bot, home, mono, food):
    silpo = home.transactions.create(account=mono, category=food, amount=Decimal("486"), title="Сільпо", date=timezone.localdate())
    for data in (f"drop:{silpo.pk}", f"cat:{silpo.pk}", "drop:abc", "drop:²", "setcat::", "drop"):
        bot.press(data)

    assert Transaction.objects.filter(pk=silpo.pk).exists()


def test_foreign_category_or_account_is_ignored(bot, home, cash, user):
    bot.say("кава 85")
    tx = home.transactions.get()
    other = create_household(user, "Чужий дім")
    account = other.accounts.create(name="Чужа", kind="cash")

    bot.press(f"setacc:{tx.pk}:{account.pk}")
    bot.press(f"setcat:{tx.pk}:{other.categories.first().pk}")

    tx.refresh_from_db()
    assert (tx.account, tx.category.name) == (cash, "Кафе")


def test_html_in_text_is_escaped(bot, home, cash):
    reply = bot.say("<b>кава</b> & чай 85")

    assert "&lt;b&gt;кава&lt;/b&gt; &amp; чай" in reply["text"]


def test_recurring_payment_is_closed_and_opened_on_cancel(bot, home, cash, food):
    today = timezone.localdate()
    payment = RecurringPayment.objects.create(
        household=home, title="Прибирання", amount=Decimal("500"), account=cash, category=food, start_date=today, mode="remind",
    )

    reply = bot.say("прибирання 500")
    payment.refresh_from_db()
    assert "Закрито платіж «Прибирання»" in reply["text"]
    assert payment.next_date > today

    bot.press(buttons(reply)["Скасувати"])
    payment.refresh_from_db()
    assert payment.next_date == today
