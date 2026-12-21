import json
import os
import re
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from portal import Portal, PortalError


def hidden(page, name):
    return re.search(r'name="' + name + r'" value="([^"]+)"', page).group(1)


class CaptureHttp:
    def __init__(self):
        self.calls = []
        self.bodies = iter((b'{"UserId":42,"Name":"Player","Points":10}', b'{}',
                            b'{"userId":"42","name":"Player","points":10}', b''))

    def open(self, request, timeout):
        self.calls.append((request.get_method(), request.full_url, dict(request.header_items()),
                           json.loads(request.data) if request.data else None))
        return BytesIO(next(self.bodies))


class FakePortal:
    def __init__(self):
        self.profiles = {"player": {"user_id": "42", "name": "Player", "points": 10},
                         "teacher": {"user_id": "7", "name": "Teacher", "points": 0}}
        self.submissions = []
        self.fail_score = False

    def player(self, session_id):
        return self.profiles.get(session_id)

    def login(self, session_id, login, password):
        if (login, password) == ("tester", "test-password"):
            self.profiles[session_id] = dict(self.profiles["player"])
            return self.profiles[session_id]

    def points(self, session_id, mission_id, points, seconds):
        self.submissions.append((session_id, mission_id, points, seconds))
        if self.fail_score:
            raise PortalError("Test: ambiguous score response")
        profile = self.profiles[session_id]
        self.profiles[session_id] = {**profile, "points": profile["points"] + points}


class ApiContractTest(unittest.TestCase):
    def test_http_paths_key_and_json(self):
        portal = Portal("https://portal.example", "test-api-key")
        portal.opener = CaptureHttp()
        self.assertEqual(portal.player("player"), {"user_id": "42", "name": "Player", "points": 10})
        self.assertIsNone(portal.player("guest"))
        self.assertEqual(portal.login("guest", "tester", "test-password")["user_id"], "42")
        portal.points("guest", 1, 0, 15)
        calls = portal.opener.calls
        self.assertEqual([(method, url) for method, url, _, _ in calls], [
            ("GET", "https://portal.example/api/sessions/player"),
            ("GET", "https://portal.example/api/sessions/guest"),
            ("POST", "https://portal.example/api/account/login"),
            ("POST", "https://portal.example/api/sessions/guest/points"),
        ])
        for _, _, headers, payload in calls:
            self.assertEqual(headers["X-api-key"], "test-api-key")
            if payload is not None:
                self.assertEqual(headers["Content-type"], "application/json")
        self.assertEqual(calls[2][3], {"sessionId": "guest", "login": "tester", "password": "test-password"})
        self.assertEqual(calls[3][3], {"missionId": 1, "points": 0, "deltaTime": 15})


class GameAndEditorTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.portal = FakePortal()
        database = str(Path(temporary.name) / "game.sqlite3")
        with patch.dict(os.environ, {"RUDZYNG_DATABASE": database, "RUDZYNG_API_KEY": "",
                                     "RUDZYNG_SECRET_KEY": "", "RUDZYNG_API_URL": "https://portal.example"}):
            import edit
            import server
            from catalog import load_json
            config = {"TESTING": True, "DATABASE": database}
            self.game = server.create_app(config, self.portal).test_client()
            self.editor = edit.create_app({**config, "TEACHER_IDS": {"7"}}, self.portal).test_client()
            self.rounds = load_json("words.json")["rounds"]["1"]

    def play_mission(self, player, correct=True):
        home = self.game.get(f"/start?sessionId={player}", follow_redirects=True).get_data(as_text=True)
        csrf = hidden(home, "csrf")
        page = self.game.post("/missions/1", data={"csrf": csrf}, follow_redirects=True).get_data(as_text=True)
        for index, puzzle in enumerate(self.rounds):
            fields = {"csrf": csrf, "game": hidden(page, "game"), "round": index}
            answer = puzzle["answer"] if correct else next(w for w in puzzle["options"] if w != puzzle["answer"])
            self.game.post("/turn", data={**fields, "action": "answer", "word": answer})
            page = self.game.post("/turn", data={**fields, "action": "advance"},
                                  follow_redirects=True).get_data(as_text=True)
        self.assertIn("Миссия завершена", page)
        return csrf, page, fields

    def test_registered_player_score_and_total(self):
        _, page, fields = self.play_mission("player")
        self.assertIn("Баллы сохранены", page)
        self.assertIn("Всего на портале <strong>13</strong>", page)
        self.game.post("/turn", data={**fields, "action": "advance"})
        self.assertEqual(len(self.portal.submissions), 1)
        self.assertEqual(self.portal.submissions[0][:3], ("player", 1, 3))
        self.assertGreaterEqual(self.portal.submissions[0][3], 0)

    def test_guest_login_and_zero_point_completion(self):
        csrf, page, _ = self.play_mission("guest", correct=False)
        self.assertIn("сохранить результат", page)
        self.assertEqual(self.portal.submissions, [])
        login = {"csrf": csrf, "login": "tester", "password": "wrong"}
        wrong = self.game.post("/portal/login", data=login, follow_redirects=True).get_data(as_text=True)
        self.assertIn("Портал не подтвердил данные для входа", wrong)
        good = self.game.post("/portal/login", data={**login, "password": "test-password"},
                              follow_redirects=True).get_data(as_text=True)
        self.assertIn("Результат сохранён", good)
        self.assertEqual(self.portal.submissions[0][:3], ("guest", 1, 0))

    def test_ambiguous_score_response_is_not_replayed(self):
        self.portal.fail_score = True
        _, page, fields = self.play_mission("player")
        self.assertIn("Портал не подтвердил начисление", page)
        self.game.get("/play")
        self.game.post("/turn", data={**fields, "action": "advance"})
        self.assertEqual(len(self.portal.submissions), 1)

    def test_teacher_creates_mission_and_both_manifests(self):
        self.assertEqual(self.editor.get("/start?sessionId=player").status_code, 403)
        self.assertEqual(self.editor.get("/missions.json").status_code, 403)
        page = self.editor.get("/start?sessionId=teacher", follow_redirects=True).get_data(as_text=True)
        csrf = hidden(page, "csrf")
        form = {"csrf": csrf, "name": "Тестовая миссия", "description": "Контрольное задание",
                "rounds": json.dumps(self.rounds, ensure_ascii=False)}
        invalid = self.editor.post("/missions", data={**form, "rounds": "[]"})
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("Тестовая миссия", invalid.get_data(as_text=True))
        self.assertEqual(self.editor.post("/missions", data=form).status_code, 303)
        self.assertEqual(self.editor.post("/missions", data=form).status_code, 400)
        public = self.game.get("/missions.json").get_json()
        self.assertEqual(public[-1]["MissionId"], 4)
        self.assertEqual(self.editor.get("/missions.json?format=editor").get_json()[-1]["idMission"], 4)
        play = self.game.get("/").get_data(as_text=True)
        self.assertIn("Тестовая миссия", play)
        self.assertEqual(self.game.post("/missions/4", data={"csrf": hidden(play, "csrf")}).status_code, 303)
        del self.portal.profiles["teacher"]
        self.assertEqual(self.editor.get("/missions.json").status_code, 403)
