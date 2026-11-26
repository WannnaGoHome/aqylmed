import logging
import smtplib
import ssl
from email.message import EmailMessage

from app.core.config import settings

logger = logging.getLogger(__name__)


class EmailDeliveryError(RuntimeError):
    pass


def send_email(*, recipient: str, subject: str, body: str) -> None:
    if not all((settings.smtp_host, settings.smtp_from_email)):
        raise EmailDeliveryError("Почтовый сервис не настроен: задайте SMTP_HOST и SMTP_FROM_EMAIL")

    if settings.smtp_ssl and settings.smtp_starttls:
        raise EmailDeliveryError("Выберите один режим SMTP: SSL или STARTTLS")
    if settings.is_production and not (settings.smtp_ssl or settings.smtp_starttls):
        raise EmailDeliveryError("В production SMTP должен использовать SSL или STARTTLS")

    message = EmailMessage()
    message["From"] = settings.smtp_from_email
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    try:
        tls_context = ssl.create_default_context()
        smtp_class = smtplib.SMTP_SSL if settings.smtp_ssl else smtplib.SMTP
        options = {"timeout": 15}
        if settings.smtp_ssl:
            options["context"] = tls_context
        with smtp_class(settings.smtp_host, settings.smtp_port, **options) as smtp:
            if settings.smtp_starttls:
                smtp.starttls(context=tls_context)
            if settings.smtp_username:
                smtp.login(settings.smtp_username, settings.smtp_password or "")
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        logger.exception("Не удалось отправить письмо получателю %s", recipient)
        raise EmailDeliveryError("Не удалось отправить письмо. Попробуйте позже.") from exc
