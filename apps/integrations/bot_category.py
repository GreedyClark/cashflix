"""Asks in Telegram which category a purchase from an unknown shop belongs to; the answer is remembered for the shop."""
import logging
import threading
from collections import defaultdict
from datetime import timedelta

from django.utils import timezone
from django.utils.html import escape

from apps.money.categorize import FALLBACK, remember
from apps.money.models import Transaction
from apps.money.services import looks_like_transfer
from apps.notifications.models import NotifySettings
from apps.recurring.models import PaymentMatch
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

from .bot_expense import categories_for, exact, member_of

log = logging.getLogger(__name__)
ACTIONS = ("pick", "ask")
SOURCES = (Transaction.Source.SHORTCUT, Transaction.Source.MONOBANK)
NAMELESS = ("Apple Pay", "Monobank")
FRESH = timedelta(days=1)
MAX_QUESTIONS = 3
waiting = threading.local()


def remember_operation(pk):
    if not hasattr(waiting, "operations"):
        waiting.operations = []
    waiting.operations.append(pk)


def ask_waiting():
    operations, waiting.operations = getattr(waiting, "operations", []), []
    if not operations:
        return
    try:
        ask_about(operations)
    except Exception:
        log.exception("Category questions failed")


def unknown(operations):
    fresh = Transaction.objects.filter(
        pk__in=operations, needs_review=True, category__name=FALLBACK, duplicate_of__isnull=True, member__left_at__isnull=True,
        occurred_at__gte=timezone.now() - FRESH,
    ).exclude(type=Transaction.Type.TRANSFER).select_related("household", "account", "category", "member").order_by("occurred_at")
    in_question = set(PaymentMatch.objects.filter(transaction__in=operations).values_list("transaction", flat=True))
    return [tx for tx in fresh if tx.member and tx.pk not in in_question and not looks_like_transfer(tx)]


def ask_about(operations):
    by_user = defaultdict(list)
    for tx in unknown(operations):
        by_user[tx.member.user_id].append(tx)
    for user_id, items in by_user.items():
        factor = SecondFactor.objects.filter(user=user_id, telegram_chat_id__isnull=False).select_related("user").first()
        if factor is None:
            continue
        notify = NotifySettings.of(factor.user)
        if not (notify.telegram and notify.ask_category):
            continue
        try:
            if len(items) > MAX_QUESTIONS:
                text = f"Без категорії: {len(items)}. Розберіть їх на сайті в «Операціях», вони мають позначку «перевірити»."
                telegram.send(factor.telegram_chat_id, text)
                continue
            for tx in items:
                telegram.send(factor.telegram_chat_id, question(tx), rows=options(tx))
        except telegram.TelegramError:
            pass


def headline(tx):
    sign = "+" if tx.type == Transaction.Type.INCOME else ""
    return f"<b>{escape(tx.title)}</b> · {sign}{exact(tx.amount, tx.currency)}\n{escape(tx.account.name)}"


def question(tx):
    return f"❓ {headline(tx)}\n\nЯка це категорія?"


def options(tx):
    buttons = [{"text": item.name, "callback_data": f"pick:{tx.pk}:{item.pk}"} for item in categories_for(tx)]
    return [buttons[index:index + 2] for index in range(0, len(buttons), 2)]


def on_button(query):
    action, _sep, rest = (query.get("data") or "").partition(":")
    tx_id, _sep, choice = rest.partition(":")
    chat_id = (query.get("from") or {}).get("id")
    message_id = (query.get("message") or {}).get("message_id")
    membership = member_of(chat_id)
    known = Transaction.objects.filter(source__in=SOURCES).select_related("household", "account", "category")
    tx = known.filter(household=membership.household, pk=tx_id).first() if membership and tx_id.isdecimal() else None
    if tx is None:
        telegram.answer(query["id"], "Операцію не знайдено. Можливо, її вже видалили.")
        return
    if tx.is_transfer:
        telegram.answer(query["id"], "Це вже переказ, категорія не потрібна")
        if message_id:
            telegram.edit(chat_id, message_id, f"🔁 {headline(tx)}\n\nПереказ між рахунками")
        return
    if action == "ask":
        telegram.answer(query["id"], "")
        if message_id:
            telegram.edit(chat_id, message_id, question(tx), rows=options(tx))
        return
    category = categories_for(tx).filter(pk=choice).first() if choice.isdecimal() else None
    if category is None:
        telegram.answer(query["id"], "Такої категорії вже немає")
        return
    tx.category, tx.needs_review = category, False
    tx.save()
    if tx.title not in NAMELESS:
        remember(tx)
    telegram.answer(query["id"], "Записано")
    if message_id:
        rows = [[{"text": "Змінити", "callback_data": f"ask:{tx.pk}"}]]
        telegram.edit(chat_id, message_id, f"✅ {headline(tx)}\n\nКатегорія: {escape(category.name)}", rows=rows)
