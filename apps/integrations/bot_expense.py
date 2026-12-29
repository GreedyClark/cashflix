"""Expenses written to the Telegram bot as plain text: «кава 85»."""
import re
from dataclasses import dataclass
from decimal import Decimal

from django.utils import timezone
from django.utils.html import escape

from apps.core.templatetags.money import SYMBOLS
from apps.households.models import Membership
from apps.money.categorize import remember
from apps.money.forms import default_account
from apps.money.ingest import CREATED, DUPLICATE, ingest
from apps.money.models import Account, Transaction
from apps.money.rates import RateNotFound, convert_amount
from apps.recurring import matching
from apps.recurring.models import PaymentMatch
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

from .parsing import BadPayload, parse_amount
from .wallet import currency_of, usable_accounts

ACTIONS = ("cat", "setcat", "acc", "setacc", "drop", "back")
SPLIT_NUMBER = re.compile(r"(?<!\d)\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?!\d)")
AMOUNT = re.compile(r"(?<![\w.,])([$€]\s?)?(\d+(?:[.,]\d{1,2})?)\s?(₴|грн\.?|uah|\$|usd|€|eur)?(?![\w,.]*\d|\w)", re.IGNORECASE)
HELP = (
    "Напишіть витрату одним рядком, і я її запишу:\n"
    "<b>кава 85</b>\n<b>таксі 120,50</b>\n<b>подарунок $20</b>\n\n"
    "Дохід починайте з плюса: <b>+500 повернув борг</b>\n\n"
    "/month витрати й залишок місяця\n/limits ліміти\n/balance рахунки\n"
    "/pay що оплатити\n/summary підсумок минулого місяця\n\n"
    "Ще я надсилаю нагадування про платежі та запити на вхід."
)


class Unclear(ValueError):
    pass


@dataclass
class Note:
    title: str
    amount: Decimal
    currency: str | None
    kind: str


def read(text):
    line = " ".join(text.split("\n")[0].split(" ")).strip()
    split = SPLIT_NUMBER.search(line)
    if split:
        joined = re.sub(r"\D", "", split.group())
        raise Unclear(f"Не зрозумів суму «{escape(split.group())}». Напишіть її без пробілів, наприклад {joined}.")
    kind = Transaction.Type.INCOME if line.startswith("+") else Transaction.Type.EXPENSE
    line = line.lstrip("+-−– ")
    found = list(AMOUNT.finditer(line))
    if not found:
        raise Unclear(HELP)
    number = found[-1]
    try:
        amount = parse_amount(number.group(2))
    except BadPayload:
        raise Unclear("Сума має бути більшою за нуль і меншою за 10 мільйонів.")
    title = re.sub(r"\s+", " ", line[: number.start()] + " " + line[number.end():]).strip(" ,.;:-–—")
    return Note(title[:1].upper() + title[1:], amount, currency_of(number.group()), kind)


def bot_accounts(household):
    # operations of linked cards come from the bank by themselves
    return usable_accounts(household).filter(monobank__isnull=True)


def choose_account(membership, currency):
    household = membership.household
    # savings are spent only when a person picks them with the button
    accounts = bot_accounts(household).exclude(kind=Account.Kind.SAVINGS)
    if currency != household.base_currency:
        same = accounts.filter(currency=currency)
        found = same.filter(kind=Account.Kind.CASH).first() or same.first()
        if found:
            return found
    last = household.transactions.filter(source=Transaction.Source.BOT, member=membership).order_by("-created_at").first()
    if last and accounts.filter(pk=last.account_id, currency=household.base_currency).exists():
        return last.account
    cash = accounts.filter(kind=Account.Kind.CASH, currency=household.base_currency)
    mine = cash.filter(owner=membership).first() or cash.filter(owner__isnull=True).first()
    if mine:
        return mine
    usual = default_account(household, membership)
    return usual if usual and accounts.filter(pk=usual.pk).exists() else accounts.first()


def exact(amount, currency):
    text = f"{abs(amount):,.2f}".replace(",", "\u202f").replace(".", ",").removesuffix(",00")
    return f"{text} ₴" if currency == "UAH" else f"{SYMBOLS.get(currency, currency)}{text}"


