"""The finished budget month in one message; sent once, in the first days of the next month."""
import logging

from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from apps.core.dashboard import Overview, percent_change
from apps.core.templatetags.money import money
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

from . import push
from .models import NotifySettings
from .reminders import recipients

log = logging.getLogger(__name__)
LAST_DAY_TO_SEND = 5
TOP_CATEGORIES = 3


class Summary:
    def __init__(self, household, today):
        self.period = household.period(today).previous()
        self.household = household
        self.currency = household.base_currency
        self.overview = Overview(household, today=self.period.end)

    @property
    def is_empty(self):
        return not (self.overview.spent or self.overview.earned)

    def money(self, amount):
        return money(amount, self.currency)

    def compared(self):
        before = self.period.previous()
        spent = self.household.transactions.between(before.start, before.end).expenses().total_base()
        change = percent_change(self.overview.spent, spent)
        if change is None:
            return ""
        if change == 0:
            return ", як і попереднього місяця"
        return f", на {abs(change)}% {'більше' if change > 0 else 'менше'}, ніж попереднього місяця"

    def result(self):
        left = self.overview.left
        if left < 0:
            return f"Не вистачило: <b>{self.money(-left)}</b>"
        return f"Залишилось: <b>{self.money(left)}</b>"

    def text(self):
        overview = self.overview
        lines = [
            "📊 <b>Підсумок місяця</b>",
            self.period.label,
            "",
            f"Витрачено: <b>{self.money(overview.spent)}</b>{self.compared()}",
            f"Дохід: <b>{self.money(overview.earned)}</b>",
        ]
        if overview.saved > 0:
            lines.append(f"Відкладено: <b>{self.money(overview.saved)}</b>")
        elif overview.saved < 0:
            lines.append(f"Взято із заощаджень: <b>{self.money(-overview.saved)}</b>")
        lines.append(self.result())
        top = overview.categories()[:TOP_CATEGORIES]
        if top:
            lines += ["", "Найбільше пішло на:"]
            lines += [f"{escape(item['category'].name)}: {self.money(item['amount'])} ({item['share']}%)" for item in top]
        return "\n".join(lines + self.limit_lines())

    def limit_lines(self):
        items = self.overview.limit_items
        if not items:
            return []
        exceeded = sorted((item for item in items if item["over"] > 0), key=lambda item: item["over"], reverse=True)
        if not exceeded:
            return ["", f"Ліміти: вклалися в усі, їх {len(items)}"]
        lines = ["", f"Ліміти: перевищено {len(exceeded)} з {len(items)}"]
        for item in exceeded:
            limit = item["limit"]
            name = escape(limit.category.name) + (f" ({escape(limit.member.user.name)})" if limit.member else "")
            lines.append(f"🔴 {name}: на {self.money(item['over'])}")
        return lines

    def push_text(self):
        body = f"Витрачено {self.money(self.overview.spent)}, дохід {self.money(self.overview.earned)}"
        return f"Підсумок: {self.period.label}", body


def send_summaries(now=None):
    now = timezone.localtime(now)
    count = 0
    for user in recipients():
        try:
            count += send_summary(user, now)
        except Exception:
            log.exception("Month summary failed for user %s", user.pk)
    return count


def send_summary(user, now):
    notify = NotifySettings.of(user)
    membership = user.memberships.active().select_related("household").order_by("joined_at").first()
    if membership is None or not notify.summary or now.time() < notify.remind_at:
        return False
    household, today = membership.household, now.date()
    period = household.period(today)
    if period.day_number(today) > LAST_DAY_TO_SEND:
        return False
    summary = Summary(household, today)
    if summary.is_empty or not claim(notify, period.start):
        return False
    sent = 0
    try:
        sent = deliver(user, notify, summary)
    finally:
        if not sent:
            NotifySettings.objects.filter(pk=notify.pk).update(summary_sent_in=notify.summary_sent_in)
    return bool(sent)


def claim(notify, month):
    free = NotifySettings.objects.filter(pk=notify.pk).exclude(summary_sent_in=month)
    return bool(free.update(summary_sent_in=month))


def deliver(user, notify, summary):
    sent = 0
    factor = SecondFactor.objects.filter(user=user, telegram_chat_id__isnull=False).first()
    if factor and notify.telegram:
        try:
            telegram.send(factor.telegram_chat_id, summary.text())
            sent += 1
        except telegram.TelegramError:
            pass
    if push.configured():
        title, body = summary.push_text()
        try:
            sent += push.send_all(user, title, body, reverse("core:home"))
        except Exception:
            log.exception("Push summary failed for user %s", user.pk)
    return sent
