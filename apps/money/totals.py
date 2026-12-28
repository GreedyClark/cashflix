from decimal import Decimal

from django.db.models import Sum


def by_day(queryset):
    return dict(queryset.order_by().values("budget_date").annotate(total=Sum("amount_base")).values_list("budget_date", "total"))


def sum_between(amounts, start, end):
    return sum((amount for day, amount in amounts.items() if start <= day <= end), Decimal("0"))
