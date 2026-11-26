import smtplib
import ssl
from unittest.mock import MagicMock

import pytest
from app.core.config import settings
from app.services.email_service import EmailDeliveryError, send_email


@pytest.fixture
def smtp(monkeypatch):
    for key, value in dict(smtp_host="smtp.example.test", smtp_port=587,
                           smtp_username="sender", smtp_password="test-password",
                           smtp_from_email="sender@example.test", smtp_starttls=True,
                           smtp_ssl=False, environment="production").items():
        monkeypatch.setattr(settings, key, value)
    plain, secure = MagicMock(), MagicMock()
    monkeypatch.setattr("app.services.email_service.smtplib.SMTP", plain)
    monkeypatch.setattr("app.services.email_service.smtplib.SMTP_SSL", secure)
    return plain, secure


def send():
    send_email(recipient="recipient@example.test", subject="Код входа", body="Тест")


def test_starttls_checks_certificate_and_hostname(smtp):
    plain, secure = smtp
    send()
    conn = plain.return_value.__enter__.return_value
    ctx = conn.starttls.call_args.kwargs["context"]
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert [c[0] for c in conn.method_calls] == ["starttls", "login", "send_message"]
    secure.assert_not_called()


def test_direct_tls_supported(smtp, monkeypatch):
    plain, secure = smtp
    monkeypatch.setattr(settings, "smtp_port", 465)
    monkeypatch.setattr(settings, "smtp_ssl", True)
    monkeypatch.setattr(settings, "smtp_starttls", False)
    send()
    ctx = secure.call_args.kwargs["context"]
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    secure.return_value.__enter__.return_value.starttls.assert_not_called()
    plain.assert_not_called()


@pytest.mark.parametrize("use_ssl,use_starttls", [(False, False), (True, True)])
def test_invalid_tls_configuration_rejected_before_connection(smtp, monkeypatch, use_ssl, use_starttls):
    monkeypatch.setattr(settings, "smtp_ssl", use_ssl)
    monkeypatch.setattr(settings, "smtp_starttls", use_starttls)
    with pytest.raises(EmailDeliveryError):
        send()
    for client in smtp:
        client.assert_not_called()


def test_failed_tls_never_sends_credentials_or_mail(smtp):
    conn = smtp[0].return_value.__enter__.return_value
    conn.starttls.side_effect = ssl.SSLCertVerificationError("invalid certificate")
    with pytest.raises(EmailDeliveryError):
        send()
    conn.login.assert_not_called()
    conn.send_message.assert_not_called()
