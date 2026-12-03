"""Общие страницы: главная, «О проекте» и подгрузка популярных маршрутов."""
from flask import Blueprint, jsonify, render_template, request

from db import get_db

bp = Blueprint("pages", __name__)
PAGE = 5  # сколько маршрутов показывать за раз


def popular(offset):
    """Следующие PAGE публичных маршрутов по просмотрам и признак, что есть ещё."""
    rows = get_db().execute(
        "SELECT r.*, u.username AS author_username, u.avatar AS author_avatar "
        "FROM routes r JOIN users u ON u.id = r.author_id "
        "WHERE r.is_public = 1 "
        "ORDER BY (r.kind = 'curated') DESC, r.views DESC, "
        "CASE WHEN r.kind = 'curated' THEN -r.id ELSE r.id END DESC LIMIT ? OFFSET ?",
        (PAGE + 1, offset),
    ).fetchall()
    return rows[:PAGE], len(rows) > PAGE


@bp.route("/")
def index():
    routes, has_more = popular(0)
    return render_template("index.html", routes=routes, has_more=has_more)


@bp.route("/popular")
def popular_more():
    """Отдаёт карточки следующей порции маршрутов в JSON (кнопка «Смотреть ещё», home.js)."""
    try:
        offset = max(0, int(request.args.get("offset", "0")))
    except ValueError:
        offset = 0
    routes, has_more = popular(offset)
    html = "".join(render_template("_route_card.html", r=r) for r in routes)
    return jsonify(html=html, has_more=has_more)


@bp.route("/about")
def about():
    return render_template("about.html")
