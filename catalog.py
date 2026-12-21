import json
import os
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEFAULT_DATABASE = ROOT / "instance" / "game.sqlite3"


def load_json(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def database_path():
    return os.getenv("RUDZYNG_DATABASE", str(DEFAULT_DATABASE))


class Catalog:
    def __init__(self, database):
        self.database = database
        content = load_json("words.json")
        rounds = content["rounds"]
        self.words = content["words"]
        self.built_in = {
            item["MissionId"]: (item, rounds[str(item["MissionId"])]) for item in load_json("missions.json")
        }
        Path(database).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("CREATE TABLE IF NOT EXISTS custom_missions ("
                       "id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, "
                       "rounds TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS app_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def session_secret(self, app_name):
        # Gunicorn workers need the same signing key even when no key is supplied at deployment.
        name = f"{app_name}_session_secret"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT OR IGNORE INTO app_settings (name, value) VALUES (?, ?)",
                       (name, secrets.token_hex(32)))
            return db.execute("SELECT value FROM app_settings WHERE name = ?", (name,)).fetchone()[0]

    @staticmethod
    def _mission(row):
        number, name, description, rounds = row
        return ({"MissionId": number, "NameMission": name, "DescriptionMission": description},
                json.loads(rounds))

    def all(self):
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute("SELECT id, name, description, rounds FROM custom_missions ORDER BY id").fetchall()
        return list(self.built_in.values()) + [self._mission(row) for row in rows]

    def get(self, mission_id):
        if mission_id in self.built_in:
            return self.built_in[mission_id]
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT id, name, description, rounds FROM custom_missions WHERE id = ?",
                             (mission_id,)).fetchone()
        return self._mission(row) if row else None

    def add(self, name, description, puzzles):
        if not (0 < len(name) <= 100 and 0 < len(description) <= 300):
            raise ValueError("Укажи название до 100 знаков и описание до 300 знаков.")
        if not isinstance(puzzles, list) or len(puzzles) != 16:
            raise ValueError("Миссия должна содержать 16 раундов.")
        for index, puzzle in enumerate(puzzles, start=1):
            self._validate_puzzle(puzzle, index)

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT id, name FROM custom_missions").fetchall()
            names = [entry["NameMission"] for entry, _ in self.built_in.values()] + [name for _, name in rows]
            if name.casefold() in {entry.casefold() for entry in names}:
                raise ValueError("Миссия с таким названием уже есть.")
            number = max([*self.built_in, *(number for number, _ in rows)]) + 1
            db.execute("INSERT INTO custom_missions (id, name, description, rounds) VALUES (?, ?, ?, ?)",
                       (number, name, description, json.dumps(puzzles, ensure_ascii=False)))
        return number

    def _validate_puzzle(self, puzzle, index):
        if not isinstance(puzzle, dict):
            raise ValueError(f"Раунд {index} должен быть объектом JSON.")
        direction = puzzle.get("direction", "")
        options = puzzle.get("options")
        theme = puzzle.get("theme")
        if direction not in ("", "to-ru", "to-digor"):
            raise ValueError(f"Раунд {index} содержит неизвестное направление перевода.")
        sizes = (4, 6) if direction else (4,)
        if (not isinstance(options, list) or len(options) not in sizes or
                not all(isinstance(word, str) and word in self.words for word in options) or
                len(set(options)) != len(options) or puzzle.get("answer") not in options):
            raise ValueError(f"Раунд {index} должен содержать разные слова из словаря и один правильный ответ.")
        if direction == "to-ru" and len({self.words[word] for word in options}) != len(options):
            raise ValueError(f"Раунд {index} содержит одинаковые русские варианты ответа.")
        if not isinstance(theme, str) or not theme.strip() or len(theme) > 100:
            raise ValueError(f"Укажи тему раунда {index} длиной до 100 знаков.")
