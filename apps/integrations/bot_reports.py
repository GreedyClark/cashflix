"""Answers of the Telegram bot to /month, /limits and /balance; the numbers come from the same code as the site."""
from django.core.cache import cache
from django.utils import timezone
from django.utils.html import escape

from apps.budgets.models import Limit
from apps.core.dashboard import Overview
from apps.core.templatetags.money import money
from apps.money.accounts import load_accounts
from apps.money.models import Account
from apps.twofactor import telegram

from .bot_expense import HELP, member_of

TOP_CATEGORIES = 3
MAX_LENGTH = 4000
MARKS = {Limit.State.OK: "🟢", Limit.State.WARN: "🟡", Limit.State.CRIT: "🔴"}
KINDS = {
    Account.Kind.CARD: "Картки",
    Account.Kind.CASH: "Готівка",
    Account.Kind.SAVINGS: "Накопичення",
    Account.Kind.INVESTMENT: "Інвестиції",
}
MENU = [
    {"command": "month", "description": "Витрати й залишок місяця"},
    {"command": "limits", "description": "Скільки лишилось за лімітами"},
    {"command": "balance", "description": "Гроші на рахунках"},
    {"command": "help", "description": "Як записати витрату"},
]


def month(household):
    overview = Overview(household)
    currency = household.base_currency
    spending = overview.spending()
    lines = [
        f"<b>{overview.period.label}</b>",
        f"День {overview.day} з {overview.days_in_month}",
        "",
        f"Витрачено: <b>{money(overview.spent, currency)}</b>",
        f"Дохід: <b>{money(overview.earned, currency)}</b>",
    ]
    if overview.saved > 0:
        lines.append(f"Відкладено: <b>{money(overview.saved, currency)}</b>")
    elif overview.saved < 0:
        lines.append(f"Взято із заощаджень: <b>{money(-overview.saved, currency)}</b>")
    lines.append(f"Лишилось на місяць: <b>{money(overview.left, currency)}</b>")
    if spending["recurring_left"]:
        lines.append(f"Ще мають списатися регулярні платежі: {money(spending['recurring_left'], currency)}")
    if spending["room_per_day"]:
        lines.append(f"Можна витрачати {money(spending['room_per_day'], currency)} на день")
    elif spending["room"] < 0:
        lines.append(f"До кінця місяця не вистачає {money(-spending['room'], currency)}")
    top = overview.categories()[:TOP_CATEGORIES]
    if top:
        lines += ["", "Найбільше пішло на:"]
        lines += [f"{escape(item['category'].name)}: {money(item['amount'], currency)}" for item in top]
    return "\n".join(lines)


def limits(household):
    overview = Overview(household)
    currency = household.base_currency
    items = sorted(overview.limit_items, key=lambda item: item["percent"], reverse=True)
    if not items:
        return "Лімітів ще немає. Додайте їх на сторінці «Бюджет»."
    lines = [f"<b>Ліміти, {overview.period.label}</b>", ""]
    for item in items:
        limit = item["limit"]
        name = escape(limit.category.name)
        if limit.member:
            name += f" ({escape(limit.member.user.name)})"
        if item["left"] >= 0:
            rest = f"лишилось <b>{money(item['left'], currency)}</b> з {money(item['amount'], currency)}"
        else:
            rest = f"понад ліміт <b>{money(item['over'], currency)}</b>, ліміт {money(item['amount'], currency)}"
        lines.append(f"{MARKS[item['state']]} {name}: {rest}")
    return "\n".join(lines)


def balance(household):
    accounts = load_accounts(household, timezone.localdate())
    if not accounts:
        return "Рахунків ще немає. Додайте їх на сторінці «Рахунки»."
    overview = Overview(household)
    currency = household.base_currency
    lines = [
        f"Живі гроші: <b>{money(overview.live_money, currency)}</b>",
        f"Капітал: <b>{money(overview.total_balance, currency)}</b>",
    ]
    for kind, title in KINDS.items():
        group = [account for account in accounts if account.kind == kind]
        if group:
            lines += ["", f"<b>{title}</b>"]
            lines += [f"{escape(account.name)}: {money(account.value, account.currency)}" for account in group]
    missing = sorted({account.currency for account in accounts if account.converted is None})
    if missing:
        lines += ["", f"Без курсу, у підсумок не входить: {', '.join(missing)}"]
    return "\n".join(lines)


REPORTS = {"month": month, "limits": limits, "balance": balance}


def shorten(text):
    """Telegram refuses long messages, and cutting between lines keeps the tags closed."""
    lines = text.split("\n")
    while len("\n".join(lines)) > MAX_LENGTH:
        lines.pop()
    short = "\n".join(lines)
    return short if short == text else f"{short}\n…"


def offer_menu():
    if cache.get("telegram_menu"):
        return
    try:
        telegram.call("setMyCommands", {"commands": MENU})
    except telegram.TelegramError:
        return
    cache.set("telegram_menu", True, 60 * 60 * 24)


def on_command(chat_id, text):
    name = text.split()[0].lstrip("/").partition("@")[0].lower() if text else ""
    report = REPORTS.get(name)
    if report is None:
        telegram.send(chat_id, HELP)
    else:
        membership = member_of(chat_id)
        if membership is None:
            telegram.send(chat_id, "Спершу підключіть мене на сторінці «Сповіщення» в CashFlix.")
            return
        telegram.send(chat_id, shorten(report(membership.household)))
    offer_menu()
