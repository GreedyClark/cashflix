import datetime
import json
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core.dashboard import Overview
from apps.households.services import create_household, remove_member
from apps.money.models import ExchangeRate, Transaction


@pytest.fixture
def yura_client(client, yura):
    client.force_login(yura.user)
    return client


@pytest.fixture
def silpo(home, mono, food, olya):
    return Transaction.objects.create(
        household=home, account=mono, category=food, member=olya, amount=Decimal("486"),
        title="Сільпо", date=datetime.date(2026, 10, 14),
    )


def payload(**fields):
    data = {
        "type": "expense", "amount": "486,50", "title": "Сільпо", "when": "other", "date": "2026-10-14",
        "member": "", "note": "",
    }
    data.update(fields)
    return data


def test_new_form_suggests_my_account_and_me(yura_client, mono, yura):
    response = yura_client.get(reverse("money:transaction_create"))
    form = response.context["form"]

    assert response.status_code == 200
    assert form.initial["member"] == yura
    assert form.initial["account"] == mono


def test_create_expense_with_comma_amount(yura_client, home, mono, food, yura):
    response = yura_client.post(
        reverse("money:transaction_create"), payload(account=mono.pk, category=food.pk, member=yura.pk)
    )

    assert response.status_code == 200
    assert json.loads(response["HX-Trigger"])["transactionsChanged"]
    assert "Операцію додано" in response.content.decode()
    tx = home.transactions.get()
    assert tx.amount == Decimal("486.50")
    assert tx.member == yura
    assert tx.created_by == yura.user


def test_errors_are_shown_in_form(yura_client, home, mono):
    response = yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, amount="0", title=""))

    assert response.status_code == 200
    html = response.content.decode()
    assert "Вкажіть суму більше нуля." in html
    assert "Оберіть категорію." in html
    assert not home.transactions.exists()


def test_transfer_ignores_category(yura_client, home, mono, cash, food):
    yura_client.post(
        reverse("money:transaction_create"),
        payload(type="transfer", account=mono.pk, to_account=cash.pk, category=food.pk, title="Готівка"),
    )

    tx = home.transactions.get()
    assert tx.is_transfer
    assert tx.category is None
    assert tx.to_account == cash


def test_edit_changes_amount_and_category(yura_client, silpo, home_subs):
    response = yura_client.post(
        reverse("money:transaction_edit", args=[silpo.pk]),
        payload(account=silpo.account_id, category=home_subs.pk, amount="500"),
    )

    assert response["HX-Reswap"] == "none"
    silpo.refresh_from_db()
    assert silpo.amount == Decimal("500")
    assert silpo.amount_base == Decimal("500")
    assert silpo.category == home_subs


def test_delete_and_undo(yura_client, home, silpo):
    response = yura_client.post(reverse("money:transaction_delete", args=[silpo.pk]))

    assert reverse("money:transaction_undo") in response.content.decode()
    assert not home.transactions.exists()

    yura_client.post(reverse("money:transaction_undo"))

    restored = home.transactions.get()
    assert restored.pk == silpo.pk
    assert restored.amount == Decimal("486")
    assert restored.member == silpo.member
    assert restored.created_at == silpo.created_at


def test_other_family_cannot_open_or_delete(client, silpo, user):
    create_household(user, "Чужий дім")
    client.force_login(user)

    assert client.get(reverse("money:transaction_edit", args=[silpo.pk])).status_code == 404
    assert client.post(reverse("money:transaction_delete", args=[silpo.pk])).status_code == 404
    assert Transaction.objects.filter(pk=silpo.pk).exists()


def test_cannot_use_category_of_other_family(yura_client, home, mono, user):
    stranger = create_household(user, "Чужий дім")
    foreign = stranger.categories.get(name="Продукти")

    response = yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=foreign.pk))

    assert response.status_code == 200
    assert not home.transactions.exists()


def test_today_and_yesterday_shortcuts(yura_client, home, mono, food):
    yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=food.pk, when="yesterday"))

    assert home.transactions.get().date == timezone.localdate() - datetime.timedelta(days=1)


def test_category_of_other_type_is_rejected(yura_client, home, mono, salary):
    response = yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=salary.pk))

    assert "Оберіть категорію." in response.content.decode()
    assert not home.transactions.exists()


def test_income_without_title_uses_category(yura_client, home, mono, salary, yura):
    yura_client.post(
        reverse("money:transaction_create"),
        payload(type="income", account=mono.pk, category=salary.pk, member=yura.pk, title="", amount="30000"),
    )

    assert home.transactions.get().title == "Зарплата"


