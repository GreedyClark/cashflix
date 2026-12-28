import json
import logging
import re
from urllib.parse import urlsplit

import requests
from django.conf import settings
from pywebpush import WebPushException, webpush

log = logging.getLogger(__name__)
GONE = (404, 410)
TIMEOUT = 10
SERVICES = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com")
SERVICE_DOMAINS = (".push.apple.com", ".notify.windows.com")
HOST = re.compile(r"[a-z0-9.-]+")


def is_known_service(endpoint):
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return False
    host = url.hostname or ""
    if url.scheme != "https" or port not in (None, 443) or "@" in url.netloc or not HOST.fullmatch(host):
        return False
    return host in SERVICES or host.endswith(SERVICE_DOMAINS)


def configured():
    return bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY)


def send(subscription, title, body, url="/"):
    if not is_known_service(subscription.endpoint):
        log.warning("Push skipped: unknown service, subscription %s", subscription.pk)
        return False
    payload = json.dumps({"title": title, "body": body, "url": url})
    try:
        webpush(
            subscription_info=subscription.info(),
            data=payload,
            vapid_private_key=settings.VAPID_PRIVATE_KEY,
            vapid_claims={"sub": settings.VAPID_SUBJECT},
            ttl=12 * 3600,
            timeout=TIMEOUT,
        )
    except WebPushException as error:
        status = getattr(error.response, "status_code", None)
        if status in GONE:
            subscription.delete()
        else:
            log.warning("Push failed: %s", error)
        return False
    except (requests.RequestException, ValueError) as error:
        log.warning("Push failed: %s", type(error).__name__)
        return False
    return True


def send_all(user, title, body, url="/"):
    return sum(send(subscription, title, body, url) for subscription in user.push_subscriptions.all())
