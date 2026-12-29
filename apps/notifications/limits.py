"""Tells people once a month per limit that 80% is spent and that the limit is used up."""
import logging
import threading

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from apps.budgets.income import MonthIncome
from apps.budgets.models import Limit
from apps.core.templatetags.money import money
from apps.households.models import Household
from apps.twofactor import telegram
from apps.twofactor.models import SecondFactor

from . import push
from .models import LimitAlert, NotifySettings
from .reminders import recipients

log = logging.getLogger(__name__)
MARKS = {Limit.State.WARN: "🟡", Limit.State.CRIT: "🔴"}
waiting = threading.local()


def remember_household(household_id):
    if not hasattr(waiting, "households"):
        waiting.households = set()
    waiting.households.add(household_id)


def check_waiting():
    households, waiting.households = getattr(waiting, "households", set()), set()
    for household in Household.objects.filter(pk__in=households) if households else []:
        check(household)


def check(household, now=None, morning_only=False):
    try:
        return notify_household(household, timezone.localtime(now), morning_only)
    except Exception:
        log.exception("Limit alerts failed for household %s", household.pk)
        return 0


class Spent:
    def __init__(self, limit, amount):
        self.limit = limit
        self.amount = amount
        self.state = limit.state_for(limit.spent, amount)
        self.currency = limit.household.base_currency

    @property
    def name(self):
        return self.limit.category.name + ("" if self.limit.is_shared else " (ваш ліміт)")

    @property
    def title(self):
        over = self.limit.spent - self.amount
        if over > 0:
            return f"перевищено на {money(over, self.currency)}"
        if over == 0:
            return "ліміт вичерпано"
        return f"витрачено {int(self.limit.spent / self.amount * 100)}%, лишилось {money(-over, self.currency)}"

    @property
    def details(self):
        return f"{money(self.limit.spent, self.currency)} з {money(self.amount, self.currency)}"


def spent_limits(household, today):
    period = household.period(today)
    limits = list(
        Limit.objects.filter(household=household, category__is_archived=False)
        .filter(Q(member__isnull=True) | Q(member__left_at__isnull=True))
        .select_related("category", "member", "household")
        .with_spent(period.start, period.end)
    )
    income = MonthIncome(household, period, today) if any(limit.is_percent for limit in limits) else None
    found = []
    for limit in limits:
        # a share of income is compared with the expected month, or every purchase before the salary would alarm
        amount = income.amounts(limit)[1] if limit.is_percent else limit.amount
        if amount:
            item = Spent(limit, amount)
            if item.state in MARKS:
                found.append(item)
    return found


def notify_household(household, now, morning_only):
    today = now.date()
    people = recipients().filter(memberships__in=household.memberships.active()).distinct()
    if not people:
        return 0
    items = spent_limits(household, today)
    if not items:
        return 0
    month = household.period(today).start
    count = 0
    for user in people:
        settings = NotifySettings.of(user)
        if not settings.limits or (morning_only and now.time() < settings.remind_at):
            continue
        mine = [item for item in items if item.limit.is_shared or item.limit.member.user_id == user.pk]
        claimed = [(item, alert) for item in mine if (alert := claim(item, user, month))]
        if not claimed:
            continue
        sent = 0
        try:
            sent = deliver(user, settings, [item for item, _alert in claimed])
        finally:
            if not sent:
                LimitAlert.objects.filter(pk__in=[alert.pk for _item, alert in claimed]).delete()
        count += bool(sent)
    return count


def claim(item, user, month):
    alerts = LimitAlert.objects.filter(limit=item.limit, user=user, month=month)
    if item.state == Limit.State.WARN and alerts.exists():
        return None
    alert, created = LimitAlert.objects.get_or_create(limit=item.limit, user=user, month=month, state=item.state)
    return alert if created else None


def deliver(user, settings, items):
    sent = 0
    factor = SecondFactor.objects.filter(user=user, telegram_chat_id__isnull=False).first()
    if factor and settings.telegram:
        lines = [f"{MARKS[item.state]} <b>{escape(item.name)}</b>: {item.title}\n{item.details}" for item in items]
        try:
            telegram.send(factor.telegram_chat_id, "\n\n".join(lines))
            sent += 1
        except telegram.TelegramError:
            pass
    if push.configured():
        if len(items) == 1:
            title, body = items[0].name, f"{items[0].title[:1].upper()}{items[0].title[1:]} · {items[0].details}"
        else:
            title, body = "Ліміти", "\n".join(f"{item.name}: {item.title}" for item in items[:4])
        try:
            sent += push.send_all(user, title, body, reverse("budgets:budget"))
        except Exception:
            log.exception("Push about limits failed for user %s", user.pk)
    return sent


def check_all(now=None):
    # payments written at night by the schedule wait for the hour each person has chosen
    waiting.households = set()
    households = Household.objects.filter(limits__isnull=False).distinct()
    return sum(check(household, now, morning_only=True) for household in households)
