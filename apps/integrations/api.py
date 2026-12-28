import json
import logging
from ipaddress import ip_address

from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.db import transaction as db_transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.money.ingest import ingest
from apps.money.models import Transaction
from apps.money.rates import RateNotFound, convert_amount
from apps.recurring.models import PaymentMatch

from . import wallet
from .models import MonobankAccount, MonobankConnection, ShortcutAttempt, ShortcutToken
from .parsing import BadPayload, parse_amount, parse_moment
from .sync import minor, process_item, reconcile

log = logging.getLogger(__name__)

MAX_WRONG_TOKENS = 30
WRONG_TOKENS_WINDOW = 10 * 60

MESSAGES = {
    "amount": "Не вдалося прочитати суму.",
    "time": "Не вдалося прочитати час операції.",
    "account": "У сім'ї немає рахунку для цієї картки.",
    "rate": "Немає курсу валюти на цю дату.",
}


def error(code, status=400):
    return JsonResponse({"status": "error", "error": code, "message": MESSAGES.get(code, code)}, status=status)


def read_token(request, payload):
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return str(payload.get("token", "")).strip()


def wrong_tokens_key(request):
    # Cloudflare in front of Render sets this header itself; X-Forwarded-For can be forged
    address = request.headers.get("CF-Connecting-IP", "")
    try:
        return f"wrong_tokens_{ip_address(address)}"
    except ValueError:
        return None


@csrf_exempt
@login_not_required
@require_POST
def shortcut(request):
    key = wrong_tokens_key(request)
    if key and cache.get(key, 0) >= MAX_WRONG_TOKENS:
        return JsonResponse({"status": "error", "error": "limit", "message": "Забагато спроб. Спробуйте пізніше."}, status=429)
    try:
        payload = json.loads(request.body or b"{}")
    except ValueError:
        payload = request.POST.dict()
    if not isinstance(payload, dict):
        return error("payload")

    token = ShortcutToken.objects.find(read_token(request, payload))
    if token is None:
        log.info("Shortcut: wrong token")
        if key:
            cache.add(key, 0, WRONG_TOKENS_WINDOW)
            cache.incr(key)
        return JsonResponse({"status": "error", "error": "token", "message": "Невірний токен."}, status=401)
    try:
        response = process(token, payload)
    except Exception:
        log.exception("Shortcut failed")
        ShortcutAttempt.record(token.membership, payload, 500, "error", "Помилка на сервері")
        raise
    data = json.loads(response.content)
    ShortcutAttempt.record(token.membership, payload, response.status_code, data.get("status", ""), data.get("message", ""))
    log.info("Shortcut: %s %s %s", token.prefix, response.status_code, data.get("status"))
    return response


def process(token, payload):
    membership = token.membership
    household = membership.household

    try:
        amount = parse_amount(payload.get("amount"))
        moment = parse_moment(payload.get("time"))
    except BadPayload as problem:
        return error(str(problem))

    paid_in = wallet.currency_of(payload.get("amount"))
    with db_transaction.atomic():
        account, note = wallet.resolve(
            household, membership, token, payload.get("card"), paid_in or household.base_currency, amount, moment
        )
    if note == wallet.SKIPPED:
        return JsonResponse({"status": "skipped", "message": "Ця картка не записується: операції приходять з Monobank."})
    if account is None:
        return error("account")
    if MonobankAccount.objects.filter(account=account).exists():
        return JsonResponse({
            "status": "skipped",
            "message": f"{account.name} підключено до Monobank, операція прийде звідти.",
        })

    kind = Transaction.Type.INCOME if str(payload.get("type", "")).lower() in ("income", "дохід") else Transaction.Type.EXPENSE
    title = str(payload.get("merchant") or payload.get("title") or "").strip() or "Apple Pay"
    original = f"{amount} {paid_in}" if paid_in and paid_in != account.currency else ""
    try:
        if original:
            amount = convert_amount(amount, paid_in, account.currency, timezone.localdate(moment))
        tx, status = ingest(
            household,
            account=account,
            amount=amount,
            title=title,
            source=Transaction.Source.SHORTCUT,
            occurred_at=moment,
            external_id=str(payload.get("id") or "")[:64],
            member=membership,
            kind=kind,
            note=f"{original} за курсом НБУ" if original else "",
            needs_review=bool(original),
        )
    except RateNotFound:
        return error("rate")
    token.touch()

    return JsonResponse({
        "status": status,
        "id": tx.pk,
        "title": tx.title,
        "amount": str(tx.amount),
        "currency": tx.currency,
        "account": tx.account.name,
        "category": tx.category.name if tx.category else "",
        "review": tx.needs_review,
        "message": (f"Створено рахунок «{account.name}». " if note == wallet.CREATED else "") + summary(tx, status, original),
    }, status=201 if status == "created" else 200)


def summary(tx, status, original=""):
    if status == "duplicate":
        return f"Вже записано: {tx.title}"
    category = tx.category.name if tx.category else ""
    text = f"{tx.title} · {tx.amount} {tx.currency} · {category}"
    if original:
        text += f" ({original} за курсом НБУ, перевірте суму)"
    elif tx.needs_review:
        text += " (перевірте категорію)"
    if tx.duplicate_of_id:
        text += " · можливий дубль"
    match = PaymentMatch.objects.filter(transaction=tx).select_related("payment").first()
    if match:
        text += f" · закрито платіж «{match.payment.title}»" if match.is_confirmed else f" · це платіж «{match.payment.title}»? Підтвердьте на сайті"
    return text


@csrf_exempt
@login_not_required
def monobank_webhook(request, secret):
    if not secret.isprintable():
        return JsonResponse({"status": "unknown"}, status=404)
    connection = (
        MonobankConnection.objects.filter(webhook_secret=secret, membership__left_at__isnull=True)
        .exclude(webhook_secret="")
        .first()
    )
    if connection is None:
        return JsonResponse({"status": "unknown"}, status=404)
    if request.method != "POST":
        return JsonResponse({"status": "ok"})
    try:
        payload = json.loads(request.body or b"{}")
        data = payload["data"]
        item = data["statementItem"]
        mono_id = str(data["account"])
        valid = isinstance(item["id"], str) and isinstance(item["time"], int) and isinstance(item["amount"], int)
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"status": "ignored"})
    if not valid or abs(item["amount"]) >= 10**9:
        return JsonResponse({"status": "ignored"})
    mono_account = connection.accounts.filter(mono_id=mono_id, account__isnull=False).select_related(
        "account__household", "connection__membership"
    ).first()
    if mono_account is None:
        return JsonResponse({"status": "ignored"})
    try:
        with db_transaction.atomic():
            status = process_item(mono_account, item)
            if item.get("balance") is not None:
                mono_account.balance = mono_account.own_money(minor(item["balance"]))
                mono_account.save(update_fields=["balance"])
                reconcile(mono_account, mono_account.balance)
    except RateNotFound:
        return JsonResponse({"status": "error"})
    return JsonResponse({"status": status})
