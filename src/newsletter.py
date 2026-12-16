"""Newsletter sign-up with double opt-in.

These routes are public, so they live on their own REST API
(NewsletterApi in template.yaml), separate from the Cognito-protected
marketplace HTTP API. AWS WAF and API Gateway throttling sit in front of
them. The handler also:

- validates and normalizes the email address,
- always answers subscribe requests with the same generic response, so the
  API does not reveal whether an address is already on the list,
- stores only a SHA-256 hash of the opt-in token, never the token itself,
- expires unconfirmed sign-ups with a DynamoDB TTL,
- waits a cooldown period before re-sending a confirmation email to the
  same address, to limit use of the form to flood someone's inbox.
"""

import base64
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit


MAX_EMAIL_LENGTH = 254
# A valid request is well under 400 bytes. Anything larger is rejected before
# it is decoded or parsed.
MAX_BODY_BYTES = 1024
TOKEN_BYTES = 32
PENDING_TTL = timedelta(hours=48)
RESEND_COOLDOWN = timedelta(minutes=10)
EMAIL_PATTERN = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{20,100}$")
GENERIC_SUBSCRIBE_MESSAGE = "If that address can receive email, a confirmation link is on its way."


def _allowed_origin():
    parts = urlsplit(os.environ.get("NEWSLETTER_SITE_URL", "http://localhost:5500"))
    return f"{parts.scheme}://{parts.netloc}"


def _response(status_code, body):
    # The newsletter REST API uses Lambda proxy integration, so the function
    # itself must return the CORS header. Only the storefront origin is allowed.
    return {
        "statusCode": status_code,
        "headers": {
            "content-type": "application/json",
            "access-control-allow-origin": _allowed_origin(),
            "vary": "Origin",
        },
        "body": json.dumps(body),
    }


def _subscribers_table():
    import boto3

    return boto3.resource("dynamodb").Table(os.environ["NEWSLETTER_TABLE"])


def _ses_client():
    import boto3

    return boto3.client("sesv2")


def _now():
    return datetime.now(timezone.utc)


def _body_too_large(event):
    raw = event.get("body") or ""
    if not isinstance(raw, str):
        return True
    # A base64 body is about 4/3 the size of the bytes it encodes.
    limit = MAX_BODY_BYTES * 4 // 3 + 4 if event.get("isBase64Encoded") else MAX_BODY_BYTES
    return len(raw) > limit


def _request_body(event):
    raw = event.get("body") or ""
    try:
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw, validate=True).decode("utf-8")
        body = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return body if isinstance(body, dict) else None


def normalize_email(value):
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    if len(email) > MAX_EMAIL_LENGTH or not EMAIL_PATTERN.match(email):
        return None
    return email


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _link(action, token):
    site_url = os.environ.get("NEWSLETTER_SITE_URL", "http://localhost:5500").rstrip("/")
    return f"{site_url}/?{urlencode({'newsletter': action, 'token': token})}"


def _send_confirmation(email, token):
    confirm_url = _link("confirm", token)
    unsubscribe_url = _link("unsubscribe", token)
    text = (
        "Someone (hopefully you) asked to receive the BookNook newsletter at this address.\n\n"
        f"Confirm your subscription: {confirm_url}\n\n"
        "If this wasn't you, ignore this email and you won't hear from us again. "
        "The link expires in 48 hours.\n\n"
        f"Changed your mind later? Unsubscribe any time: {unsubscribe_url}\n"
    )
    _ses_client().send_email(
        FromEmailAddress=os.environ["NEWSLETTER_SENDER"],
        Destination={"ToAddresses": [email]},
        Content={
            "Simple": {
                "Subject": {"Data": "Confirm your BookNook newsletter subscription"},
                "Body": {"Text": {"Data": text}},
            }
        },
    )


