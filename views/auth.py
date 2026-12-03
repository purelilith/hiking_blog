"""Авторизация (по имени или Gmail, по одноразовому коду, через Google OAuth), сброс пароля и личный кабинет."""
from datetime import datetime, timedelta, timezone
import functools
import os
import re
import secrets
import sqlite3

from authlib.integrations.base_client.errors import OAuthError
from flask import (Blueprint, current_app, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from db import get_db
from extensions import limiter, oauth
from mailer import mail_configured, send_code_email

bp = Blueprint("auth", __name__, url_prefix="/auth")

USERNAME_RE = re.compile(r"^[a-zA-Zа-яА-ЯёЁ0-9_.\-]{3,32}$")
EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")
CODE_RE = re.compile(r"^\d{6}$")

COMMON_PASSWORDS = {
    "password", "password1", "password123", "12345678", "123456789", "1234567890",
    "0123456789", "qwertyui", "qwertyuiop", "qwerty123", "qwerty123456",
    "1q2w3e4r5t", "11111111", "1111111111", "йцукенгш", "йцукенгшщз",
    "iloveyou", "iloveyou123", "admin123", "admin12345",
}
DUMMY_HASH = generate_password_hash("timing-dummy-password")
CODE_TTL_MINUTES = 15
MAX_CODE_ATTEMPTS = 5


# ---------- Вспомогательные функции ----------

def normalize_email(raw):
    """Приводит адрес почты к единому виду (и убирает точки/плюсы для gmail.com при сравнении)."""
    email = (raw or "").strip().lower()
    if "@" not in email:
        return email
    local, domain = email.rsplit("@", 1)
    if domain == "googlemail.com":
        domain = "gmail.com"
    return f"{local}@{domain}"


def validate_password(password, username="", email=""):
    """Проверяет надёжность пароля (минимум 8 символов, не из списка простых)."""
    if len(password) < 8:
        return "Пароль должен быть не короче 8 символов."
    if len(password) > 128:
        return "Пароль слишком длинный (максимум 128 символов)."
    if password.lower() in COMMON_PASSWORDS or len(set(password)) < 4:
        return "Этот пароль слишком простой — добавьте разные символы или цифры."
    if username and password.lower() == username.lower():
        return "Пароль не должен совпадать с именем пользователя."
    if email and password.lower() == email.split("@")[0].lower():
        return "Пароль не должен совпадать с началом почты."
    return None


def safe_next(target):
    """Разрешает редиректы только внутри текущего сайта."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None


def google_enabled():
    """Заданы ли ключи Google OAuth в настройках."""
    return bool(current_app.config.get("GOOGLE_CLIENT_ID") and current_app.config.get("GOOGLE_CLIENT_SECRET"))


def start_session(user_id):
    """Создаёт защищённую сессию пользователя."""
    session.clear()
    session["user_id"] = user_id
    session.permanent = True


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _issue_email_code(db, email, purpose, user_id=None):
    """Создаёт 6-значный одноразовый код, сохраняет его хеш в БД и отправляет на почту."""
    db.execute(
        "UPDATE email_tokens SET used = 1 WHERE email = ? COLLATE NOCASE AND purpose = ? AND used = 0",
        (email, purpose),
    )
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = (_utc_now() + timedelta(minutes=CODE_TTL_MINUTES)).isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO email_tokens (user_id, email, purpose, code_hash, expires_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, email, purpose, generate_password_hash(code), expires_at),
    )
    db.commit()
    ok, sent_real = send_code_email(email, code, purpose)
    return ok, sent_real, code


def _verify_email_code(db, email, purpose, code):
    """Проверяет 6-значный код. Возвращает (строка токена или None, текст ошибки или None)."""
    if not CODE_RE.match(code or ""):
        return None, "Введите 6 цифр из письма."
    row = db.execute(
        "SELECT * FROM email_tokens WHERE email = ? COLLATE NOCASE AND purpose = ? AND used = 0 "
        "ORDER BY id DESC LIMIT 1",
        (email, purpose),
    ).fetchone()
    if row is None:
        return None, "Код не найден или уже использован. Запросите новый."
    if row["attempts"] >= MAX_CODE_ATTEMPTS:
        db.execute("UPDATE email_tokens SET used = 1 WHERE id = ?", (row["id"],))
        db.commit()
        return None, "Превышено число попыток. Запросите новый код."
    try:
        exp = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        exp = _utc_now() - timedelta(seconds=1)
    if _utc_now() > exp:
        db.execute("UPDATE email_tokens SET used = 1 WHERE id = ?", (row["id"],))
        db.commit()
        return None, "Срок действия кода истёк (15 минут). Запросите новый."

    if not check_password_hash(row["code_hash"], code):
        db.execute("UPDATE email_tokens SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
        db.commit()
        left = MAX_CODE_ATTEMPTS - (row["attempts"] + 1)
        if left <= 0:
            db.execute("UPDATE email_tokens SET used = 1 WHERE id = ?", (row["id"],))
            db.commit()
            return None, "Неверный код. Попытки исчерпаны, запросите новый код."
        return None, f"Неверный код. Осталось попыток: {left}."

    db.execute("UPDATE email_tokens SET used = 1 WHERE id = ?", (row["id"],))
    db.commit()
    return row, None


def _unique_username(db, raw_name):
    """Подбирает свободный ник на основе имени или локальной части почты."""
    base = re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9_.\-]", "", raw_name or "")[:24] or "traveler"
    if len(base) < 3:
        base = base + "_user"
    candidate = base
    for _ in range(15):
        if not db.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (candidate,)).fetchone():
            return candidate
        candidate = f"{base[:20]}_{secrets.randbelow(9000) + 1000}"
    return f"user_{secrets.token_hex(4)}"


# ---------- Регистрация и подтверждение почты ----------

@bp.route("/register", methods=("GET", "POST"))
@limiter.limit("15 per hour", methods=["POST"])
def register():
    if g.user:
        return redirect(url_for("auth.profile"))

    form_data = {"username": "", "email": ""}
    if request.method == "POST":
        email = normalize_email(request.form.get("email"))
        raw_username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("password2", "")
        form_data = {"username": raw_username, "email": email}

        db = get_db()
        username = raw_username or (email.split("@")[0] if "@" in email else "")
        error = None

        if not email or len(email) > 254 or not EMAIL_RE.match(email):
            error = "Введите корректный адрес электронной почты (например, name@gmail.com)."
        elif raw_username and not USERNAME_RE.match(raw_username):
            error = "Имя пользователя: 3–32 символа (буквы, цифры, точка, дефис, подчёркивание)."
        elif password != confirm:
            error = "Пароли не совпадают."
        else:
            username = _unique_username(db, username) if not raw_username else raw_username
            error = validate_password(password, username, email)

        if error is None:
            existing_email = db.execute(
                "SELECT id, email_verified FROM users WHERE email = ? COLLATE NOCASE", (email,)
            ).fetchone()
            if existing_email:
                if existing_email["email_verified"]:
                    error = "Эта почта уже зарегистрирована. Войдите в аккаунт или восстановите пароль."
                else:
                    # Неподтверждённый старый черновик аккаунта — перезаписываем и шлём новый код
                    db.execute("DELETE FROM users WHERE id = ?", (existing_email["id"],))
                    db.commit()

        if error is None and raw_username:
            if db.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
                error = "Это имя уже занято. Выберите другое или оставьте поле пустым — подберём автоматически."

        if error is None:
            try:
                cur = db.execute(
                    "INSERT INTO users (username, password_hash, email, email_verified) VALUES (?, ?, ?, 0)",
                    (username, generate_password_hash(password), email),
                )
                db.commit()
                user_id = cur.lastrowid
            except sqlite3.IntegrityError:
                db.rollback()
                error = "Пользователь с таким именем или почтой уже существует."
            else:
                ok, sent_real, _ = _issue_email_code(db, email, "verify", user_id=user_id)
                session["pending_verify_email"] = email
                if not ok:
                    flash("Аккаунт создан, но не удалось отправить письмо. Проверьте настройки почты или запросите код повторно.")
                elif sent_real:
                    flash(f"Мы отправили 6-значный код подтверждения на {email}.")
                else:
                    flash(f"SMTP не настроен: код подтверждения для {email} выведен в консоль сервера.")
                return redirect(url_for("auth.verify_email"))

        flash(error)
    return render_template("register.html", form=form_data)


@bp.route("/verify-email", methods=("GET", "POST"))
@limiter.limit("20 per hour", methods=["POST"])
def verify_email():
    """Подтверждение электронной почты 6-значным кодом после регистрации."""
    email = normalize_email(request.values.get("email") or session.get("pending_verify_email", ""))
    if not email:
        return redirect(url_for("auth.register"))

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
    if user is None:
        flash("Аккаунт с такой почтой не найден.")
        return redirect(url_for("auth.register"))
    if user["email_verified"]:
        start_session(user["id"])
        return redirect(url_for("auth.profile"))

    if request.method == "POST":
        action = request.form.get("action", "verify")
        if action == "resend":
            ok, sent_real, _ = _issue_email_code(db, email, "verify", user_id=user["id"])
            if ok and sent_real:
                flash(f"Новый код отправлен на {email}.")
            elif ok:
                flash("Новый код выведен в консоль сервера (SMTP не настроен).")
            else:
                flash("Не удалось отправить письмо. Попробуйте позже.")
            return redirect(url_for("auth.verify_email"))

        code = request.form.get("code", "").strip()
        _, err = _verify_email_code(db, email, "verify", code)
        if err:
            flash(err)
        else:
            db.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (user["id"],))
            db.commit()
            session.pop("pending_verify_email", None)
            start_session(user["id"])
            flash("Почта подтверждена! Добро пожаловать в Tropa.")
            return redirect(url_for("auth.profile"))

    return render_template("verify_email.html", email=email, smtp_ready=mail_configured())


# ---------- Вход: по почте/имени + паролю или по коду на почту ----------

@bp.route("/login", methods=("GET", "POST"))
@limiter.limit("15 per minute;80 per hour", methods=["POST"])
def login():
    if g.user:
        return redirect(url_for("auth.profile"))

    nxt = safe_next(request.values.get("next"))
    mode = request.values.get("mode", "password")  # 'password' или 'code'
    identifier_val = ""

    if request.method == "POST":
        mode = request.form.get("mode", "password")
        db = get_db()

        if mode == "code":
            email = normalize_email(request.form.get("email"))
            identifier_val = email
            if not email or not EMAIL_RE.match(email):
                flash("Введите корректный адрес электронной почты.")
            else:
                user = db.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
                if user is None:
                    # Автоматически создаём аккаунт при входе по почте, если его ещё нет —
                    # чтобы можно было войти через Gmail в один шаг без отдельной регистрации
                    uname = _unique_username(db, email.split("@")[0])
                    cur = db.execute(
                        "INSERT INTO users (username, password_hash, email, email_verified) VALUES (?, '', ?, 0)",
                        (uname, email),
                    )
                    db.commit()
                    user_id = cur.lastrowid
                else:
                    user_id = user["id"]

                ok, sent_real, _ = _issue_email_code(db, email, "login", user_id=user_id)
                session["pending_login_email"] = email
                if nxt:
                    session["pending_login_next"] = nxt
                if not ok:
                    flash("Не удалось отправить письмо. Проверьте настройки SMTP.")
                else:
                    if sent_real:
                        flash(f"Мы отправили одноразовый код входа на {email}.")
                    else:
                        flash(f"SMTP не настроен: код входа для {email} выведен в консоль сервера.")
                    return redirect(url_for("auth.login_code"))
        else:
            identifier = request.form.get("identifier", "").strip()
            identifier_val = identifier
            password = request.form.get("password", "")
            norm_mail = normalize_email(identifier)

            user = db.execute(
                "SELECT * FROM users WHERE email = ? COLLATE NOCASE OR username = ? COLLATE NOCASE",
                (norm_mail, identifier),
            ).fetchone()

            stored = user["password_hash"] if user else ""
            ok = check_password_hash(stored or DUMMY_HASH, password[:128])

            if user is None or not ok:
                if user and not stored:
                    flash("Этот аккаунт создан через Google или вход по коду. Войдите по коду на почту или через Google.")
                else:
                    flash("Неверная почта/имя или пароль.")
            elif user["email"] and not user["email_verified"] and not user["google_sub"]:
                session["pending_verify_email"] = user["email"]
                _issue_email_code(db, user["email"], "verify", user_id=user["id"])
                flash("Сначала подтвердите почту — мы отправили новый код.")
                return redirect(url_for("auth.verify_email"))
            else:
                start_session(user["id"])
                return redirect(nxt or url_for("auth.profile"))

    return render_template("login.html", next=nxt, mode=mode, identifier=identifier_val)


@bp.route("/login/code", methods=("GET", "POST"))
@limiter.limit("20 per hour", methods=["POST"])
def login_code():
    """Подтверждение входа по 6-значному коду из письма."""
    email = normalize_email(session.get("pending_login_email", ""))
    if not email:
        return redirect(url_for("auth.login", mode="code"))

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
    if user is None:
        return redirect(url_for("auth.login", mode="code"))

    if request.method == "POST":
        if request.form.get("action") == "resend":
            ok, sent_real, _ = _issue_email_code(db, email, "login", user_id=user["id"])
            if ok and sent_real:
                flash(f"Новый код отправлен на {email}.")
            elif ok:
                flash("Новый код выведен в консоль сервера.")
            else:
                flash("Не удалось отправить письмо.")
            return redirect(url_for("auth.login_code"))

        code = request.form.get("code", "").strip()
        _, err = _verify_email_code(db, email, "login", code)
        if err:
            flash(err)
        else:
            if not user["email_verified"]:
                db.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (user["id"],))
                db.commit()
            nxt = safe_next(session.pop("pending_login_next", None))
            session.pop("pending_login_email", None)
            start_session(user["id"])
            flash("Вы успешно вошли в аккаунт.")
            return redirect(nxt or url_for("auth.profile"))

    return render_template("login_code.html", email=email, smtp_ready=mail_configured())


# ---------- Сброс пароля по почте ----------

@bp.route("/forgot-password", methods=("GET", "POST"))
@limiter.limit("10 per hour", methods=["POST"])
def forgot_password():
    if g.user:
        return redirect(url_for("auth.profile"))

    if request.method == "POST":
        email = normalize_email(request.form.get("email"))
        if not email or not EMAIL_RE.match(email):
            flash("Введите корректный адрес электронной почты.")
        else:
            db = get_db()
            user = db.execute("SELECT id FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
            if user:
                _issue_email_code(db, email, "reset", user_id=user["id"])
            session["reset_email"] = email
            flash("Если аккаунт с этой почтой существует, мы отправили на неё 6-значный код.")
            return redirect(url_for("auth.reset_password"))

    return render_template("forgot_password.html")


@bp.route("/reset-password", methods=("GET", "POST"))
@limiter.limit("15 per hour", methods=["POST"])
def reset_password():
    email = normalize_email(session.get("reset_email", ""))
    if not email:
        return redirect(url_for("auth.forgot_password"))

    if request.method == "POST":
        code = request.form.get("code", "").strip()
        new_pw = request.form.get("password", "")
        confirm = request.form.get("password2", "")

        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()

        if new_pw != confirm:
            flash("Пароли не совпадают.")
        elif user is None:
            flash("Неверный код или аккаунт не найден.")
        else:
            pw_err = validate_password(new_pw, user["username"], email)
            if pw_err:
                flash(pw_err)
            else:
                _, code_err = _verify_email_code(db, email, "reset", code)
                if code_err:
                    flash(code_err)
                else:
                    db.execute(
                        "UPDATE users SET password_hash = ?, email_verified = 1 WHERE id = ?",
                        (generate_password_hash(new_pw), user["id"]),
                    )
                    db.commit()
                    session.pop("reset_email", None)
                    start_session(user["id"])
                    flash("Пароль обновлён! Вы вошли в свой аккаунт.")
                    return redirect(url_for("auth.profile"))

    return render_template("reset_password.html", email=email)


@bp.route("/logout", methods=("POST", "GET"))
def logout():
    session.clear()
    flash("Вы вышли из аккаунта.")
    return redirect(url_for("pages.index"))


# ---------- Вход через Google (OpenID Connect) ----------

@bp.route("/google")
@limiter.limit("20 per minute")
def google_login():
    """Отправляет пользователя на страницу входа Google."""
    if not google_enabled():
        flash("Вход через Google OAuth не настроен. Вы можете войти по коду на Gmail.")
        return redirect(url_for("auth.login", mode="code"))
    session["oauth_next"] = safe_next(request.args.get("next")) or ""
    return oauth.google.authorize_redirect(url_for("auth.google_callback", _external=True))


@bp.route("/google/callback")
def google_callback():
    """Google возвращает пользователя сюда: связывает существующий email или создаёт новый аккаунт."""
    if not google_enabled():
        return redirect(url_for("auth.login"))
    try:
        token = oauth.google.authorize_access_token()
    except OAuthError:
        flash("Не удалось войти через Google. Попробуйте ещё раз.")
        return redirect(url_for("auth.login"))

    info = token.get("userinfo") or {}
    sub = info.get("sub")
    email = normalize_email(info.get("email"))
    if not sub or not email or not info.get("email_verified"):
        flash("Google не подтвердил адрес почты, вход невозможен.")
        return redirect(url_for("auth.login"))

    db = get_db()
    # 1. Ищем по google_sub
    user = db.execute("SELECT * FROM users WHERE google_sub = ?", (sub,)).fetchone()
    if user is None:
        # 2. Если пользователь уже регистрировался с этим Gmail — привязываем Google к существующему аккаунту!
        existing = db.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email,)).fetchone()
        if existing is not None:
            db.execute(
                "UPDATE users SET google_sub = ?, email_verified = 1 WHERE id = ?",
                (sub, existing["id"]),
            )
            db.commit()
            user_id = existing["id"]
        else:
            # 3. Новый пользователь через Google
            name = info.get("name") or email.split("@")[0]
            for _ in range(5):
                try:
                    cur = db.execute(
                        "INSERT INTO users (username, password_hash, email, email_verified, google_sub) "
                        "VALUES (?, '', ?, 1, ?)",
                        (_unique_username(db, name), email, sub),
                    )
                    db.commit()
                    user_id = cur.lastrowid
                    break
                except sqlite3.IntegrityError:
                    db.rollback()
            else:
                flash("Не удалось создать аккаунт. Попробуйте ещё раз.")
                return redirect(url_for("auth.login"))
    else:
        user_id = user["id"]

    nxt = safe_next(session.pop("oauth_next", None))
    start_session(user_id)
    flash("Вход через Google выполнен.")
    return redirect(nxt or url_for("auth.profile"))


# ---------- Текущий пользователь и защита страниц ----------

@bp.before_app_request
def load_logged_in_user():
    """Перед каждым запросом кладёт полную строку текущего пользователя в g.user."""
    user_id = session.get("user_id")
    g.user = None
    if user_id is not None:
        g.user = get_db().execute(
            "SELECT id, username, email, email_verified, google_sub, password_hash, bio, avatar, created_at "
            "FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if g.user is None:
            session.clear()


def login_required(view):
    """Декоратор: неавторизованных отправляет на вход и запоминает, куда вернуть."""
    @functools.wraps(view)
    def wrapped(**kwargs):
        if g.user is None:
            nxt = request.full_path.rstrip("?") if request.method == "GET" else None
            return redirect(url_for("auth.login", next=nxt))
        return view(**kwargs)
    return wrapped


# ---------- Личный кабинет ----------

def _avatars_dir():
    folder = current_app.config.get("AVATAR_UPLOAD_FOLDER") or os.path.join(
        current_app.static_folder, "img", "avatars"
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def _remove_avatar_file(filename):
    if not filename:
        return
    try:
        os.remove(os.path.join(_avatars_dir(), filename))
    except OSError:
        pass


def _save_avatar(file_storage):
    """Проверяет и сохраняет аватар пользователя (JPG/PNG/WEBP). Возвращает (имя файла, ошибка)."""
    if not file_storage or not file_storage.filename:
        return None, None
    _, raw_ext = os.path.splitext(file_storage.filename)
    ext = raw_ext.lstrip(".").lower()
    allowed = {"jpg": "jpg", "jpeg": "jpg", "png": "png", "webp": "webp"}
    if ext not in allowed:
        return None, "Для аватара подойдут только JPG, PNG или WEBP."

    stream = file_storage.stream
    pos = stream.tell()
    header = stream.read(16)
    stream.seek(pos)
    is_valid = (
        header.startswith(b"\xff\xd8\xff")
        or header.startswith(b"\x89PNG\r\n\x1a\n")
        or (len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP")
    )
    if not is_valid:
        return None, "Файл аватара повреждён или не является изображением."

    fname = f"{secrets.token_hex(12)}.{allowed[ext]}"
    file_storage.save(os.path.join(_avatars_dir(), fname))
    return fname, None


@bp.route("/profile")
@login_required
def profile():
    """Личный кабинет: сведения об аккаунте, статистика маршрутов, безопасность и настройки."""
    db = get_db()
    uid = g.user["id"]

    stats = db.execute(
        """SELECT
             COUNT(*) AS total_routes,
             COALESCE(SUM(CASE WHEN is_public = 1 THEN 1 ELSE 0 END), 0) AS public_routes,
             COALESCE(SUM(CASE WHEN is_public = 0 THEN 1 ELSE 0 END), 0) AS private_routes,
             COALESCE(SUM(length_km), 0) AS total_km,
             COALESCE(SUM(views), 0) AS total_views
           FROM routes WHERE author_id = ?""",
        (uid,),
    ).fetchone()

    recent_routes = db.execute(
        "SELECT * FROM routes WHERE author_id = ? ORDER BY created_at DESC, id DESC LIMIT 4",
        (uid,),
    ).fetchall()

    pending_email = session.get("pending_change_email")
    return render_template(
        "profile.html",
        stats=stats,
        recent_routes=recent_routes,
        has_password=bool(g.user["password_hash"]),
        pending_email=pending_email,
    )


@bp.route("/profile/update", methods=("POST",))
@login_required
def profile_update():
    """Обновление имени пользователя, описания «О себе» и аватара."""
    db = get_db()
    uid = g.user["id"]
    username = request.form.get("username", "").strip()
    bio = request.form.get("bio", "").strip()
    remove_avatar = bool(request.form.get("remove_avatar"))
    avatar_file = request.files.get("avatar")

    if not USERNAME_RE.match(username):
        flash("Имя пользователя: 3–32 символа (буквы, цифры, точка, дефис, подчёркивание).")
        return redirect(url_for("auth.profile"))

    if len(bio) > 500:
        flash("Раздел «О себе» должен быть не длиннее 500 символов.")
        return redirect(url_for("auth.profile"))

    taken = db.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE AND id != ?",
        (username, uid),
    ).fetchone()
    if taken:
        flash("Это имя уже занято другим участником.")
        return redirect(url_for("auth.profile"))

    new_avatar = g.user["avatar"]
    old_to_delete = None

    if remove_avatar and new_avatar:
        old_to_delete = new_avatar
        new_avatar = None

    if avatar_file and avatar_file.filename:
        saved_name, err = _save_avatar(avatar_file)
        if err:
            flash(err)
            return redirect(url_for("auth.profile"))
        if g.user["avatar"]:
            old_to_delete = g.user["avatar"]
        new_avatar = saved_name

    db.execute(
        "UPDATE users SET username = ?, bio = ?, avatar = ? WHERE id = ?",
        (username, bio or None, new_avatar, uid),
    )
    db.commit()
    if old_to_delete and old_to_delete != new_avatar:
        _remove_avatar_file(old_to_delete)

    flash("Профиль обновлён.")
    return redirect(url_for("auth.profile"))


@bp.route("/profile/password", methods=("POST",))
@login_required
def profile_password():
    """Смена пароля или установка пароля для аккаунта, созданного через Google / код."""
    db = get_db()
    uid = g.user["id"]
    has_pw = bool(g.user["password_hash"])
    current_pw = request.form.get("current_password", "")
    new_pw = request.form.get("new_password", "")
    confirm = request.form.get("new_password2", "")

    if has_pw and not check_password_hash(g.user["password_hash"], current_pw[:128]):
        flash("Текущий пароль введён неверно.")
        return redirect(url_for("auth.profile"))

    if new_pw != confirm:
        flash("Новые пароли не совпадают.")
        return redirect(url_for("auth.profile"))

    err = validate_password(new_pw, g.user["username"], g.user["email"] or "")
    if err:
        flash(err)
        return redirect(url_for("auth.profile"))

    db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(new_pw), uid))
    db.commit()
    flash("Пароль успешно сохранён." if not has_pw else "Пароль обновлён.")
    return redirect(url_for("auth.profile"))


@bp.route("/profile/email", methods=("POST",))
@limiter.limit("10 per hour")
@login_required
def profile_email():
    """Привязка или смена почты с подтверждением по 6-значному коду."""
    db = get_db()
    uid = g.user["id"]
    step = request.form.get("step", "send")

    if step == "confirm":
        pending = normalize_email(session.get("pending_change_email", ""))
        code = request.form.get("code", "").strip()
        if not pending:
            flash("Сначала укажите адрес почты и запросите код.")
            return redirect(url_for("auth.profile"))
        _, err = _verify_email_code(db, pending, "change_email", code)
        if err:
            flash(err)
            return redirect(url_for("auth.profile"))
        try:
            db.execute("UPDATE users SET email = ?, email_verified = 1 WHERE id = ?", (pending, uid))
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Эта почта уже привязана к другому аккаунту.")
            return redirect(url_for("auth.profile"))
        session.pop("pending_change_email", None)
        flash(f"Почта {pending} подтверждена и привязана к аккаунту.")
        return redirect(url_for("auth.profile"))

    # step == 'send'
    raw_email = request.form.get("new_email") or g.user["email"] or ""
    email = normalize_email(raw_email)
    if not email or len(email) > 254 or not EMAIL_RE.match(email):
        flash("Введите корректный адрес электронной почты.")
        return redirect(url_for("auth.profile"))

    taken = db.execute(
        "SELECT 1 FROM users WHERE email = ? COLLATE NOCASE AND id != ?", (email, uid)
    ).fetchone()
    if taken:
        flash("Эта почта уже используется другим аккаунтом.")
        return redirect(url_for("auth.profile"))

    ok, sent_real, _ = _issue_email_code(db, email, "change_email", user_id=uid)
    if not ok:
        flash("Не удалось отправить код на почту. Проверьте настройки SMTP.")
        return redirect(url_for("auth.profile"))

    session["pending_change_email"] = email
    if sent_real:
        flash(f"Код подтверждения отправлен на {email}.")
    else:
        flash(f"SMTP не настроен: код подтверждения для {email} выведен в консоль сервера.")
    return redirect(url_for("auth.profile"))
