"""Настройки приложения. Значения можно переопределить в файле .env (см. README)."""
import os
import secrets
from datetime import timedelta

from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))


def _load_secret_key():
    """SECRET_KEY из окружения; если нет — генерируем один раз и храним в файле (вне git)."""
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    path = os.path.join(BASE_DIR, ".secret_key")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with open(path, "w", encoding="utf-8") as f:
        f.write(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


SECRET_KEY = _load_secret_key()
DATABASE = os.path.join(BASE_DIR, "hiking.db")

# Загрузка изображений маршрутов и аватаров
ROUTE_UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "img", "routes")
AVATAR_UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "img", "avatars")
MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 5 МБ на запрос

# Cookie сессии
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"
PERMANENT_SESSION_LIFETIME = timedelta(days=14)

# CSRF-токен живёт столько же, сколько сессия
WTF_CSRF_TIME_LIMIT = None

# Вход через Google (OAuth 2.0 / OpenID Connect)
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")

# Отправка писем через Gmail SMTP (подтверждение почты, вход по коду, сброс пароля)
MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
MAIL_PORT = int(os.environ.get("MAIL_PORT", "587"))
MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "1") == "1"
MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER") or MAIL_USERNAME
