from dataclasses import dataclass

from django.urls import reverse
from django.utils.translation import gettext as _

from apps.integrations.models import MonobankAccount, ShortcutToken

COOKIE_AGE = 60 * 60 * 24 * 365


@dataclass
class Step:
    title: str
    text: str
    url: str
    done: bool
    form: str = ""
    is_optional: bool = False


def cookie_name(household):
    return f"first_steps_{household.pk}"


def first_steps(household):
    """What a new family still has to set up; nothing once every step is done."""
    imports = (
        ShortcutToken.objects.filter(membership__household=household, last_used_at__isnull=False).exists()
        or MonobankAccount.objects.filter(connection__membership__household=household, account__isnull=False).exists()
    )
    steps = [
        Step(
            _("Додайте рахунки"), _("Картки, готівка, заощадження: від них рахується, скільки у вас грошей."),
            reverse("money:accounts"), household.accounts.filter(is_archived=False).exists(),
        ),
        Step(
            _("Запишіть першу витрату"), _("Сума й категорія, решта за бажанням."),
            reverse("money:transactions"), household.transactions.expenses().exists(), form=reverse("money:transaction_create"),
        ),
        Step(
            _("Поставте ліміти"), _("CashFlix попередить, коли витрачено 80%."),
            reverse("budgets:budget"), household.limits.exists(),
        ),
        Step(
            _("Запросіть партнера"), _("За посиланням, спільний бюджет на двох."),
            reverse("households:members"), household.memberships.active().count() > 1,
        ),
        Step(
            _("Підключіть Monobank або Apple Pay"), _("Оплати карткою записуватимуться самі."),
            reverse("integrations:connections"), imports, is_optional=True,
        ),
    ]
    return [] if all(step.done or step.is_optional for step in steps) else steps