def test_income_without_category_asks_for_one(yura_client, home, mono):
    response = yura_client.post(reverse("money:transaction_create"), payload(type="income", account=mono.pk, title=""))

    assert "Оберіть категорію." in response.content.decode()
    assert not home.transactions.exists()


def test_refund_checkbox_stores_negative_expense(yura_client, home, mono, food):
    yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=food.pk, amount="200", is_refund="on"))

    tx = home.transactions.get()
    assert (tx.amount, tx.is_refund) == (Decimal("-200.00"), True)
    mono.refresh_from_db()
    assert mono.get_balance() == Decimal("1200.00")


def test_converting_to_transfer_absorbs_other_half(yura_client, home, mono, cash, food):
    gifts = home.categories.get(kind="income", name="Подарунки")
    out = Transaction.objects.create(household=home, account=mono, category=food, amount=Decimal("500"), title="Переказ на картку", date=datetime.date(2026, 10, 14))
    Transaction.objects.create(household=home, account=cash, category=gifts, type="income", amount=Decimal("500"), title="Переказ з картки", date=datetime.date(2026, 10, 14))

    yura_client.post(reverse("money:transaction_edit", args=[out.pk]), payload(type="transfer", account=mono.pk, to_account=cash.pk, title="Переказ на картку", amount="500"))

    tx = home.transactions.get()
    assert (tx.type, tx.to_account) == ("transfer", cash)


def test_buying_dollars_as_expense_asks_for_transfer(yura_client, home, mono, food):
    response = yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=food.pk, title="купівля доларів", amount="41283"))

    assert "Все одно записати як витрату" in response.content.decode()
    assert not home.transactions.exists()

    yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=food.pk, title="купівля доларів", amount="41283", keep_expense="on"))

    assert home.transactions.get().type == "expense"


def test_edit_keeps_former_member(yura_client, silpo, olya):
    remove_member(olya)
    url = reverse("money:transaction_edit", args=[silpo.pk])
    form = yura_client.get(url).context["form"]
    assert [o["object"] for o in form.member_options() if o["checked"]] == [olya]

    yura_client.post(url, payload(title="Нова назва", amount="250", category=silpo.category_id, account=silpo.account_id, member=olya.pk))

    silpo.refresh_from_db()
    assert (silpo.title, silpo.member) == ("Нова назва", olya)


def test_new_form_does_not_offer_former_member(yura_client, mono, olya):
    remove_member(olya)

    form = yura_client.get(reverse("money:transaction_create")).context["form"]

    assert olya not in [o["object"] for o in form.member_options()]


def test_missing_rate_is_a_form_error(yura_client, home, usd_account, food):
    response = yura_client.post(reverse("money:transaction_create"), payload(category=food.pk, account=usd_account.pk))

    assert response.status_code == 200
    assert "Немає курсу валюти" in response.content.decode()
    assert not home.transactions.exists()


@pytest.fixture
def dollars(home, usd_account, food):
    today = timezone.localdate()
    old = today - datetime.timedelta(days=40)
    ExchangeRate.objects.create(currency="USD", date=old, rate=Decimal("40"))
    ExchangeRate.objects.create(currency="USD", date=today, rate=Decimal("50"))
    return Transaction.objects.create(
        household=home, account=usd_account, category=food, amount=Decimal("5"), title="Хостинг", date=old
    )


@pytest.mark.parametrize("fields, expected", [({"when": "today"}, "250.00"), ({"when": "other"}, "200.00")])
def test_rate_follows_final_date(yura_client, dollars, fields, expected):
    data = payload(
        amount="5", title="Хостинг", category=dollars.category_id, account=dollars.account_id, date=dollars.date.isoformat(),
        **{"initial-date": dollars.date.isoformat()}, **fields,
    )

    yura_client.post(reverse("money:transaction_edit", args=[dollars.pk]), data)

    dollars.refresh_from_db()
    assert dollars.amount_base == Decimal(expected)


def test_edit_operation_of_archived_accounts(yura_client, home, mono, cash, silpo):
    transfer = Transaction.objects.create(
        household=home, type="transfer", account=mono, to_account=cash, amount=Decimal("100"), title="Готівка", date=silpo.date
    )
    home.accounts.update(is_archived=True)

    yura_client.post(
        reverse("money:transaction_edit", args=[silpo.pk]),
        payload(title="Нова назва", category=silpo.category_id, account=mono.pk),
    )
    yura_client.post(
        reverse("money:transaction_edit", args=[transfer.pk]),
        payload(type="transfer", title="Зняв готівку", amount="100", account=mono.pk, to_account=cash.pk),
    )

    silpo.refresh_from_db()
    transfer.refresh_from_db()
    assert (silpo.title, transfer.title, transfer.to_account) == ("Нова назва", "Зняв готівку", cash)