def _subscribe(event):
    payload = _request_body(event)
    if payload is None:
        return _response(400, {"message": "Request body must be a JSON object"})
    email = normalize_email(payload.get("email"))
    if not email:
        return _response(400, {"message": "Enter a valid email address"})
    if payload.get("consent") is not True:
        return _response(400, {"message": "consent must be true to subscribe"})

    table = _subscribers_table()
    now = _now()
    existing = table.get_item(Key={"email": email}, ConsistentRead=True).get("Item")
    if existing:
        if existing.get("status") == "CONFIRMED":
            return _response(202, {"message": GENERIC_SUBSCRIBE_MESSAGE})
        last_sent = existing.get("lastSentAt")
        if existing.get("status") == "PENDING" and last_sent:
            if now - datetime.fromisoformat(last_sent) < RESEND_COOLDOWN:
                return _response(202, {"message": GENERIC_SUBSCRIBE_MESSAGE})

    token = secrets.token_urlsafe(TOKEN_BYTES)
    table.put_item(
        Item={
            "email": email,
            "tokenHash": hash_token(token),
            "status": "PENDING",
            "source": "storefront",
            "consentAt": now.isoformat(),
            "lastSentAt": now.isoformat(),
            "expiresAt": int((now + PENDING_TTL).timestamp()),
        }
    )
    _send_confirmation(email, token)
    return _response(202, {"message": GENERIC_SUBSCRIBE_MESSAGE})


def _find_by_token(token):
    result = _subscribers_table().query(
        IndexName="TokenHashIndex",
        KeyConditionExpression="tokenHash = :tokenHash",
        ExpressionAttributeValues={":tokenHash": hash_token(token)},
        Limit=1,
    )
    items = result.get("Items", [])
    return items[0] if items else None


def _token_from(event):
    payload = _request_body(event)
    if payload is None:
        return None
    token = payload.get("token")
    if not isinstance(token, str) or not TOKEN_PATTERN.match(token):
        return None
    return token


def _confirm(event):
    token = _token_from(event)
    if not token:
        return _response(400, {"message": "A valid token is required"})
    subscriber = _find_by_token(token)
    now = _now()
    if (
        not subscriber
        or subscriber.get("status") not in {"PENDING", "CONFIRMED"}
        or (subscriber.get("status") == "PENDING" and int(subscriber.get("expiresAt", 0)) < now.timestamp())
    ):
        return _response(404, {"message": "This confirmation link is invalid or has expired"})
    if subscriber["status"] == "CONFIRMED":
        return _response(200, {"status": "CONFIRMED"})
    _subscribers_table().update_item(
        Key={"email": subscriber["email"]},
        UpdateExpression="SET #status = :confirmed, confirmedAt = :now REMOVE expiresAt",
        ConditionExpression="tokenHash = :tokenHash AND #status = :pending",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":confirmed": "CONFIRMED",
            ":pending": "PENDING",
            ":now": now.isoformat(),
            ":tokenHash": subscriber["tokenHash"],
        },
    )
    return _response(200, {"status": "CONFIRMED"})


def _unsubscribe(event):
    token = _token_from(event)
    if not token:
        return _response(400, {"message": "A valid token is required"})
    subscriber = _find_by_token(token)
    if subscriber and subscriber.get("status") != "UNSUBSCRIBED":
        _subscribers_table().update_item(
            Key={"email": subscriber["email"]},
            UpdateExpression="SET #status = :unsubscribed, unsubscribedAt = :now REMOVE expiresAt",
            ConditionExpression="tokenHash = :tokenHash",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":unsubscribed": "UNSUBSCRIBED",
                ":now": _now().isoformat(),
                ":tokenHash": subscriber["tokenHash"],
            },
        )
    # Same answer whether or not the token matched, so the route cannot be
    # used to probe which tokens are valid.
    return _response(200, {"status": "UNSUBSCRIBED"})


ROUTES = {
    "/newsletter/subscriptions": _subscribe,
    "/newsletter/confirm": _confirm,
    "/newsletter/unsubscribe": _unsubscribe,
}


def handler(event, context):
    # Lambda proxy event from the newsletter REST API (payload format 1.0).
    # Both the matched resource and the request path must be an exact route.
    method = event.get("httpMethod")
    resource = event.get("resource")
    path = event.get("path")

    if _body_too_large(event):
        return _response(413, {"message": "Request body is too large"})
    action = ROUTES.get(path)
    if method == "POST" and action and resource == path:
        return action(event)
    return _response(404, {"message": "Route not found"})
