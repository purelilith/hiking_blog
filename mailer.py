"""Отправка кодов подтверждения на почту (Gmail SMTP или вывод в консоль при локальном запуске)."""
from email.message import EmailMessage
import smtplib

from flask import current_app


def mail_configured():
    """Настроены ли учётные данные Gmail SMTP."""
    return bool(current_app.config.get("MAIL_USERNAME") and current_app.config.get("MAIL_PASSWORD"))


def send_code_email(to_email, code, purpose):
    """Отправляет 6-значный код на email.

    Если MAIL_USERNAME / MAIL_PASSWORD не заданы в .env, код печатается в консоль сервера,
    чтобы авторизацию по почте можно было протестировать локально без настройки SMTP.
    Возвращает (успех: bool, отправлено_реально: bool).
    """
    titles = {
        "verify": ("Подтверждение почты на Tropa",
                   f"Ваш код подтверждения регистрации на Tropa: {code}\n\n"
                   "Код действует 15 минут. Если вы не регистрировались, просто проигнорируйте письмо."),
        "login": ("Код для входа на Tropa",
                  f"Ваш одноразовый код для входа на Tropa: {code}\n\n"
                  "Код действует 15 минут. Никому не сообщайте этот код."),
        "reset": ("Сброс пароля на Tropa",
                  f"Код для установки нового пароля на Tropa: {code}\n\n"
                  "Код действует 15 минут. Если вы не запрашивали сброс пароля, проигнорируйте письмо."),
        "change_email": ("Подтверждение новой почты на Tropa",
                         f"Код для привязки этой почты к вашему аккаунту Tropa: {code}\n\n"
                         "Код действует 15 минут."),
    }
    subject, body = titles.get(purpose, ("Код подтверждения Tropa", f"Ваш код: {code}"))

    if not mail_configured():
        current_app.logger.warning(
            "[DEV MAIL -> %s] (%s) Код подтверждения: %s", to_email, purpose, code
        )
        print(f"\n=== [Tropa Mail Dev] Кому: {to_email} | Цель: {purpose} | КОД: {code} ===\n", flush=True)
        return True, False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = current_app.config.get("MAIL_DEFAULT_SENDER") or current_app.config["MAIL_USERNAME"]
    msg["To"] = to_email
    msg.set_content(body)

    host = current_app.config.get("MAIL_SERVER", "smtp.gmail.com")
    port = int(current_app.config.get("MAIL_PORT", 587))
    use_tls = current_app.config.get("MAIL_USE_TLS", True)

    try:
        if port == 465 and not use_tls:
            with smtplib.SMTP_SSL(host, port, timeout=12) as server:
                server.login(current_app.config["MAIL_USERNAME"], current_app.config["MAIL_PASSWORD"])
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=12) as server:
                server.ehlo()
                if use_tls:
                    server.starttls()
                    server.ehlo()
                server.login(current_app.config["MAIL_USERNAME"], current_app.config["MAIL_PASSWORD"])
                server.send_message(msg)
        return True, True
    except Exception as exc:
        current_app.logger.error("Ошибка отправки письма на %s: %s", to_email, exc)
        return False, False