def test_new_operation_does_not_offer_archived_account(yura_client, mono, cash):
    mono.is_archived = True
    mono.save()

    form = yura_client.get(reverse("money:transaction_create")).context["form"]

    assert [option["object"] for group in form.account_picker()["groups"] for option in group.items] == [cash]


@pytest.mark.parametrize("amount", ["999999999999,99", "1000000000"])
def test_huge_amount_is_a_form_error(yura_client, home, usd_account, food, usd_rate, amount):
    response = yura_client.post(
        reverse("money:transaction_create"), payload(amount=amount, category=food.pk, account=usd_account.pk)
    )

    assert "Завелика сума" in response.content.decode()
    assert not home.transactions.exists()
    assert yura_client.get(reverse("core:home")).status_code == 200


def test_largest_allowed_amount_is_saved(yura_client, home, usd_account, food, usd_rate):
    yura_client.post(
        reverse("money:transaction_create"), payload(amount="999999999,99", category=food.pk, account=usd_account.pk)
    )

    assert home.transactions.get().amount == Decimal("999999999.99")
    assert yura_client.get(reverse("core:home")).status_code == 200


def test_undo_after_category_is_deleted(yura_client, home, silpo):
    yura_client.post(reverse("money:transaction_delete", args=[silpo.pk]))
    silpo.category.delete()

    response = yura_client.post(reverse("money:transaction_undo"))

    assert response.status_code == 200
    assert "Не вдалося повернути" in response.content.decode()
    assert not home.transactions.exists()


def test_undo_after_account_is_deleted(yura_client, home, silpo):
    yura_client.post(reverse("money:transaction_delete", args=[silpo.pk]))
    silpo.account.delete()

    assert "Не вдалося повернути" in yura_client.post(reverse("money:transaction_undo")).content.decode()


def test_undo_with_nothing_to_restore(yura_client, home):
    assert "Операцію повернуто" not in yura_client.post(reverse("money:transaction_undo")).content.decode()


def test_new_family_is_led_to_first_account(yura_client, home):
    form = yura_client.get(reverse("money:transaction_create")).content.decode()
    page = yura_client.get(reverse("money:transactions")).content.decode()

    for html in (form, page):
        assert "Додати рахунок" in html and reverse("money:account_create") in html


def test_empty_operations_offer_first_expense(yura_client, home, mono):
    page = yura_client.get(reverse("money:transactions")).content.decode()

    assert "Додати операцію" in page and "Додати рахунок" not in page


def test_undo_keeps_bank_id_and_review_mark(yura_client, home, silpo):
    moment = timezone.make_aware(datetime.datetime(2026, 10, 14, 12, 30))
    Transaction.objects.filter(pk=silpo.pk).update(source="monobank", external_id="m1", needs_review=True, occurred_at=moment)

    yura_client.post(reverse("money:transaction_delete", args=[silpo.pk]))
    yura_client.post(reverse("money:transaction_undo"))

    tx = home.transactions.get()
    assert (tx.external_id, tx.needs_review, tx.occurred_at) == ("m1", True, moment)


def test_undo_does_not_double_operation_the_bank_sent_again(yura_client, home, mono, food, silpo):
    Transaction.objects.filter(pk=silpo.pk).update(source="monobank", external_id="m1")
    yura_client.post(reverse("money:transaction_delete", args=[silpo.pk]))
    again = home.transactions.create(account=mono, category=food, amount=5, title="Сільпо", source="monobank", external_id="m1")

    response = yura_client.post(reverse("money:transaction_undo"))

    assert response.status_code == 200
    assert home.transactions.get() == again


def test_transfer_through_another_card_counts_for_the_owner_of_money(yura_client, home, mono, yura, olya):
    pillow = home.accounts.create(name="Подушка", kind="savings")
    transfer = home.transactions.create(
        type="transfer", account=mono, to_account=pillow, amount=Decimal("500"), to_amount=Decimal("500"),
        title="Відкладено", date=timezone.localdate(), member=olya,
    )
    assert (Overview(home, member=olya).saved, Overview(home, member=yura).saved) == (Decimal("500"), 0)

    page = yura_client.get(reverse("money:transaction_edit", args=[transfer.pk])).content.decode()
    assert "Чиї це гроші" in page
    yura_client.post(
        reverse("money:transaction_edit", args=[transfer.pk]),
        payload(type="transfer", title="Відкладено", amount="500", account=mono.pk, to_account=pillow.pk, member=yura.pk, when="today"),
    )

    transfer.refresh_from_db()
    assert transfer.member == yura
    assert (Overview(home, member=olya).saved, Overview(home, member=yura).saved) == (0, Decimal("500"))
    assert Overview(home).saved == Decimal("500")


