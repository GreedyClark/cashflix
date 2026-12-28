import datetime
import json
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core.dashboard import Overview
from apps.households.services import create_household
from apps.integrations.models import ShortcutToken
from apps.money.ingest import ingest
from apps.money.models import Transaction
from apps.recurring.models import PaymentAlias, PaymentMatch, RecurringPayment
from apps.recurring.services import run_due_payments


@pytest.fixture
def today():
    return timezone.localdate()


@pytest.fixture
def yura_client(client, yura):
    client.force_login(yura.user)
    return client


@pytest.fixture
def plan(home, mono, home_subs, today):
    def create(title="Spotify", amount="199", **fields):
        data = {"account": mono, "category": home_subs, "start_date": today, "mode": "remind", **fields}
        return RecurringPayment.objects.create(household=home, title=title, amount=Decimal(amount), **data)

    return create


@pytest.fixture
def bank(home, mono):
    def send(title="Spotify AB", amount="199", days=0, **fields):
        data = {
            "account": mono, "amount": Decimal(amount), "title": title, "source": "monobank",
            "occurred_at": timezone.now() + datetime.timedelta(days=days), "external_id": f"{title}{days}{amount}", **fields,
        }
        return ingest(home, **data)

    return send


def closed(payment):
    before = payment.next_date
    payment.refresh_from_db()
    return payment.next_date > before


def press(client, name, tx):
    return client.post(reverse(f"recurring:{name}", args=[tx.pk]))


def test_same_name_closes_payment(plan, bank):
    payment = plan()

    tx, _status = bank()

    assert closed(payment)
    assert tx.payment_match.is_confirmed and tx.payment_match.payment == payment


@pytest.mark.parametrize("days, closes", [(-4, False), (-3, True), (5, True), (6, False)])
def test_only_near_the_due_date(plan, bank, today, days, closes):
    payment = plan(start_date=today - datetime.timedelta(days=days))

    bank()

    assert closed(payment) == closes


def test_other_name_only_asks(plan, bank, yura_client):
    payment = plan(title="Зарплата Юри")
    tx, _status = bank(title="Від: ТОВ Роботодавець")
    assert not closed(payment)
    assert not tx.payment_match.is_confirmed

    page = yura_client.get(reverse("money:transaction_edit", args=[tx.pk])).content.decode()
    assert "Так, це він" in page
    assert "це платіж?" in yura_client.get(reverse("money:transactions")).content.decode()

    press(yura_client, "match_confirm", tx)
    assert closed(payment)

    bank(title="Від: ТОВ Роботодавець", days=28, external_id="next")
    assert closed(payment)


def test_answer_no_leaves_payment(plan, bank, yura_client):
    payment = plan(title="Зарплата Юри")
    tx, _status = bank(title="Аптека")

    press(yura_client, "match_undo", tx)

    assert not closed(payment)
    assert not PaymentMatch.objects.exists()
    assert Transaction.objects.filter(pk=tx.pk).exists()


@pytest.mark.parametrize("change", ["amount", "account", "type"])
def test_other_amount_account_or_type_does_nothing(plan, bank, cash, salary, change):
    payment = plan()
    different = {"amount": {"amount": "200"}, "account": {"account": cash}, "type": {"kind": "income"}}

    bank(**different[change])

    assert not closed(payment)
    assert not PaymentMatch.objects.exists()


def test_approximate_amount_needs_name_or_category(plan, bank, home, food):
    payment = plan(title="Світло", amount="1000", is_approximate=True)

    bank(title="Сільпо", amount="1100", category=food)
    assert not PaymentMatch.objects.exists()
    bank(title="Світло", amount="1160")
    assert not PaymentMatch.objects.exists()
    bank(title="Світло", amount="1140")
    assert closed(payment)


def test_foreign_payment_allows_bank_rate(plan, bank, usd_rate):
    payment = plan(title="ChatGPT", amount="20", currency="USD")

    bank(title="ChatGPT Plus", amount="840")

    assert closed(payment)


def test_bank_operation_joins_the_automatic_one(plan, bank, home):
    payment = plan(mode="auto")
    run_due_payments()
    Transaction.objects.update(created_at=timezone.now() - datetime.timedelta(hours=9))

    tx, status = bank()
    again, status_again = bank()

    assert (status, status_again, home.transactions.count()) == ("merged", "duplicate", 1)
    assert (tx.source, again.pk) == ("monobank", tx.pk)
    payment.refresh_from_db()
    assert run_due_payments() == []


def test_automatic_payment_is_not_written_after_the_bank(plan, bank, home, today):
    plan(mode="auto", start_date=today)

    bank()

    assert run_due_payments() == []
    assert home.transactions.count() == 1


def test_confirming_removes_the_automatic_twin(plan, bank, home, yura_client):
    plan(mode="auto", title="Музика")
    run_due_payments()
    Transaction.objects.update(created_at=timezone.now() - datetime.timedelta(hours=9))
    tx, _status = bank(title="SPOTIFY AB")
    assert home.transactions.count() == 2

    press(yura_client, "match_confirm", tx)

    assert home.transactions.get() == tx


