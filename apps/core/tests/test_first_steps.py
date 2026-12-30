from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.budgets.models import Limit
from apps.core.first_steps import first_steps
from apps.households.services import create_household, create_invitation
from apps.integrations.models import ShortcutToken


@pytest.fixture
def newcomer(client, user):
    household = create_household(user, "Нова")
    client.force_login(user)
    return household


def done(household):
    return [step.done for step in first_steps(household)]


def test_steps_are_ticked_one_by_one(client, newcomer, user, django_user_model):
    assert done(newcomer) == [False] * 5
    page = client.get(reverse("core:home")).content.decode()
    assert "Перші кроки" in page and "Зроблено 0 з 4" in page and "за бажанням" in page

    account = newcomer.accounts.create(name="Готівка", kind="cash")
    assert done(newcomer) == [True, False, False, False, False]
    food = newcomer.categories.filter(kind="expense").first()
    newcomer.transactions.create(account=account, category=food, amount=Decimal("85"), title="Кава", date=timezone.localdate())
    assert done(newcomer) == [True, True, False, False, False]
    Limit.objects.create(household=newcomer, category=food, amount=Decimal("100"))
    create_invitation(newcomer, user)
    assert done(newcomer) == [True, True, True, False, False]
    newcomer.memberships.create(user=django_user_model.objects.create_user(email="second@example.com", password="x"))

    assert first_steps(newcomer) == []
    assert "Перші кроки" not in client.get(reverse("core:home")).content.decode()


def test_connection_is_ticked_after_first_payment(newcomer):
    token, _raw = ShortcutToken.issue(newcomer.memberships.get())
    assert not done(newcomer)[-1]
    token.last_used_at = timezone.now()
    token.save()
    assert done(newcomer)[-1]


def test_links_open(client, newcomer):
    for step in first_steps(newcomer):
        assert client.get(step.url).status_code == 200


def test_hidden_by_button_for_this_family_only(client, newcomer):
    assert client.get(reverse("core:hide_first_steps")).status_code == 405
    page = client.post(reverse("core:hide_first_steps"), follow=True).content.decode()
    assert "Перші кроки" not in page
    assert client.cookies[f"first_steps_{newcomer.pk}"]["httponly"]
    assert len(client.cookies) >= 1 and first_steps(newcomer)
