from django.utils import timezone

from apps.budgets.months import settle_all
from apps.households.models import Household
from apps.money.models import ExchangeRate
from apps.money.nbu import NbuUnavailable, save_rates
from apps.notifications.limits import check_all
from apps.notifications.reminders import send_reminders
from apps.notifications.summary import send_summaries
from apps.recurring.services import run_due_payments


def run_daily(now=None):
    today = timezone.localdate(now)
    report = []
    if ExchangeRate.objects.filter(date=today).exists():
        report.append("Rates: already saved today")
    else:
        try:
            rates = save_rates(today)
            report.append("Rates: " + ", ".join(f"{code} {rate}" for code, rate in sorted(rates.items())))
        except NbuUnavailable as error:
            report.append(f"NBU unavailable: {error}")
    for household in Household.objects.filter(transactions__budget_date__isnull=True).distinct():
        settle_all(household)
    created = run_due_payments()
    report.append(f"Recurring: created {len(created)} transaction(s)")
    report.append(f"Reminders: sent to {send_reminders(now)} person(s)")
    report.append(f"Limits: sent to {check_all(now)} person(s)")
    report.append(f"Summaries: sent to {send_summaries(now)} person(s)")
    return report
