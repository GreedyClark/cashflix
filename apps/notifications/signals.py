from django.core.signals import request_finished
from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.money.models import Transaction

from .limits import check_waiting, remember_household


@receiver(post_save, sender=Transaction)
def mark_household(instance, **kwargs):
    if instance.type == Transaction.Type.EXPENSE:
        remember_household(instance.household_id)


@receiver(request_finished)
def alert_after_response(**kwargs):
    # the answer is already sent, so a slow Telegram does not hold the person who saves an expense
    check_waiting()
