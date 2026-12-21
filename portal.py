import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PORTAL_URL = "https://xn--c1abjyms2d.xn--p1ai"


def valid_session_id(value):
    return (0 < len(value) <= 256 and value not in {".", ".."} and
            all(33 <= ord(character) <= 126 for character in value))


class PortalError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Portal:
    def __init__(self, base_url, api_key):
        url = urlsplit(base_url)
        if url.scheme != "https" or not url.netloc or url.username or url.query or url.fragment:
            raise ValueError("RUDZYNG_API_URL must be an HTTPS URL")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.opener = build_opener(NoRedirect())

    def _request(self, path, payload=None):
        if not self.api_key:
            raise PortalError("Developer key not configured")
        headers = {"Accept": "application/json", "X-API-Key": self.api_key}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = Request(self.base_url + path, headers=headers, data=data)
        try:
            with self.opener.open(req, timeout=5) as response:
                body = response.read(64 * 1024 + 1)
                if len(body) > 64 * 1024:
                    raise PortalError("Portal response exceeds the expected size")
                return body
        except HTTPError as error:
            error.close()
            raise PortalError(f"Portal returned HTTP {error.code}") from None
        except (URLError, OSError):
            raise PortalError("Portal request failed") from None

    @staticmethod
    def _player(raw):
        try:
            value = json.loads(raw) if raw else {}
        except (ValueError, UnicodeError):
            raise PortalError("Portal returned invalid JSON") from None
        if value is None or value == {}:
            return None
        if isinstance(value, dict):
            fields = {key.lower(): item for key, item in value.items()}
            user_id = fields.get("userid")
            name = fields.get("name")
            points = fields.get("points")
            if (type(user_id) in (str, int) and str(user_id).strip() and isinstance(name, str)
                    and (points is None or (type(points) is int and points >= 0))):
                return {"user_id": str(user_id), "name": name[:100], "points": points}
        raise PortalError("Portal returned an unexpected player response")

    def player(self, session_id):
        return self._player(self._request(f"/api/sessions/{quote(session_id, safe='')}"))

    def login(self, session_id, login, password):
        return self._player(self._request("/api/account/login", {
            "sessionId": session_id, "login": login, "password": password,
        }))

    def points(self, session_id, mission_id, points, seconds):
        self._request(f"/api/sessions/{quote(session_id, safe='')}/points", {
            "missionId": mission_id, "points": points, "deltaTime": seconds,
        })
