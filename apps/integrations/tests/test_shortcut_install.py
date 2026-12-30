import pytest
from django.urls import reverse

LINK = "https://www.icloud.com/shortcuts/abc123"


@pytest.fixture
def page(client, yura, settings):
    client.force_login(yura.user)

    def open_with(link):
        settings.SHORTCUT_URL = link
        return client.get(reverse("integrations:connections")).content.decode()

    return open_with


def test_button_appears_with_link(page):
    html = page(LINK)
    assert f'href="{LINK}"' in html and "Встановити шорткат" in html
    assert "Налаштувати вручну" in html and "Отримати вміст URL" in html


@pytest.mark.parametrize("link", ["", "javascript:alert(1)", "https://example.com/shortcuts/1", "http://www.icloud.com/shortcuts/1"])
def test_only_icloud_links_are_shown(page, link):
    html = page(link)
    assert "Встановити шорткат" not in html and "Налаштувати вручну" not in html
    assert "Отримати вміст URL" in html
