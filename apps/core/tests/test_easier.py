import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.goals.forms import ContributionForm
from apps.goals.models import Goal
from apps.households.services import create_household
from apps.money.forms import last_used_account
from apps.money.models import Account


@pytest.fixture
def signed_in(client, yura):
    client.force_login(yura.user)
    return client


@pytest.fixture
def spend(home, yura):
    def add(account, title="Кава", amount="85", days_ago=0, **fields):
        fields = {"source": "manual", "created_by": yura.user, "member": yura, **fields}
        date = timezone.localdate() - datetime.timedelta(days=days_ago)
        return home.transactions.create(account=account, title=title, amount=Decimal(amount), date=date, **fields)
    return add


def balance(account):
    return Account.objects.with_balance().get(pk=account.pk).balance


def test_new_operation_starts_from_last_used_account(signed_in, home, yura, olya, mono, cash, spend):
    url = reverse("money:transaction_create")
    assert signed_in.get(url).context["form"].initial["account"] == mono

    spend(cash)
    spend(mono, source="monobank")
    spend(mono, created_by=olya.user)
    assert signed_in.get(url).context["form"].initial["account"] == cash
    assert signed_in.get(f"{url}?account={mono.pk}").context["form"]["account"].value() == str(mono.pk)

    goal = Goal.objects.create(household=home, name="Відпустка", target_amount=100)
    assert ContributionForm(goal=goal, membership=yura).initial["source"] == cash.pk

    cash.is_archived = True
    cash.save()
    assert last_used_account(home, yura) is None


def test_transfer_does_not_change_usual_account(home, yura, mono, cash, spend):
    spend(cash)
    spend(mono, type="transfer", to_account=cash)
    assert last_used_account(home, yura) == cash


def test_search_covers_all_months_and_amounts(signed_in, cash, spend):
    spend(cash, title="Netflix", amount="640", days_ago=400)
    spend(cash, title="Повернення", amount="-12.50", days_ago=90)
    url = reverse("money:transactions")

    for text in ("netflix", "640", "640,00"):
        page = signed_in.get(url, {"q": text, "day": 1})
        assert [tx.title for day in page.context["days"] for tx in day["items"]] == ["Netflix"], text
        assert "За весь час: 1 операція" in page.content.decode()
    assert signed_in.get(url, {"q": "12,5"}).context["found"] == 1
    assert signed_in.get(url).context["days"] == []
    for odd in ("NaN", "1e99", "-", "9" * 40, "٣"):
        assert signed_in.get(url, {"q": odd}).status_code == 200


def test_long_search_result_is_cut(signed_in, cash, spend, monkeypatch):
    monkeypatch.setattr("apps.money.views.FOUND_LIMIT", 2)
    for number in range(3):
        spend(cash, amount=str(number + 1), days_ago=number)
    page = signed_in.get(reverse("money:transactions"), {"q": "Кава"})
    assert sum(len(day["items"]) for day in page.context["days"]) == 2
    assert page.context["spent"] == 6
    assert "Показано 2 найновіших" in page.content.decode()


def account_data(account, **fields):
    return {"name": account.name, "kind": account.kind, "currency": account.currency, "owner": "", "skin": "", **fields}


def test_real_balance_corrects_the_account(signed_in, home, cash, spend):
    spend(cash, amount="100")
    url = reverse("money:account_edit", args=[cash.pk])
    form = signed_in.get(url).context["form"]
    shown = form["balance_shown"].value()
    before = balance(cash)

    signed_in.post(url, account_data(cash, balance_shown=shown, balance_now=shown, opening_balance="999"))
    assert balance(cash) == before

    signed_in.post(url, account_data(cash, balance_shown=shown, balance_now="1 200,50"))
    assert balance(cash) == Decimal("1200.50")
    assert home.transactions.count() == 1


def test_operation_that_came_meanwhile_is_kept(signed_in, cash, spend):
    url = reverse("money:account_edit", args=[cash.pk])
    shown = signed_in.get(url).context["form"]["balance_shown"].value()
    spend(cash, amount="30")
    signed_in.post(url, account_data(cash, balance_shown=shown, balance_now="500"))
    assert balance(cash) == Decimal("470")


def test_empty_real_balance_is_an_error(signed_in, cash):
    url = reverse("money:account_edit", args=[cash.pk])
    before = balance(cash)
    html = signed_in.post(url, account_data(cash, balance_shown="5", balance_now="")).content.decode()
    assert "Вкажіть суму, хоча б 0." in html
    assert balance(cash) == before


def test_first_account_leads_to_first_operation(client, user):
    household = create_household(user, "Нова")
    client.force_login(user)
    assert "?then=operation" in client.get(reverse("money:transaction_create")).content.decode()
    url = reverse("money:account_create") + "?then=operation"
    assert "?then=operation" in client.get(url).content.decode()

    data = {"name": "Моно", "kind": "card", "currency": "UAH", "owner": "", "opening_balance": "100"}
    response = client.post(url, data)
    assert "Нова операція" in response.content.decode()
    assert response.context["form"]["account"].value() == household.accounts.get().pk
    assert "closeModal" not in response["HX-Trigger"]


def test_goal_date_cannot_be_past(signed_in, home):
    data = {
        "name": "Море", "target_amount": "100", "mode": "manual", "currency_code": "UAH", "color_slot": "1",
        "deadline": "2020-01-01", "icon": "", "emoji": "", "monthly_amount": "",
    }
    assert "Ця дата вже минула." in signed_in.post(reverse("goals:goal_create"), data).content.decode()

    goal = Goal.objects.create(household=home, name="Стара", target_amount=100, deadline=datetime.date(2020, 1, 1))
    signed_in.post(reverse("goals:goal_edit", args=[goal.pk]), {**data, "name": "Нова назва"})
    goal.refresh_from_db()
    assert goal.name == "Нова назва"
    page = signed_in.get(reverse("core:home")).content.decode()
    assert "Термін минув" in page and "щоб встигнути" not in page


def test_monobank_comes_before_shortcut(signed_in):
    html = signed_in.get(reverse("integrations:connections")).content.decode()
    assert html.index('id="monobank"') < html.index("Створити токен") < html.index('<details class="conn-guide">')
    assert html.count("<details") == html.count("</details>")
    assert html.count("<section") == html.count("</section>")
