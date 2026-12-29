from django.core.signals import request_finished
from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.money.models import Transaction

from .bot_category import SOURCES, ask_waiting, remember_operation


@receiver(post_save, sender=Transaction)
def mark_operation(instance, created, **kwargs):
    if created and instance.needs_review and instance.source in SOURCES:
        remember_operation(instance.pk)


@receiver(request_finished)
def ask_after_response(**kwargs):
    ask_waiting()
