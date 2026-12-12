from __future__ import annotations

from typing import Any

from personal_accounts import account_profile
from notifications.channels.email import send_email_notification
from notifications.channels.push import fetch_push_tokens, send_push_notification
from notifications.subscriptions import get_subscription, list_subscriptions


def send_notification(notification_type: str, title: str, message: str) -> dict[str, Any]:
    subscriptions = list_subscriptions(notification_type)
    results: dict[str, Any] = {
        "notification_type": notification_type,
        "sent": {"push": 0, "email": 0},
        "errors": [],
    }

    for subscription in subscriptions:
        user_email = subscription["user_email"]
        channels = {channel.lower() for channel in subscription.get("notification_channels", [])}
        if "push" in channels:
            tokens = fetch_push_tokens(user_email)
            if tokens:
                push_result = send_push_notification(title, message, tokens)
                results["sent"]["push"] += push_result.get("success", 0)
                errors = push_result.get("errors") or []
                results["errors"].extend([f"push:{user_email}:{err}" for err in errors])
        if "email" in channels:
            email_result = _send_account_email(user_email, title, message)
            results["sent"]["email"] += email_result.get("sent", 0)
            errors = email_result.get("errors") or []
            results["errors"].extend([f"email:{user_email}:{err}" for err in errors])

    return results


def send_notification_to_user(
    *,
    notification_type: str,
    user_email: str,
    title: str,
    message: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    subscription = get_subscription(user_email, notification_type)
    results: dict[str, Any] = {
        "notification_type": notification_type,
        "user_email": user_email,
        "sent": {"push": 0, "email": 0},
        "errors": [],
    }
    if not subscription:
        return results

    channels = {channel.lower() for channel in subscription.get("notification_channels", [])}
    if "push" in channels:
        tokens = fetch_push_tokens(user_email)
        if tokens:
            push_result = send_push_notification(title, message, tokens, data=data)
            results["sent"]["push"] += push_result.get("success", 0)
            errors = push_result.get("errors") or []
            results["errors"].extend([f"push:{user_email}:{err}" for err in errors])

    if "email" in channels:
        email_result = _send_account_email(user_email, title, message)
        results["sent"]["email"] += email_result.get("sent", 0)
        errors = email_result.get("errors") or []
        results["errors"].extend([f"email:{user_email}:{err}" for err in errors])

    return results


def _send_account_email(account_id, title, message):
    email = account_profile(account_id)["profile_email"]
    if not email:
        return {"sent": 0, "errors": ["Account has no verified email"]}
    return send_email_notification(email, title, message)