def test_transfer_without_savings_account_offers_to_create_one(yura_client, home, mono, cash):
    link = reverse("money:account_create") + "?kind=savings"
    assert link in yura_client.get(reverse("money:transaction_create")).content.decode()
    assert yura_client.get(link).context["form"]["kind"].value() == "savings"

    home.accounts.create(name="Подушка", kind="savings")
    assert link not in yura_client.get(reverse("money:transaction_create")).content.decode()


def test_expense_and_transfer_without_title(yura_client, home, mono, cash, food):
    yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=food.pk, title=""))
    yura_client.post(reverse("money:transaction_create"), payload(type="transfer", account=mono.pk, to_account=cash.pk, title=""))

    assert set(home.transactions.values_list("title", flat=True)) == {"Продукти", "Переказ"}
    assert not home.merchant_rules.exists()


def test_title_taken_from_category_follows_it(yura_client, home, mono, food):
    yura_client.post(reverse("money:transaction_create"), payload(account=mono.pk, category=food.pk, title=""))
    tx = home.transactions.get()
    fun = home.categories.get(kind="expense", name="Розваги")
    yura_client.post(reverse("money:transaction_edit", args=[tx.pk]), payload(account=mono.pk, category=fun.pk, title="Продукти"))

    tx.refresh_from_db()
    assert tx.title == "Розваги"


def many_accounts(home, yura, olya):
    names = [("Моя картка", "card", yura), ("Моя готівка", "cash", yura), ("Її картка", "card", olya), ("Спільна", "card", None)]
    names += [("Подушка", "savings", None), ("Відпустка", "savings", olya), ("Облігації", "investment", yura)]
    return {name: home.accounts.create(name=name, kind=kind, owner=owner) for name, kind, owner in names}


def test_accounts_are_grouped_by_person_and_purpose(yura_client, home, yura, olya):
    accounts = many_accounts(home, yura, olya)
    picker = yura_client.get(reverse("money:transaction_create")).context["form"].account_picker()

    shown = [(group.title, [option["object"].name for option in group.items]) for group in picker["groups"]]
    assert shown == [
        ("Мої", ["Моя готівка", "Моя картка"]),
        ("Спільні", ["Спільна"]),
        (olya.user.name, ["Її картка"]),
        ("Заощадження", ["Відпустка", "Подушка"]),
        ("Інвестиції", ["Облігації"]),
    ]
    assert picker["is_long"] and picker["count"] == len(accounts)


def test_accounts_used_last_are_shown_first(yura_client, home, yura, olya, food):
    accounts = many_accounts(home, yura, olya)
    for name in ("Її картка", "Спільна"):
        home.transactions.create(
            account=accounts[name], category=food, member=yura, amount=Decimal("1"), date=timezone.localdate(), title="x",
        )
    picker = yura_client.get(reverse("money:transaction_create")).context["form"].account_picker()

    quick = {option["object"].name for group in picker["groups"] for option in group.items if option["quick"]}
    assert quick == {"Спільна", "Її картка", "Моя готівка"}


def test_few_accounts_are_not_folded(yura_client, mono, cash):
    picker = yura_client.get(reverse("money:transaction_create")).context["form"].account_picker()
    assert not picker["is_long"]
    assert "Усі рахунки (" not in yura_client.get(reverse("money:transaction_create")).content.decode()


def test_details_open_only_when_something_is_there(yura_client, home, mono, food):
    tx = home.transactions.create(account=mono, category=food, amount=Decimal("5"), date=datetime.date(2026, 10, 14), title="x")
    url = reverse("money:transaction_edit", args=[tx.pk])
    page = yura_client.get(url)
    assert not page.context["form"].more_is_open() and "14 жовтня" in page.content.decode()
    tx.note = "чек"
    tx.save()
    assert yura_client.get(url).context["form"].more_is_open()


def test_accounts_page_shows_groups_with_totals(yura_client, home, yura, olya):
    many_accounts(home, yura, olya)
    html = yura_client.get(reverse("money:accounts")).content.decode()
    assert html.index("Мої<span") < html.index("Спільні<span") < html.index("Заощадження<span")
