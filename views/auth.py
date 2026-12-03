"""Авторизация (имя пользователя + пароль, опционально Google OAuth) и личный кабинет."""
import functools
import os
import re
import secrets
import sqlite3

from authlib.integrations.base_client.errors import OAuthError
from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from db import get_db
from extensions import limiter, oauth

bp = Blueprint("auth", __name__, url_prefix="/auth")

USERNAME_RE = re.compile(r"^[a-zA-Zа-яА-ЯёЁ0-9_.\-]{3,32}$")

COMMON_PASSWORDS = {
    "password", "password1", "password123", "12345678", "123456789", "1234567890",
    "0123456789", "qwertyui", "qwertyuiop", "qwerty123", "qwerty123456",
    "1q2w3e4r5t", "11111111", "1111111111", "йцукенгш", "йцукенгшщз",
    "iloveyou", "iloveyou123", "admin123", "admin12345",
}
DUMMY_HASH = generate_password_hash("timing-dummy-password")


def validate_password(password, username=""):
    """Проверяет надёжность пароля (минимум 8 символов, не из списка простых)."""
    if len(password) < 8:
        return "Пароль должен быть не короче 8 символов."
    if len(password) > 128:
        return "Пароль слишком длинный (максимум 128 символов)."
    if password.lower() in COMMON_PASSWORDS or len(set(password)) < 4:
        return "Этот пароль слишком простой — добавьте разные символы или цифры."
    if username and password.lower() == username.lower():
        return "Пароль не должен совпадать с именем пользователя."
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


def _unique_username(db, raw_name):
    """Подбирает свободный ник на основе имени из Google."""
    base = re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9_.\-]", "", raw_name or "")[:24] or "traveler"
    if len(base) < 3:
        base = base + "_user"
    candidate = base
    for _ in range(15):
        if not db.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (candidate,)).fetchone():
            return candidate
        candidate = f"{base[:20]}_{secrets.randbelow(9000) + 1000}"
    return f"user_{secrets.token_hex(4)}"


# ---------- Регистрация и вход ----------

@bp.route("/register", methods=("GET", "POST"))
@limiter.limit("20 per hour", methods=["POST"])
def register():
    if g.user:
        return redirect(url_for("auth.profile"))

    username_val = ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("password2", "")
        username_val = username

        db = get_db()
        error = None

        if not USERNAME_RE.match(username):
            error = "Имя пользователя: 3–32 символа (буквы, цифры, точка, дефис, подчёркивание)."
        elif password != confirm:
            error = "Пароли не совпадают."
        else:
            error = validate_password(password, username)

        if error is None:
            if db.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
                error = "Это имя уже занято. Выберите другое."

        if error is None:
            try:
                cur = db.execute(
                    "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                    (username, generate_password_hash(password)),
                )
                db.commit()
                user_id = cur.lastrowid
            except sqlite3.IntegrityError:
                db.rollback()
                error = "Пользователь с таким именем уже существует."
            else:
                start_session(user_id)
                flash("Аккаунт создан! Добро пожаловать в Tropa.")
                return redirect(url_for("auth.profile"))

        flash(error)
    return render_template("register.html", username=username_val)


@bp.route("/login", methods=("GET", "POST"))
@limiter.limit("20 per minute;100 per hour", methods=["POST"])
def login():
    if g.user:
        return redirect(url_for("auth.profile"))

    nxt = safe_next(request.values.get("next"))
    username_val = ""

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        username_val = username

        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
            (username,),
        ).fetchone()

        stored = user["password_hash"] if user else ""
        ok = check_password_hash(stored or DUMMY_HASH, password[:128])

        if user is None or not ok:
            if user and not stored:
                flash("Этот аккаунт создан через Google. Нажмите «Войти через Google».")
            else:
                flash("Неверное имя пользователя или пароль.")
        else:
            start_session(user["id"])
            return redirect(nxt or url_for("auth.profile"))

    return render_template("login.html", next=nxt, username=username_val)


@bp.route("/logout", methods=("POST", "GET"))
def logout():
    session.clear()
    flash("Вы вышли из аккаунта.")
    return redirect(url_for("pages.index"))


# ---------- Вход через Google (опционально, если заданы ключи в .env) ----------

@bp.route("/google")
@limiter.limit("20 per minute")
def google_login():
    if not google_enabled():
        flash("Вход через Google не настроен.")
        return redirect(url_for("auth.login"))
    session["oauth_next"] = safe_next(request.args.get("next")) or ""
    return oauth.google.authorize_redirect(url_for("auth.google_callback", _external=True))


@bp.route("/google/callback")
def google_callback():
    if not google_enabled():
        return redirect(url_for("auth.login"))
    try:
        token = oauth.google.authorize_access_token()
    except OAuthError:
        flash("Не удалось войти через Google. Попробуйте ещё раз.")
        return redirect(url_for("auth.login"))

    info = token.get("userinfo") or {}
    sub = info.get("sub")
    if not sub:
        flash("Google не передал идентификатор аккаунта.")
        return redirect(url_for("auth.login"))

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE google_sub = ?", (sub,)).fetchone()
    if user is None:
        name = info.get("name") or (info.get("email") or "traveler").split("@")[0]
        for _ in range(5):
            try:
                cur = db.execute(
                    "INSERT INTO users (username, password_hash, google_sub) VALUES (?, '', ?)",
                    (_unique_username(db, name), sub),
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
    """Перед каждым запросом кладёт строку текущего пользователя в g.user."""
    user_id = session.get("user_id")
    g.user = None
    if user_id is not None:
        g.user = get_db().execute(
            "SELECT id, username, google_sub, password_hash, bio, avatar, created_at "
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
    """Личный кабинет: сведения об аккаунте, статистика маршрутов и настройки."""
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

    return render_template(
        "profile.html",
        stats=stats,
        recent_routes=recent_routes,
        has_password=bool(g.user["password_hash"]),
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
    """Смена пароля или установка пароля для аккаунта, созданного через Google."""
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

    err = validate_password(new_pw, g.user["username"])
    if err:
        flash(err)
        return redirect(url_for("auth.profile"))

    db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(new_pw), uid))
    db.commit()
    flash("Пароль успешно сохранён." if not has_pw else "Пароль обновлён.")
    return redirect(url_for("auth.profile"))


# ---------- Публичный профиль автора ----------

@bp.route("/u/<username>")
def user_profile(username):
    """Публичная страница профиля пользователя: аватар, о себе, статистика и публичные маршруты."""
    db = get_db()
    user = db.execute(
        "SELECT id, username, bio, avatar, created_at FROM users WHERE username = ? COLLATE NOCASE",
        (username,),
    ).fetchone()
    if user is None:
        abort(404)

    is_owner = bool(g.user and g.user["id"] == user["id"])
    vis_filter = "1=1" if is_owner else "r.is_public = 1"

    stats = db.execute(
        f"""SELECT
              COUNT(*) AS total_routes,
              COALESCE(SUM(r.length_km), 0) AS total_km,
              COALESCE(SUM(r.views), 0) AS total_views
            FROM routes r WHERE r.author_id = ? AND {vis_filter}""",
        (user["id"],),
    ).fetchone()

    routes = db.execute(
        f"""SELECT r.*, u.username AS author_username, u.avatar AS author_avatar
            FROM routes r
            JOIN users u ON u.id = r.author_id
            WHERE r.author_id = ? AND {vis_filter}
            ORDER BY r.created_at DESC, r.id DESC""",
        (user["id"],),
    ).fetchall()

    return render_template(
        "user_profile.html",
        profile_user=user,
        stats=stats,
        routes=routes,
        is_owner=is_owner,
    )
