import logging
from smtplib import SMTPException

from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.template import TemplateDoesNotExist, TemplateSyntaxError
from django.template.loader import render_to_string
from django.db.models import Prefetch

from .models import Credential, PaymentAttempt, ShopOrder


logger = logging.getLogger(__name__)


class EmailConfigurationError(ValueError):
    pass


def _email_credentials():
    credentials = list(
        Credential.objects.filter(service__iexact="email").order_by(
            "account", "credential_type", "pk"
        )
    )
    values = {}
    for credential in credentials:
        credential_type = credential.credential_type.casefold().replace("-", "_")
        if credential_type in (
            "app_password",
            "from",
            "from_email",
            "sender_email",
            "to",
            "to_email",
            "recipient_email",
        ):
            values.setdefault(credential_type, []).append(credential)

    sender_rows = values.get("from", []) + values.get("from_email", []) + values.get("sender_email", [])
    sender_addresses = {
        row.plain_value.strip()
        for row in sender_rows
        if row.plain_value.strip()
    }
    app_password_rows = values.get("app_password", [])
    if not sender_addresses:
        sender_addresses = {
            row.account.strip()
            for row in app_password_rows
            if row.account.strip()
        }
    if len(sender_addresses) != 1:
        raise EmailConfigurationError(
            "Configure one sender email using from, from_email, or the app_password credential's account."
        )
    from_email = sender_addresses.pop()

    sender_accounts = {
        row.account.strip().casefold()
        for row in sender_rows
        if row.account.strip()
    }
    password_rows = [
        row for row in app_password_rows
        if (
            not row.account.strip()
            or row.account.strip().casefold() == from_email.casefold()
            or row.account.strip().casefold() in sender_accounts
        )
    ]
    if not password_rows and len(app_password_rows) == 1:
        password_rows = app_password_rows
    app_passwords = {row.plain_value.strip().replace(" ", "") for row in password_rows if row.plain_value.strip()}
    if len(app_passwords) != 1:
        raise EmailConfigurationError(
            "Configure one app_password credential for the sender email."
        )

    recipient_rows = values.get("to", []) + values.get("to_email", []) + values.get("recipient_email", [])
    recipients = {
        row.plain_value.strip()
        for row in recipient_rows
        if row.plain_value.strip()
    }
    if len(recipients) != 1:
        raise EmailConfigurationError("Configure one to or to_email notification recipient.")
    recipient = recipients.pop()

    try:
        validate_email(from_email)
        validate_email(recipient)
    except ValidationError as exc:
        raise EmailConfigurationError("Email credentials must contain valid email addresses.") from exc

    return from_email, app_passwords.pop(), recipient


def send_order_received_email(order_id):
    try:
        from_email, app_password, recipient = _email_credentials()
        order = ShopOrder.objects.select_related("customer").prefetch_related(
            "items",
            Prefetch(
                "payment_attempts",
                queryset=PaymentAttempt.objects.prefetch_related("transactions"),
                to_attr="payment_records",
            ),
        ).get(pk=order_id)
        context = {"order": order}
        subject = f"Order received · {order.order_number}"
        text_body = render_to_string("emails/order_received.txt", context)
        html_body = render_to_string("emails/order_received.html", context)
        connection = get_connection(
            host="smtp.gmail.com",
            port=587,
            username=from_email,
            password=app_password,
            use_tls=True,
            timeout=15,
        )
        message = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=f"Mybanno Orders <{from_email}>",
            to=[recipient],
            connection=connection,
        )
        message.attach_alternative(html_body, "text/html")
        if not message.send(fail_silently=False):
            logger.error("Order email notification was not accepted for order %s.", order_id)
            return False
    except EmailConfigurationError as exc:
        logger.error("Order email notification could not be configured: %s", exc)
        return False
    except (SMTPException, OSError, TemplateDoesNotExist, TemplateSyntaxError):
        logger.exception("Could not send order email notification for order %s.", order_id)
        return False
    return True
