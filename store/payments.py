import base64
import hashlib
import hmac
import json
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.db.models import Q

from .models import Credential

RAZORPAY_API_URL = "https://api.razorpay.com/v1/orders"


class PaymentConfigurationError(Exception):
    """Raised when payment gateway credentials are missing or ambiguous."""


class PaymentProviderError(Exception):
    def __init__(self, reason, code="provider_error"):
        super().__init__(reason)
        self.code = str(code or "provider_error")[:100]
        self.reason = str(reason or "Payment provider request failed.")[:1000]


def get_razorpay_credentials(require_webhook_secret=False):
    credentials = Credential.objects.filter(
        Q(service__iexact="payment") | Q(service__iexact="razorpay"),
    ).filter(
        Q(credential_type__iexact="key_id")
        | Q(credential_type__iexact="key_secret")
        | Q(credential_type__iexact="webhook_secret")
    ).order_by("service", "account", "credential_type", "pk")
    by_account = {}
    for credential in credentials:
        by_account.setdefault((credential.service.casefold(), credential.account), {})[
            credential.credential_type.casefold()
        ] = credential.plain_value

    candidates = []
    for (service, account), values in by_account.items():
        if values.get("key_id") and values.get("key_secret"):
            candidates.append((service, account, values))
    if not candidates:
        raise PaymentConfigurationError(
            "Razorpay credentials are missing or could not be decrypted. Store key_id and key_secret under the payment service."
        )

    candidates.sort(key=lambda item: (item[1] != "", item[0] != "payment", item[1]))
    if len(candidates) > 1 and candidates[0][1] != "":
        raise PaymentConfigurationError(
            "Multiple Razorpay credential accounts are configured; leave the active account field blank or remove ambiguity."
        )
    selected = candidates[0]
    values = selected[2]
    if require_webhook_secret and not values.get("webhook_secret"):
        raise PaymentConfigurationError(
            "Razorpay webhook_secret is not configured under the payment service."
        )
    return {
        "key_id": values["key_id"],
        "key_secret": values["key_secret"],
        "webhook_secret": values.get("webhook_secret", ""),
    }


def amount_in_paise(amount):
    value = Decimal(amount)
    paise = value * 100
    if not value.is_finite() or paise != paise.to_integral_value() or paise <= 0:
        raise ValueError("Payment amount must be a positive INR amount with at most two decimal places.")
    return int(paise)


def create_razorpay_order(credentials, amount, receipt, notes):
    payload = json.dumps({
        "amount": amount_in_paise(amount),
        "currency": "INR",
        "receipt": str(receipt)[:40],
        "notes": notes,
    }).encode("utf-8")
    auth = base64.b64encode(
        f"{credentials['key_id']}:{credentials['key_secret']}".encode("utf-8")
    ).decode("ascii")
    request = Request(
        RAZORPAY_API_URL,
        data=payload,
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8"))
            error = detail.get("error", {})
            provider_code = error.get("code", "provider_rejected")
            provider_reason = error.get("description", "Razorpay rejected the order request.")
            access_denied = (
                exc.code in (401, 403)
                or str(provider_code).casefold() in ("access_denied", "authentication_error")
                or "access denied" in str(provider_reason).casefold()
                or "authentication failed" in str(provider_reason).casefold()
            )
            if access_denied:
                raise PaymentProviderError(
                    "Razorpay denied API access. Check that the encrypted key_id and key_secret belong to the same Razorpay account and both use the same test/live mode.",
                    "razorpay_access_denied",
                ) from exc
            raise PaymentProviderError(
                provider_reason,
                provider_code,
            ) from exc
        except (ValueError, AttributeError, TypeError):
            raise PaymentProviderError("Razorpay rejected the order request.", "provider_rejected") from exc
    except (URLError, TimeoutError, OSError, json.JSONDecodeError):
        raise PaymentProviderError(
            "Could not reach Razorpay. Please try again.", "provider_unavailable"
        ) from None
    if not isinstance(result, dict) or not result.get("id"):
        raise PaymentProviderError("Razorpay returned an invalid order response.", "invalid_response")
    return result


def verify_payment_signature(key_secret, provider_order_id, provider_payment_id, signature):
    message = f"{provider_order_id}|{provider_payment_id}".encode("utf-8")
    expected = hmac.new(key_secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature or ""))


def verify_webhook_signature(webhook_secret, body, signature):
    expected = hmac.new(webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature or ""))
