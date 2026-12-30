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


def cookie_name(household):
    return f"first_steps_{household.pk}"


def first_steps(household):
    """What a new family still has to set up; nothing once every step is done."""
    imports = (
        ShortcutToken.objects.filter(membership__household=household).exists()
        or MonobankAccount.objects.filter(connection__membership__household=household, account__isnull=False).exists()
    )
    has_partner = household.memberships.active().count() > 1
    steps = [
        Step(
            _("Додайте рахунки"), _("Картки, готівка, заощадження: від них рахується, скільки у вас грошей."),
            reverse("money:accounts"), household.accounts.filter(is_archived=False).exists(),
        ),
        Step(
            _("Підключіть Apple Pay або Monobank"), _("Оплати карткою записуватимуться самі."),
            reverse("integrations:connections"), imports,
        ),
        Step(
            _("Поставте ліміти"), _("CashFlix попередить, коли витрачено 80%."),
            reverse("budgets:budget"), household.limits.exists(),
        ),
        Step(
            _("Запросіть партнера"), _("За посиланням, спільний бюджет на двох."),
            reverse("households:members"), has_partner or household.invitations.active().exists(),
        ),
    ]
    return [] if all(step.done for step in steps) else steps
