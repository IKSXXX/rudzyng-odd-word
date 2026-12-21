import json
import os
import random
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for

from catalog import Catalog, database_path, load_json
from portal import PORTAL_URL, Portal, PortalError, valid_session_id


HINT_LIMIT = 3


def new_game(mission_id, rounds):
    orders = []
    for puzzle in rounds:
        order = puzzle["options"].copy()
        random.shuffle(order)
        orders.append(order)
    return {
        "id": secrets.token_urlsafe(16), "mission": mission_id, "orders": orders, "index": 0,
        "correct": 0, "hints": 0, "shown_hint": False, "choice": None, "results": {},
        "started": time.time(), "seconds": None, "result": False, "sync": "pending",
    }


def required_correct(round_count):
    return (3 * round_count + 4) // 5


def record_key(mission_id, round_count):
    return f"{mission_id}:{round_count}"


def earned_points(game):
    if game["correct"] < required_correct(len(game["orders"])):
        return 0
    if game["hints"] == HINT_LIMIT:
        return 1
    if game["hints"] or game["correct"] < len(game["orders"]):
        return 2
    return 3


def create_app(test_config=None, portal_client=None):
    app = Flask(__name__)
    key = os.getenv("RUDZYNG_API_KEY", "")
    app.config.from_mapping(
        SECRET_KEY=os.getenv("RUDZYNG_SECRET_KEY"),
        DATABASE=database_path(),
        SESSION_COOKIE_NAME="rudzyng_odd_word", SESSION_COOKIE_SECURE=bool(key),
        SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=16 * 1024,
    )
    if test_config:
        app.config.update(test_config)

    labels = load_json("labels.json")
    portal = portal_client or Portal(os.getenv("RUDZYNG_API_URL", PORTAL_URL), key)
    portal_enabled = bool(key or portal_client)

    database = app.config["DATABASE"]
    catalog = Catalog(database)
    if not app.config["SECRET_KEY"]:
        app.config["SECRET_KEY"] = catalog.session_secret("game")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS players (id TEXT PRIMARY KEY, state TEXT NOT NULL)")

    @contextmanager
    def state(write=False):
        browser_id = session.setdefault("browser_id", secrets.token_urlsafe(24))
        db = sqlite3.connect(database)
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM players WHERE id = ?", (browser_id,)).fetchone()
            data = json.loads(row[0]) if row else {"portal_id": None, "player": None, "game": None}
            yield data
            if write:
                db.execute("INSERT OR REPLACE INTO players (id, state) VALUES (?, ?)",
                           (browser_id, json.dumps(data, ensure_ascii=False)))
                db.commit()
        finally:
            db.close()

    def save_result():
        with state(write=True) as data:
            game = data["game"]
            if not (game and game["result"] and data["portal_id"] and data["player"] and
                    game["sync"] == "pending"):
                return
            game["sync"] = "sending"
            submission = (data["portal_id"], game["mission"], earned_points(game), game["seconds"])
            game_id = game["id"]
        try:
            portal.points(*submission)
            outcome = "saved"
        except PortalError as error:
            app.logger.warning("Rudzyng score: %s", error)
            outcome = "unknown"
        updated_player = None
        if outcome == "saved":
            try:
                updated_player = portal.player(submission[0])
            except PortalError as error:
                app.logger.warning("Rudzyng profile refresh: %s", error)
        with state(write=True) as data:
            if data["game"] and data["game"]["id"] == game_id:
                data["game"]["sync"] = outcome
            if updated_player and data["portal_id"] == submission[0] and data["player"]:
                current_id = data["player"].get("user_id")
                if current_id is None or current_id == updated_player.get("user_id"):
                    data["player"] = updated_player

    @app.after_request
    def response_headers(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; img-src 'self'; script-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'self' " + PORTAL_URL
        )
        return response

    @app.before_request
    def protect_forms():
        if request.method == "POST":
            sent = request.form.get("csrf", "")
            expected = session.get("csrf")
            if not expected or not sent.isascii() or not secrets.compare_digest(sent, expected):
                abort(400)

    @app.get("/start")
    def start():
        portal_id = request.args.get("sessionId", "")
        if portal_id and not valid_session_id(portal_id):
            abort(400)
        if not (portal_enabled and portal_id):
            with state(write=True) as data:
                if data["portal_id"]:
                    data.update(portal_id=None, player=None, game=None)
            if portal_id:
                flash("Интеграция с «Рудзынгом» пока не настроена. Можно играть гостем.")
            return redirect(url_for("index"), code=303)
        try:
            player = portal.player(portal_id)
        except PortalError as error:
            app.logger.warning("Rudzyng session: %s", error)
            flash("Связь с порталом недоступна. Можно играть в гостевом режиме.")
            player = None
        with state(write=True) as data:
            if data["portal_id"] != portal_id:
                data["game"] = None
            data.update(portal_id=portal_id, player=player)
        return redirect(url_for("index"), code=303)

    @app.get("/")
    def index():
        with state() as data:
            return page("missions", data)

    @app.get("/missions.json")
    def mission_list():
        return [mission for mission, _ in catalog.all()]

    @app.post("/language")
    def set_language():
        language = request.form.get("language")
        if language not in {"ru", "os"}:
            abort(400)
        session["language"] = language
        return redirect(url_for("play" if request.form.get("view") == "play" else "index"), code=303)

    @app.post("/missions/<int:mission_id>")
    def begin(mission_id):
        entry = catalog.get(mission_id)
        if not entry:
            abort(404)
        session.permanent = True
        with state(write=True) as data:
            data["game"] = new_game(mission_id, entry[1])
        return redirect(url_for("play"), code=303)

    @app.get("/play")
    def play():
        with state() as data:
            if not data["game"]:
                return redirect(url_for("index"))
            return page("play", data)

    @app.post("/turn")
    def turn():
        action = request.form.get("action")
        with state(write=True) as data:
            game = data["game"]
            if not game or game["result"]:
                return redirect(url_for("play"), code=303)
            if (request.form.get("game") != game["id"] or
                    request.form.get("round", type=int) != game["index"]):
                return redirect(url_for("play"), code=303)
            entry = catalog.get(game["mission"])
            if not entry:
                abort(404)
            puzzle = entry[1][game["index"]]
            if action == "hint" and game["choice"] is None:
                if not game["shown_hint"] and game["hints"] < HINT_LIMIT:
                    game["hints"] += 1
                    game["shown_hint"] = True
            elif action == "answer" and game["choice"] is None:
                choice = request.form.get("word")
                if choice not in game["orders"][game["index"]]:
                    abort(400)
                game["choice"] = choice
                correct = choice == puzzle["answer"]
                game["correct"] += int(correct)
                game.setdefault("results", {})[str(game["index"])] = correct
                if game["index"] + 1 == len(game["orders"]):
                    game["seconds"] = max(0, round(time.time() - game["started"]))
            elif action == "advance" and game["choice"] is not None:
                if game["index"] + 1 == len(game["orders"]):
                    game["result"] = True
                    records = data.setdefault("records", {})
                    key = record_key(game["mission"], len(game["orders"]))
                    previous_record = records.get(key, -1)
                    game["new_record"] = game["correct"] > previous_record
                    records[key] = max(previous_record, game["correct"])
                else:
                    game.update(index=game["index"] + 1, choice=None, shown_hint=False)
        save_result()
        return redirect(url_for("play"), code=303)

    @app.post("/portal/login")
    def login():
        with state() as data:
            game = data["game"]
            portal_id = data["portal_id"]
            if not (portal_enabled and portal_id and game and game["result"]):
                abort(400)
            if data["player"]:
                return redirect(url_for("play"), code=303)
            game_id = game["id"]
        login_name = request.form.get("login", "").strip()
        password = request.form.get("password", "")
        if not (0 < len(login_name) <= 256 and 0 < len(password) <= 1024):
            abort(400)
        try:
            player = portal.login(portal_id, login_name, password)
        except PortalError as error:
            app.logger.warning("Rudzyng login: %s", error)
            flash("Не удалось связаться с порталом. Результат доступен на этой странице.")
            return redirect(url_for("play"), code=303)
        if not player:
            flash("Портал не подтвердил данные для входа.")
        else:
            with state(write=True) as data:
                if data["portal_id"] != portal_id or not data["game"] or data["game"]["id"] != game_id:
                    return redirect(url_for("play"), code=303)
                data["player"] = player
            save_result()
        return redirect(url_for("play"), code=303)

    def page(view, data):
        game = data["game"]
        entries = {mission["MissionId"]: (mission, puzzles) for mission, puzzles in catalog.all()}
        current = entries.get(game["mission"]) if game else None
        if game and not current:
            if view == "play":
                abort(404)
            game = None
        puzzle = current[1][game["index"]] if game else None
        glossary = dict.fromkeys(word for order in game["orders"] for word in order) if game else ()
        records = data.get("records", {})
        round_counts = {number: len(puzzles) for number, (_, puzzles) in entries.items()}
        mission_records = {number: records.get(record_key(number, count)) for number, count in round_counts.items()}
        game_record = records.get(record_key(game["mission"], len(game["orders"]))) if game else None
        return render_template("game.html", view=view, game=game, puzzle=puzzle,
                               player=data["player"], linked=bool(data["portal_id"]), words=catalog.words,
                               missions=[mission for mission, _ in entries.values()], mission=current[0] if game else None,
                               points=earned_points(game) if game else 0, hint_limit=HINT_LIMIT, glossary=glossary,
                               mission_records=mission_records, game_record=game_record,
                               round_counts=round_counts,
                               required_correct=required_correct, language=session.get("language", "os"),
                               labels=labels, csrf=session.setdefault("csrf", secrets.token_urlsafe(24)),
                               register_url=PORTAL_URL + "/Account/Register")

    return app


app = create_app()

if __name__ == "__main__":
    app.run(port=8080)
