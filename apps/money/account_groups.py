from dataclasses import dataclass, field

from django.utils.translation import gettext as _

from apps.goals.jars import add_jars

from .models import Account, Transaction

EVERYDAY = (Account.Kind.CARD, Account.Kind.CASH)
RECENT_OPERATIONS = 40
QUICK = 3
FEW = 5


@dataclass
class Group:
    title: str
    items: list = field(default_factory=list)
    percent: int = 0

    @property
    def total(self):
        return sum(account.converted for account in self.items if account.converted is not None)


def group_accounts(accounts, membership, get=lambda item: item):
    """Cards and cash by person, own first; savings and investments apart."""
    people = {}
    for item in accounts:
        account = get(item)
        if account.kind in EVERYDAY:
            people.setdefault(account.owner_id, []).append(item)
    alone = membership.household.memberships.active().count() == 1
    groups = []
    if alone:
        groups.append(Group(_("Картки й готівка"), [item for items in people.values() for item in items]))
    else:
        others = sorted((key for key in people if key not in (membership.pk, None)), key=lambda key: get(people[key][0]).owner.user.name)
        groups.append(Group(_("Мої"), people.get(membership.pk, [])))
        groups.append(Group(_("Спільні"), people.get(None, [])))
        groups += [Group(get(people[key][0]).owner.user.name, people[key]) for key in others]
    groups.append(Group(_("Заощадження"), [item for item in accounts if get(item).kind == Account.Kind.SAVINGS]))
    groups.append(Group(_("Інвестиції"), [item for item in accounts if get(item).kind == Account.Kind.INVESTMENT]))
    return [group for group in groups if group.items]


def recent_accounts(household, membership, name):
    """Accounts the person used last, in that order."""
    operations = household.transactions.filter(member=membership)
    if name == "to_account":
        operations = operations.filter(type=Transaction.Type.TRANSFER)
    used = operations.order_by("-created_at").values_list(f"{name}_id", flat=True)[:RECENT_OPERATIONS]
    return list(dict.fromkeys(used))[:QUICK]


def account_picker(bound_field, household, membership, quick):
    """Accounts of a form field as cards and jars; a long list opens with the quick ones."""
    accounts = list(bound_field.field.queryset.with_balance().select_related("owner__user"))
    add_jars(household, accounts)
    selected = str(bound_field.value() or "")
    options = [{"object": account, "checked": str(account.pk) == selected} for account in accounts]
    is_long = len(options) > FEW
    if is_long:
        available = [account.pk for account in accounts]
        mine = [account.pk for account in accounts if account.owner_id == membership.pk]
        shown = [pk for pk in dict.fromkeys([*quick, *mine, *available]) if pk in available][:QUICK]
        for option in options:
            option["quick"] = option["object"].pk in shown
    groups = group_accounts(options, membership, get=lambda option: option["object"])
    return {"groups": groups, "is_long": is_long, "count": len(options)}