def test_not_it_opens_payment_again_and_forgets_name(plan, bank, yura_client, today):
    payment = plan(title="Музика")
    tx, _status = bank()
    press(yura_client, "match_confirm", tx)
    assert PaymentAlias.objects.exists()

    press(yura_client, "match_undo", tx)

    payment.refresh_from_db()
    assert payment.next_date == today
    assert not PaymentAlias.objects.exists() and not PaymentMatch.objects.exists()


def test_deleting_operation_opens_manual_payment_and_undo_closes(plan, bank, yura_client, today):
    payment = plan()
    tx, _status = bank()

    yura_client.post(reverse("money:transaction_delete", args=[tx.pk]))
    payment.refresh_from_db()
    assert payment.next_date == today

    yura_client.post(reverse("money:transaction_undo"))
    assert closed(payment)


def test_deleted_automatic_operation_does_not_come_back(plan, bank, home, yura_client):
    plan(mode="auto")
    run_due_payments()
    Transaction.objects.update(created_at=timezone.now() - datetime.timedelta(hours=9))
    tx, _status = bank()

    yura_client.post(reverse("money:transaction_delete", args=[tx.pk]))

    assert run_due_payments() == []
    assert not home.transactions.exists()


def test_rent_and_salary_are_counted_once(plan, bank, home, mono, salary, yura, today):
    plan(title="Оренда", amount="12000")
    plan(title="Зарплата", amount="30000", type="income", category=salary, member=yura)
    before = Overview(home)
    room, income = before.spending()["room"], before.income_forecast

    bank(title="Оренда", amount="12000")
    bank(title="Зарплата", amount="30000", kind="income", member=yura, category=salary)

    after = Overview(home)
    assert after.income_forecast == income
    assert after.spending()["room"] == room + Decimal("30000")


def test_manual_entry_closes_payment(plan, yura_client, mono, home_subs):
    payment = plan()

    response = yura_client.post(reverse("money:transaction_create"), {
        "type": "expense", "amount": "199", "title": "Spotify", "category": home_subs.pk, "account": mono.pk, "when": "today", "member": "",
    })

    assert closed(payment)
    assert "платіж «Spotify» закрито" in response.content.decode()


def test_shortcut_says_what_it_closed(client, plan, yura, mono):
    plan()
    _token, raw = ShortcutToken.issue(yura)

    response = client.post(
        reverse("integrations:shortcut_api"), json.dumps({"amount": "199", "merchant": "Spotify", "card": "Монобанк"}),
        content_type="application/json", headers={"Authorization": f"Bearer {raw}"},
    )

    assert "закрито платіж «Spotify»" in response.json()["message"]


def test_stranger_cannot_answer(client, plan, bank, user):
    plan(title="Музика")
    tx, _status = bank()
    create_household(user, "Чужий дім")
    client.force_login(user)

    assert press(client, "match_confirm", tx).status_code == 404
    assert press(client, "match_undo", tx).status_code == 404


def test_archive_warns_about_money(yura_client, mono, cash):
    page = yura_client.get(reverse("money:account_archive", args=[mono.pk])).content.decode()
    assert "На рахунку є гроші" in page and "1" in page
    mono.refresh_from_db()
    assert not mono.is_archived

    cards = yura_client.get(reverse("money:accounts")).content.decode()
    assert f'hx-get="{reverse("money:account_archive", args=[mono.pk])}"' in cards
    assert f'hx-post="{reverse("money:account_archive", args=[cash.pk])}"' in cards


@pytest.mark.parametrize("planned, sent, same", [
    ("Netflix", "NETFLIX.COM", True), ("YouTube Premium", "Google YouTube", False), ("Spotify Family", "Spotify", True),
    ("Київстар", "Kyivstar", False), ("Інтернет", "com.ua", False),
])
def test_names_from_bank(plan, bank, planned, sent, same):
    payment = plan(title=planned)

    bank(title=sent)

    assert closed(payment) == same


def test_salary_gets_its_category(plan, bank, salary, yura, yura_client):
    plan(title="Зарплата Юри", amount="31261", type="income", category=salary, member=yura)
    tx, _status = bank(title="Від: ТОВ Роботодавець", amount="31261", kind="income", member=yura)
    assert tx.category != salary
    page = yura_client.get(reverse("money:transaction_edit", args=[tx.pk])).content.decode()
    assert "Так, це він" in page and "Схоже на переказ" not in page

    press(yura_client, "match_confirm", tx)
    tx.refresh_from_db()
    assert (tx.category, tx.needs_review) == (salary, False)

    later, _status = bank(title="Від: ТОВ Роботодавець", amount="31261", kind="income", member=yura, days=28, external_id="n")
    later.refresh_from_db()
    assert later.category == salary


def test_category_chosen_by_person_is_kept(plan, bank, food, home_subs):
    plan(category=home_subs)

    tx, _status = bank(category=food)

    assert tx.category == food