def describe(tx):
    sign = "+" if tx.type == Transaction.Type.INCOME else ""
    text = f"✅ <b>{escape(tx.title or tx.category.name)}</b> · {sign}{exact(tx.amount, tx.currency)}\n"
    text += f"{escape(tx.category.name)} · {escape(tx.account.name)}"
    if tx.note:
        text += f"\n{escape(tx.note)}"
    match = PaymentMatch.objects.filter(transaction=tx).select_related("payment").first()
    if match and match.is_confirmed:
        text += f"\nЗакрито платіж «{escape(match.payment.title)}»"
    elif match:
        text += f"\nЦе платіж «{escape(match.payment.title)}»? Підтвердьте в операції на сайті."
    return text


def main_buttons(tx):
    rows = [[{"text": "Категорія", "callback_data": f"cat:{tx.pk}"}, {"text": "Рахунок", "callback_data": f"acc:{tx.pk}"}]]
    return rows + [[{"text": "Скасувати", "callback_data": f"drop:{tx.pk}"}]]


def choices(tx, items, action):
    buttons = [{"text": item.name, "callback_data": f"{action}:{tx.pk}:{item.pk}"} for item in items]
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    return rows + [[{"text": "← Назад", "callback_data": f"back:{tx.pk}"}]]


def categories_for(tx):
    return tx.household.categories.filter(kind=tx.type, is_archived=False)


def accounts_for(tx):
    # the amount is kept as it is, so the currency has to be the same
    return bot_accounts(tx.household).filter(currency=tx.account.currency)


def member_of(chat_id):
    factor = SecondFactor.objects.filter(telegram_chat_id=chat_id).first() if chat_id else None
    if factor is None:
        return None
    return (
        Membership.objects.active().filter(user_id=factor.user_id).select_related("household", "user").order_by("joined_at").first()
    )


def on_text(chat_id, message_id, text):
    membership = member_of(chat_id)
    if membership is None:
        telegram.send(chat_id, "Спершу підключіть мене на сторінці «Сповіщення» в CashFlix.")
        return
    try:
        note = read(text)
    except Unclear as problem:
        telegram.send(chat_id, str(problem))
        return
    currency = note.currency or membership.household.base_currency
    account = choose_account(membership, currency)
    if account is None:
        telegram.send(chat_id, "Додайте в CashFlix рахунок «Готівка»: операції з підключених карток приходять самі.")
        return
    amount, original = note.amount, ""
    try:
        if currency != account.currency:
            original = f"{exact(amount, currency)} за курсом НБУ"
            amount = convert_amount(amount, currency, account.currency, timezone.localdate())
        tx, status = ingest(
            membership.household, account=account, amount=amount, title=note.title, source=Transaction.Source.BOT,
            external_id=f"{chat_id}:{message_id}", member=membership, kind=note.kind, note=original,
        )
    except RateNotFound:
        telegram.send(chat_id, "Немає курсу цієї валюти. Напишіть суму в гривнях або спробуйте пізніше.")
        return
    if status == DUPLICATE:
        return
    if status == CREATED:
        telegram.send(chat_id, describe(tx), rows=main_buttons(tx))
    else:
        telegram.send(chat_id, "Така операція вже є, другу не записую.\n" + describe(tx))


def on_button(query):
    action, _sep, rest = (query.get("data") or "").partition(":")
    tx_id, _sep, choice = rest.partition(":")
    chat_id = (query.get("from") or {}).get("id")
    message_id = (query.get("message") or {}).get("message_id")
    membership = member_of(chat_id)
    own = Transaction.objects.filter(source=Transaction.Source.BOT).select_related("household", "account", "category")
    tx = own.filter(household=membership.household, pk=tx_id).first() if membership and tx_id.isdecimal() else None
    if tx is None:
        telegram.answer(query["id"], "Операцію не знайдено. Можливо, її вже видалили.")
        return
    done, rows, text = "", main_buttons(tx), None
    if action == "drop":
        text, rows, done = f"Скасовано: {escape(tx.title or tx.category.name)} · {exact(tx.amount, tx.currency)}", [], "Скасовано"
        matching.remove(tx)
    elif action == "cat":
        rows = choices(tx, categories_for(tx), "setcat")
    elif action == "acc":
        rows = choices(tx, accounts_for(tx), "setacc")
    elif action == "setcat":
        category = categories_for(tx).filter(pk=choice).first() if choice.isdecimal() else None
        if category:
            tx.category, tx.needs_review = category, False
            tx.save()
            remember(tx)
            done = "Категорію змінено"
    elif action == "setacc":
        account = accounts_for(tx).filter(pk=choice).first() if choice.isdecimal() else None
        if account:
            tx.account = account
            tx.save()
            done = "Рахунок змінено"
    telegram.answer(query["id"], done)
    if message_id:
        telegram.edit(chat_id, message_id, text or describe(tx), rows=rows)
