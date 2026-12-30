import re
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings
from django.urls import reverse

from apps.goals.jars import add_jars
from apps.goals.models import Goal
from apps.money.models import Account
from apps.money.skins import SKINS


@pytest.fixture
def signed_in(client, yura):
    client.force_login(yura.user)
    return client


@pytest.mark.parametrize("name, kind, look", [
    ("Monobank Чорна Юра", "card", "space"),
    ("olichka Monobank біла", "card", "waves"),
    ("Приват", "card", "leaves"),
    ("Platinum Mastercard", "card", "stripes"),
    ("готівка", "cash", "breeze"),
    ("Inzhur", "investment", "dunes"),
])
def test_skin_is_guessed_from_name_and_kind(home, name, kind, look):
    assert home.accounts.create(name=name, kind=kind).look == look


def test_chosen_skin_wins_and_auto_returns_guess(signed_in, home, mono):
    url = reverse("money:account_edit", args=[mono.pk])
    data = {"name": "Чорна", "kind": "card", "currency": "UAH", "owner": "", "opening_balance": "0"}
    signed_in.post(url, {**data, "skin": "hills"})
    mono.refresh_from_db()
    assert mono.look == "hills"
    assert "skin-hills" in signed_in.get(reverse("money:accounts")).content.decode()

    signed_in.post(url, {**data, "skin": ""})
    mono.refresh_from_db()
    assert (mono.skin, mono.look) == ("", "space")


def test_unknown_skin_is_rejected(signed_in, home, mono):
    data = {"name": "x", "kind": "card", "currency": "UAH", "owner": "", "opening_balance": "0", "skin": "../../x"}
    signed_in.post(reverse("money:account_edit", args=[mono.pk]), data)
    mono.refresh_from_db()
    assert (mono.name, mono.skin) == ("Монобанк", "")


def test_every_skin_has_picture_and_style():
    css = Path(settings.BASE_DIR, "static/css/cashflix.css").read_text(encoding="utf8")
    for skin, _label in SKINS:
        assert Path(settings.BASE_DIR, f"static/skins/{skin}.svg").exists()
        assert re.search(rf"^\.skin-{skin},", css, re.MULTILINE)


def jar_of(home, balance, target=None):
    account = home.accounts.create(name="Ремонт", kind="savings", opening_balance=Decimal(balance))
    if target:
        Goal.objects.create(household=home, name="Ремонт", account=account, target_amount=Decimal(target))
    account = Account.objects.with_balance().get(pk=account.pk)
    add_jars(home, [account])
    return account.jar


@pytest.mark.parametrize("balance, target, percent, fill", [
    ("40594", "100000", 40, 40),
    ("0", "1000", 0, 5),
    ("5000", "1000", 100, 100),
    ("-50", "1000", 0, 5),
    ("300", None, None, 50),
    ("0", None, None, 5),
])
def test_jar_is_filled_by_goal(home, balance, target, percent, fill):
    jar = jar_of(home, balance, target)
    assert (jar["percent"], jar["fill"]) == (percent, fill)


def test_archived_goal_does_not_fill_the_jar(home):
    jar_of(home, "10", "100")
    Goal.objects.update(is_archived=True)
    account = Account.objects.with_balance().get(name="Ремонт")
    add_jars(home, [account])
    assert account.jar["goal"] is None


def test_jars_are_on_page_and_in_transfer(signed_in, home, mono):
    jar_of(home, "40594", "100000")
    page = signed_in.get(reverse("money:accounts")).content.decode()
    assert "jar-card" in page and "40%" in page and "100" in page
    assert "pick-jar" in signed_in.get(reverse("money:transaction_create")).content.decode()


def test_accounts_page_queries_do_not_grow_with_jars(signed_in, home, django_assert_max_num_queries):
    for number in range(12):
        home.accounts.create(name=f"Банка {number}", kind="savings")
    with django_assert_max_num_queries(30):
        signed_in.get(reverse("money:accounts"))


def test_whole_card_opens_actions(signed_in, home, mono):
    jar_of(home, "10")
    html = signed_in.get(reverse("money:accounts")).content.decode()

    assert html.count('class="acc-open"') == 2
    assert f'href="{reverse("money:transactions")}?account={mono.pk}"' in html
    assert 'aria-label="Рахунок Монобанк: дії"' in html
