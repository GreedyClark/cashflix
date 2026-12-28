from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from .models import AccountValuation, ExchangeRate, Transaction
from .rates import RateNotFound, convert_rate, latest_rate

ZERO = Decimal("0")
CENT = Decimal("0.01")
KIND_ORDER = ["card", "cash", "savings", "investment"]


@dataclass
class Investment:
    invested: Decimal
    value: Decimal
    payouts: Decimal
    valued_on: object = None
    accrued: Decimal = ZERO
    expected: Decimal = None
    monthly: Decimal = None
    days_left: int = None

    @property
    def profit(self):
        return self.value - self.invested

    @property
    def percent(self):
        return round(self.profit / self.invested * 100, 1) if self.invested else None


class Movements:
    def __init__(self, accounts):
        self.by_account = {account.pk: [] for account in accounts}
        self.valuations = {}
        if not self.by_account:
            return
        rows = Transaction.objects.filter(Q(account__in=self.by_account) | Q(to_account__in=self.by_account))
        for tx in rows.order_by("date").only("type", "account", "to_account", "amount", "to_amount", "date", "created_at"):
            for pk in {tx.account_id, tx.to_account_id} & set(self.by_account):
                self.by_account[pk].append(tx)
        for valuation in AccountValuation.objects.filter(account__in=self.by_account).order_by("date"):
            self.valuations[valuation.account_id] = valuation

    def transfers(self, account):
        moved = []
        for tx in self.by_account[account.pk]:
            if tx.is_transfer:
                moved.append((tx.date, tx.to_amount if tx.to_account_id == account.pk else -tx.amount))
        return moved

    def payouts(self, account):
        return sum((tx.amount for tx in self.by_account[account.pk] if tx.type == Transaction.Type.INCOME), ZERO)

    def moved_since(self, account, valuation):
        result = ZERO
        for tx in self.by_account[account.pk]:
            if (tx.date, tx.created_at) <= (valuation.date, valuation.created_at):
                continue
            if tx.to_account_id == account.pk:
                result += tx.to_amount
            else:
                result += tx.amount if tx.type == Transaction.Type.INCOME else -tx.amount
        return result


def interest(account, rows, until):
    if account.ends_on:
        until = min(until, account.ends_on)
    rate = account.annual_rate / 100
    result = ZERO
    for since, amount in rows:
        days = (until - since).days
        if days <= 0:
            continue
        if account.payout == account.Payout.CAPITALIZE:
            growth = (1 + float(rate) / 12) ** (days / (365 / 12)) - 1
            result += amount * Decimal(str(growth))
        else:
            result += amount * rate * days / 365
    return result.quantize(CENT)


def investment_for(account, today=None, movements=None):
    movements = movements or Movements([account])
    payouts = movements.payouts(account)
    transfers = movements.transfers(account)
    invested = account.opening_balance + sum((amount for _date, amount in transfers), ZERO)
    if account.is_fixed_income and account.annual_rate:
        start = account.starts_on or account.created_at.date()
        rows = [(start, account.opening_balance)] + [(max(start, date), amount) for date, amount in transfers]
        return fixed_investment(account, invested, payouts, rows, today or timezone.localdate())
    valuation = movements.valuations.get(account.pk)
    return Investment(
        invested=invested,
        value=valuation.value + movements.moved_since(account, valuation) if valuation else account.balance,
        payouts=payouts,
        valued_on=valuation.date if valuation else None,
    )


def fixed_investment(account, invested, payouts, rows, today):
    accrued = interest(account, rows, today)
    paid_monthly = account.payout == account.Payout.MONTHLY
    investment = Investment(
        invested=invested,
        value=invested if paid_monthly else invested + accrued,
        payouts=payouts,
        accrued=accrued,
    )
    if paid_monthly:
        investment.monthly = (invested * account.annual_rate / 100 / 12).quantize(CENT)
    if account.ends_on:
        investment.days_left = max(0, (account.ends_on - today).days)
        if not paid_monthly:
            investment.expected = invested + interest(account, rows, account.ends_on)
    return investment


def month_flows(household, start, end):
    received, spent = defaultdict(Decimal), defaultdict(Decimal)
    period = household.transactions.filter(date__range=(start, end)).order_by()
    for row in period.values("account", "type").annotate(total=Sum("amount")):
        target = received if row["type"] == Transaction.Type.INCOME else spent
        target[row["account"]] += row["total"]
    for row in period.filter(to_account__isnull=False).values("to_account").annotate(total=Sum("to_amount")):
        received[row["to_account"]] += row["total"]
    return received, spent


def load_accounts(household, today, archived=False):
    accounts = household.accounts.filter(is_archived=archived).with_balance().select_related("owner__user")
    accounts = sorted(accounts, key=lambda account: KIND_ORDER.index(account.kind))
    movements = Movements([account for account in accounts if account.is_investment])
    rates = {currency: rate_or_none(currency, household.base_currency, today) for currency in {a.currency for a in accounts}}
    for account in accounts:
        account.investment = investment_for(account, today, movements) if account.is_investment else None
        account.value = account.investment.value if account.investment else account.balance
        account.rate = rates[account.currency]
        account.converted = None if account.rate is None else (account.value * account.rate).quantize(CENT)
    return accounts


def rate_or_none(currency, base_currency, today):
    try:
        return convert_rate(currency, base_currency, today)
    except RateNotFound:
        return None


def rate_changes(today, currencies=("USD", "EUR")):
    rows = []
    for currency in currencies:
        latest = ExchangeRate.objects.filter(currency=currency, date__lte=today).first()
        if not latest:
            continue
        before = latest_rate(currency, latest.date - timedelta(days=1))
        rows.append({
            "currency": currency,
            "rate": latest.rate,
            "date": latest.date,
            "change": latest.rate - before if before else None,
        })
    return rows
