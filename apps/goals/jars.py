from apps.money.models import Account

EMPTY, NO_GOAL = 5, 50


def add_jars(household, accounts):
    """Savings are drawn as jars: how full a jar is shows the way to the goal of the account."""
    savings = [account for account in accounts if account.kind == Account.Kind.SAVINGS]
    if not savings:
        return
    goals = {}
    for goal in household.goals.filter(is_archived=False, account__in=savings).order_by("-created_at"):
        goals[goal.account_id] = goal
    for account in savings:
        saved = getattr(account, "value", account.balance)
        goal = goals.get(account.pk)
        percent = max(0, goal.progress(saved)) if goal else None
        fill = percent if goal else NO_GOAL if saved > 0 else 0
        account.jar = {"goal": goal, "percent": percent, "fill": max(EMPTY, min(100, fill))}
