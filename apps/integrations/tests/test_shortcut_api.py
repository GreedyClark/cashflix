import json
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.integrations.api import MAX_WRONG_TOKENS
from apps.integrations.models import ShortcutToken
from apps.integrations.parsing import BadPayload, parse_amount
from apps.households.services import remove_member
from apps.money.models import Account


@pytest.fixture
def raw_token(yura):
    _token, raw = ShortcutToken.issue(yura)
    return raw


def post(client, token, **payload):
    return client.post(
        reverse("integrations:shortcut_api"), json.dumps(payload), content_type="application/json",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.parametrize("value, expected", [
    ("486", "486.00"), ("₴486,50", "486.50"), ("1 234,56 ₴", "1234.56"), ("$1,234.56", "1234.56"),
    ("-99.9", "99.90"), (120, "120.00"),
])
def test_parse_amount(value, expected):
    assert parse_amount(value) == Decimal(expected)


def test_parse_amount_rejects_garbage():
    with pytest.raises(BadPayload):
        parse_amount("абв")


def test_creates_categorized_expense(client, home, yura, mono, raw_token):
    response = post(client, raw_token, amount="₴486,00", merchant="SILPO 1234", card="Monobank Black", id="r1")

    assert response.status_code == 201
    data = response.json()
    assert (data["status"], data["category"], data["review"]) == ("created", "Продукти", False)
    tx = home.transactions.get()
    assert (tx.amount, tx.account, tx.member, tx.source, tx.external_id) == (Decimal("486.00"), mono, yura, "shortcut", "r1")
    assert tx.occurred_at is not None


def test_repeat_request_is_duplicate(client, home, raw_token, mono):
    post(client, raw_token, amount="50", merchant="АТБ", id="same")
    response = post(client, raw_token, amount="50", merchant="АТБ", id="same")

    assert response.json()["status"] == "duplicate"
    assert home.transactions.count() == 1


def test_card_name_picks_account(client, home, raw_token, mono, cash):
    post(client, raw_token, amount="20", merchant="Кіоск", card="Готівка")

    assert home.transactions.get().account == cash


def test_default_account_from_settings(client, home, yura, raw_token, mono, cash):
    token = ShortcutToken.objects.get(membership=yura)
    token.account = cash
    token.save()

    post(client, raw_token, amount="20", merchant="Кіоск")

    assert home.transactions.get().account == cash


def test_bad_token_and_bad_amount(client, raw_token, mono):
    assert post(client, "nope", amount="10", merchant="x").status_code == 401
    response = post(client, raw_token, amount="", merchant="x")
    assert (response.status_code, response.json()["error"]) == (400, "amount")


def test_token_in_body_also_works(client, home, raw_token, mono):
    response = client.post(
        reverse("integrations:shortcut_api"), json.dumps({"token": raw_token, "amount": "10", "merchant": "x"}),
        content_type="application/json",
    )
    assert response.status_code == 201


def test_left_member_token_stops_working(client, home, olya, mono):
    _token, raw = ShortcutToken.issue(olya)
    remove_member(olya)

    assert post(client, raw, amount="10", merchant="x").status_code == 401


def test_connections_page_issue_and_revoke(client, yura):
    client.force_login(yura.user)

    response = client.post(reverse("integrations:token_issue"), follow=True)
    raw = response.context["raw_token"]
    assert raw.startswith("cf_")
    assert ShortcutToken.objects.find(raw).membership == yura
    assert client.get(reverse("integrations:connections")).context["raw_token"] is None

    client.post(reverse("integrations:token_revoke"))
    assert not ShortcutToken.objects.exists()


def test_new_token_replaces_old(client, yura, raw_token):
    _token, fresh = ShortcutToken.issue(yura)

    assert ShortcutToken.objects.find(raw_token) is None
    assert ShortcutToken.objects.find(fresh) is not None


@pytest.mark.parametrize("value", ["23 жовт. 2026 р. о 03:26", "2001-01-01T10:00:00", "nonsense"])
def test_unreadable_or_far_time_falls_back_to_now(client, home, raw_token, mono, value):
    response = post(client, raw_token, amount="10", merchant="x", time=value)

    assert response.status_code == 201
    tx = home.transactions.get()
    assert abs((tx.occurred_at - timezone.now()).total_seconds()) < 60


def test_huge_amount_is_rejected(client, raw_token, mono):
    response = post(client, raw_token, amount="99999999999", merchant="x")

    assert response.json()["error"] == "amount"


def test_attempts_are_logged_and_shown(client, home, yura, mono, raw_token):
    post(client, raw_token, amount="абв", merchant="Magazin", card="Монобанк")
    post(client, raw_token, amount="85", merchant="Кава", card="Монобанк")
    client.force_login(yura.user)

    page = client.get(reverse("integrations:connections")).content.decode()

    attempts = list(yura.shortcut_attempts.all())
    assert [a.result for a in attempts] == ["created", "error"]
    assert attempts[1].message == "Не вдалося прочитати суму."
    assert "Останні запити з iPhone" in page and "Magazin" in page


def test_attempts_keep_only_recent(client, yura, mono, raw_token):
    for number in range(35):
        post(client, raw_token, amount=str(number + 1), merchant="x", card="Монобанк", id=f"r{number}")
    assert yura.shortcut_attempts.count() == 30


@pytest.mark.parametrize("raw, currency, expected", [("$20.00", "UAH", "826.40"), ("826,40 ₴", "USD", "20.00"), ("USD 20", "UAH", "826.40")])
def test_foreign_amount_is_converted_and_marked(client, home, mono, raw_token, usd_rate, raw, currency, expected):
    mono.currency = currency
    mono.save()

    response = post(client, raw_token, amount=raw, merchant="АТБ", card="Монобанк")

    tx = home.transactions.get()
    assert (tx.amount, tx.currency) == (Decimal(expected), currency)
    assert tx.needs_review and response.json()["review"]
    assert "20.00 USD" in tx.note or "826.40 UAH" in tx.note
    assert "перевірте суму" in response.json()["message"]


@pytest.mark.parametrize("raw", ["20", "20 ₴", "UAH 20", "20 грн"])
def test_own_currency_is_not_converted(client, home, mono, raw_token, usd_rate, raw):
    post(client, raw_token, amount=raw, merchant="АТБ", card="Монобанк")

    tx = home.transactions.get()
    assert (tx.amount, tx.note, tx.needs_review) == (Decimal("20.00"), "", False)


def test_amount_without_symbol_uses_account_currency(client, home, usd_account, raw_token, usd_rate):
    post(client, raw_token, amount="20", merchant="АТБ", card="Доларовий")

    assert home.transactions.get().amount == Decimal("20.00")


def test_foreign_amount_without_rate_is_not_saved(client, home, mono, raw_token):
    response = post(client, raw_token, amount="$20.00", merchant="АТБ", card="Монобанк")

    assert (response.status_code, response.json()["error"]) == (400, "rate")
    assert not home.transactions.exists()


def knock(client, token, ip):
    headers = {"Authorization": f"Bearer {token}"}
    if ip:
        headers["CF-Connecting-IP"] = ip
    return client.post(
        reverse("integrations:shortcut_api"), json.dumps({"amount": "20", "merchant": "АТБ"}),
        content_type="application/json", headers=headers,
    ).status_code


def test_wrong_tokens_from_one_address_are_limited(client, home, mono, raw_token):
    codes = [knock(client, "wrong", "203.0.113.5") for _attempt in range(MAX_WRONG_TOKENS + 2)]

    assert codes == [401] * MAX_WRONG_TOKENS + [429] * 2
    assert knock(client, raw_token, "203.0.113.6") == 201


def test_right_token_is_not_counted(client, home, mono, raw_token):
    assert 429 not in [knock(client, raw_token, "203.0.113.5") for _attempt in range(MAX_WRONG_TOKENS + 2)]


def test_requests_without_known_address_are_not_blocked(client, home, mono, raw_token):
    for _attempt in range(MAX_WRONG_TOKENS + 2):
        knock(client, "wrong", None)

    assert knock(client, raw_token, None) == 201
