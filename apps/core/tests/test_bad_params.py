import pytest
from django.urls import reverse
from django.utils import timezone

MONTHS = ["0001-01", "9999-12", "abc", "%00", "2026-13"]
IDS = ["abc", "%00", "²", "-1", "9" * 40]


@pytest.mark.parametrize("url", [
    *[f"/?member={value}" for value in IDS],
    *[f"/operations/?month={value}" for value in MONTHS],
    *[f"/operations/export/?month={value}" for value in MONTHS],
    *[f"/budget/?month={value}" for value in MONTHS],
    *[f"/budget/hints/?category={value}" for value in IDS],
    *[f"/budget/hints/?category=1&member={value}" for value in IDS],
    *[f"/budget/percent/?percent=10&member={value}" for value in IDS],
    *[f"/budget/percent/?percent=10&category={value}" for value in IDS],
    *[f"/budget/percent/?percent={value}" for value in ("NaN", "sNaN", "Infinity", "-5", "abc")],
])
def test_bad_parameters_do_not_break_pages(auth_client, url):
    assert auth_client.get(url).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("url", ["/join/%00/", "/join/я/", "/tasks/daily/я/", "/tasks/daily/%00/", "/api/monobank/%00/"])
def test_bad_links_are_not_found(client, settings, url):
    settings.CRON_SECRET = "secret"

    assert client.get(url).status_code == 404


def test_far_month_falls_back_to_current(auth_client):
    response = auth_client.get(reverse("money:transactions"), {"month": "9999-12"})

    assert response.context["month"] == timezone.localdate().replace(day=1)


def test_normal_month_still_opens(auth_client):
    assert auth_client.get(reverse("money:transactions"), {"month": "2026-03"}).context["month"].month == 3
    assert auth_client.get(reverse("budgets:budget"), {"month": "2026-03"}).context["period"].start.month == 3
