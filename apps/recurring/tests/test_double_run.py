import datetime
import threading
from decimal import Decimal

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from apps.recurring import services
from apps.recurring.models import RecurringPayment
from apps.recurring.services import pay_now, run_due_payments

needs_row_locks = pytest.mark.skipif(
    "not __import__('django.db').db.connection.features.has_select_for_update", reason="SQLite has no row locks"
)


@pytest.fixture
def due(home, mono, home_subs):
    return RecurringPayment.objects.create(
        household=home, title="Spotify", amount=Decimal("199"), account=mono, category=home_subs,
        start_date=timezone.localdate(),
    )


def in_threads(job):
    gate = threading.Barrier(2)

    def run():
        try:
            gate.wait()
            job()
        finally:
            connection.close()

    threads = [threading.Thread(target=run) for _index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


@needs_row_locks
@pytest.mark.django_db(transaction=True)
def test_parallel_daily_runs_create_one_transaction(due, home):
    in_threads(run_due_payments)

    assert home.transactions.count() == 1


@needs_row_locks
@pytest.mark.django_db(transaction=True)
def test_parallel_payments_create_one_transaction(due, home):
    today = timezone.localdate()
    in_threads(lambda: pay_now(RecurringPayment.objects.get(pk=due.pk), Decimal("199"), today, due=today))

    assert home.transactions.count() == 1


def test_daily_run_rechecks_payment_before_writing(due, home, monkeypatch):
    original = services.lock

    def paid_meanwhile(pk):
        RecurringPayment.objects.filter(pk=pk).update(next_date=timezone.localdate() + datetime.timedelta(days=30))
        return original(pk)

    monkeypatch.setattr(services, "lock", paid_meanwhile)

    assert run_due_payments() == []
    assert not home.transactions.exists()


def test_second_click_on_pay_changes_nothing(client, due, home, yura):
    client.force_login(yura.user)
    url = reverse("recurring:payment_pay", args=[due.pk])
    page = client.get(url).content.decode()
    stamp = due.next_date.isoformat()
    assert f'name="due" value="{stamp}"' in page
    data = {"amount": "199", "date": stamp, "due": stamp}

    client.post(url, data)
    due.refresh_from_db()
    moved_to = due.next_date
    second = client.post(url, data)

    due.refresh_from_db()
    assert home.transactions.count() == 1
    assert due.next_date == moved_to
    assert "уже записано" in second.content.decode()


def test_broken_due_date_is_rejected(client, due, home, yura):
    client.force_login(yura.user)

    client.post(reverse("recurring:payment_pay", args=[due.pk]), {"amount": "199", "date": "2026-10-22", "due": "abc"})

    assert not home.transactions.exists()


@pytest.mark.parametrize("url_name", [
    "money:transaction_create", "money:account_create", "money:category_create",
    "goals:goal_create", "recurring:payment_create", "budgets:limit_create",
])
def test_forms_block_the_button_while_saving(client, yura, mono, url_name):
    client.force_login(yura.user)

    assert 'hx-disabled-elt="find button[type=submit]"' in client.get(reverse(url_name)).content.decode()


def test_paying_without_rate_is_a_form_error(client, home, usd_account, home_subs, yura):
    item = RecurringPayment.objects.create(
        household=home, title="Хостинг", amount=Decimal("5"), account=usd_account, category=home_subs,
        start_date=timezone.localdate(),
    )
    client.force_login(yura.user)

    response = client.post(reverse("recurring:payment_pay", args=[item.pk]), {"amount": "5", "date": "2026-10-22"})

    assert response.status_code == 200
    assert "Немає курсу валюти" in response.content.decode()
    item.refresh_from_db()
    assert item.next_date == timezone.localdate()
