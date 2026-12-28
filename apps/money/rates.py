from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core.cache import cache
from django.utils import timezone
from django.utils.translation import gettext as _

FRESH_FOR = timedelta(days=3)
ASK_AGAIN = 5 * 60


class RateNotFound(Exception):
    pass


def uah_rate(currency, on_date):
    from .models import ExchangeRate

    if currency == "UAH":
        return Decimal("1")

    on_date = min(on_date, timezone.localdate())
    saved = latest(currency, on_date)
    if saved and on_date - saved.date <= FRESH_FOR:
        return saved.rate
    rate = download_rate(currency, on_date) or (saved.rate if saved else None)
    if rate is None:
        raise RateNotFound(_("Немає курсу %(currency)s на %(date)s") % {"currency": currency, "date": on_date})
    return rate


def convert_rate(currency, base_currency, on_date):
    if currency == base_currency:
        return Decimal("1")
    return uah_rate(currency, on_date) / uah_rate(base_currency, on_date)

def convert_amount(amount, source, target, on_date):
    if source == target:
        return amount
    return (amount * convert_rate(source, target, on_date)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def latest(currency, on_date):
    from .models import ExchangeRate

    return ExchangeRate.objects.filter(currency=currency, date__lte=on_date).order_by("-date").first()


def latest_rate(currency, on_date):
    saved = latest(currency, on_date)
    return saved.rate if saved else None


def download_rate(currency, on_date):
    from .nbu import NbuUnavailable, save_rates

    # pages convert many amounts, so one failed request must not be repeated for each of them
    down, empty = "nbu_down", f"nbu_empty_{currency}_{on_date}"
    if cache.get(down) or cache.get(empty):
        return None
    try:
        rate = save_rates(on_date).get(currency)
    except NbuUnavailable:
        cache.set(down, True, ASK_AGAIN)
        return None
    if rate is None:
        cache.set(empty, True, ASK_AGAIN)
    return rate
