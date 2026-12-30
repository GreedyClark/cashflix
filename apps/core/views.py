import hmac

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_not_required
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from .daily import run_daily
from .dashboard import Overview
from .demo import USERS
from .first_steps import COOKIE_AGE, cookie_name, first_steps
from .insights import Insights
from .params import parse_id

TOP_CATEGORIES = 6


def home(request):
    household = request.household
    member = household.memberships.active().filter(pk=parse_id(request.GET.get("member"))).first()
    overview = Overview(household, member=member)

    spending = overview.spending()
    half_year = overview.half_year()
    categories = overview.categories()
    # one hidden row would take as much room as the button that hides it
    top = TOP_CATEGORIES if len(categories) > TOP_CATEGORIES + 1 else len(categories)
    more = categories[top:]
    context = {
        "member": member,
        "members": household.memberships.active().select_related("user"),
        "today": overview.today,
        "period": overview.period,
        "day": overview.day,
        "days_in_month": overview.days_in_month,
        "kpis": overview.kpis(),
        "spending": spending,
        "half_year": half_year,
        "categories": categories[:top],
        "more_categories": more,
        "more_total": sum(item["amount"] for item in more),
        "limits": overview.limits(),
        "pace": overview.pace(),
        "recent": overview.recent(),
        "accounts": overview.accounts,
        "goals": overview.goals(),
        "upcoming": overview.upcoming(),
        "insights": Insights(overview).all(),
        "chart_data": overview.chart_data(spending, half_year, categories),
    }
    steps = [] if cookie_name(household) in request.COOKIES else first_steps(household)
    context["first_steps"] = steps
    required = [step for step in steps if not step.is_optional]
    context["first_steps_total"] = len(required)
    context["first_steps_done"] = sum(step.done for step in required)
    template = "core/_overview.html" if request.headers.get("HX-Request") else "core/home.html"
    return render(request, template, context)


@require_POST
def hide_first_steps(request):
    response = redirect("core:home")
    response.set_cookie(
        cookie_name(request.household), "hidden", max_age=COOKIE_AGE, httponly=True, samesite="Lax",
        secure=settings.SESSION_COOKIE_SECURE,
    )
    return response


@login_not_required
@require_POST
def demo_login(request):
    if not settings.DEBUG:
        raise Http404
    user = get_user_model().objects.filter(email=USERS[0][0]).first()
    if user is None:
        messages.error(request, _("Демо ще немає. Запустіть python manage.py seed_demo."))
        return redirect("account_login")
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return redirect("core:home")


@login_not_required
def health(request):
    return HttpResponse("ok", content_type="text/plain")


@login_not_required
def daily_task(request, secret):
    expected = settings.CRON_SECRET
    if not expected or not hmac.compare_digest(secret.encode(), expected.encode()):
        raise Http404
    return HttpResponse("\n".join(run_daily()), content_type="text/plain")
