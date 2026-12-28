from django.urls import reverse


def test_operation_row_is_a_list_item_with_a_button(client, home, yura, mono, food):
    home.transactions.create(account=mono, category=food, amount=100, title="Сільпо")
    client.force_login(yura.user)

    for name in ("core:home", "money:transactions"):
        html = client.get(reverse(name)).content.decode()
        assert '<button class="tx-open" type="button">Сільпо</button>' in html
        assert 'role="button"' not in html
