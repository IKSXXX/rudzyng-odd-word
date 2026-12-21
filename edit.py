import json
import os
import secrets
import sqlite3
from contextlib import closing

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for

from catalog import Catalog, database_path
from portal import PORTAL_URL, Portal, PortalError, valid_session_id


def create_app(test_config=None, portal_client=None):
    app = Flask(__name__)
    api_key = os.getenv("RUDZYNG_API_KEY", "")
    app.config.from_mapping(
        SECRET_KEY=os.getenv("RUDZYNG_SECRET_KEY"),
        DATABASE=database_path(),
        TEACHER_IDS=frozenset(item.strip() for item in os.getenv("RUDZYNG_EDITOR_TEACHER_IDS", "").split(",")
                              if item.strip()),
        SESSION_COOKIE_NAME="rudzyng_odd_word_editor", SESSION_COOKIE_SECURE=bool(api_key),
        SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=64 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    portal = portal_client or Portal(os.getenv("RUDZYNG_API_URL", PORTAL_URL), api_key)
    database = app.config["DATABASE"]
    catalog = Catalog(database)
    if not app.config["SECRET_KEY"]:
        app.config["SECRET_KEY"] = catalog.session_secret("editor")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS editor_sessions (id TEXT PRIMARY KEY, portal_id TEXT NOT NULL)")

    def authorize(session_id):
        teacher_ids = app.config["TEACHER_IDS"]
        if not (teacher_ids and (api_key or portal_client)):
            abort(503, "Доступ к редактору ещё не настроен.")
        if not session_id or not valid_session_id(session_id):
            abort(403, "Открой редактор из учительской учётной записи «Рудзынга».")
        try:
            player = portal.player(session_id)
        except PortalError as error:
            app.logger.warning("Rudzyng editor session: %s", error)
            abort(503, "Не удалось проверить сессию на портале.")
        if not player or player.get("user_id") not in teacher_ids:
            abort(403, "Для этой учётной записи редактор недоступен.")
        return player

    def authorize_current():
        with closing(sqlite3.connect(database)) as db:
            row = db.execute("SELECT portal_id FROM editor_sessions WHERE id = ?",
                             (session.get("editor_id"),)).fetchone()
        return authorize(row[0] if row else None)

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'self' " + PORTAL_URL
        )
        return response

    @app.get("/start")
    def start():
        session_id = request.args.get("sessionId", "")
        authorize(session_id)
        editor_id = secrets.token_urlsafe(24)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("DELETE FROM editor_sessions WHERE id = ?", (session.get("editor_id"),))
            db.execute("INSERT INTO editor_sessions (id, portal_id) VALUES (?, ?)", (editor_id, session_id))
        session.clear()
        session["editor_id"] = editor_id
        return redirect(url_for("index"), code=303)

    @app.get("/")
    def index():
        player = authorize_current()
        return editor_page(player)

    def editor_page(player, error=None):
        csrf = session.setdefault("csrf", secrets.token_urlsafe(24))
        return render_template("editor.html", player=player, csrf=csrf,
                               fields=request.form, error=error,
                               missions=[mission for mission, _ in catalog.all()]), 400 if error else 200

    @app.post("/missions")
    def add_mission():
        csrf = request.form.get("csrf", "")
        expected = session.get("csrf", "")
        if not expected or not csrf.isascii() or not secrets.compare_digest(csrf, expected):
            abort(400)
        player = authorize_current()
        try:
            rounds = json.loads(request.form.get("rounds", ""))
            number = catalog.add(request.form.get("name", "").strip(),
                                 request.form.get("description", "").strip(), rounds)
        except json.JSONDecodeError:
            return editor_page(player, "Проверь формат JSON в списке раундов.")
        except ValueError as error:
            return editor_page(player, str(error))
        flash(f"Миссия №{number} добавлена в игру.")
        return redirect(url_for("index"), code=303)

    @app.get("/missions.json")
    def missions():
        authorize_current()
        records = [mission for mission, _ in catalog.all()]
        if request.args.get("format") == "editor":
            records = [{"idMission": item["MissionId"], "NameMission": item["NameMission"],
                        "DescriptionMission": item["DescriptionMission"]} for item in records]
        return records

    @app.get("/example.json")
    def example():
        authorize_current()
        return catalog.get(1)[1]

    @app.get("/words.json")
    def words():
        authorize_current()
        return catalog.words

    return app


app = create_app()

if __name__ == "__main__":
    app.run(port=8082)
