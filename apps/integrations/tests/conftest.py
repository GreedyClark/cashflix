import json

import pytest
from django.core.cache import cache
from django.urls import reverse

from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

CHAT = 555


@pytest.fixture
def outbox(monkeypatch):
    cache.set("telegram_menu", True)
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
def bot(client, linked, outbox, settings):
    settings.TELEGRAM_BOT_TOKEN = "123:abc"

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
