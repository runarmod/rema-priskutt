import base64
import fcntl
import json
import re
import time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

import rema

WEBP = b"RIFF\0\0\0\0WEBPxxxx"
STOP = int((time.time() + 5 * 86400) * 1000)
PPK = {"code": "ppk"}
DEALS = [
    {
        "code": "1",
        "desc": "Cola",
        "value": 30.0,
        "stop": STOP,
        "type": PPK,
        "dutyText": "https://bellamediaprod.blob.core.windows.net/a.webp",
    },
    {"code": "2", "desc": "Pizza", "value": 25.0, "stop": STOP, "type": PPK, "gtins": ["7039010566247"]},
    {"code": "3", "desc": "Kesam", "value": 12.5, "stop": STOP, "type": PPK, "dutyText": "https://evil.example/x"},
]


class World:
    """Stands in for REMA, the login server, the picture host and Discord."""

    def __init__(self):
        self.refresh_token = "r0"
        self.access_token = None
        self.active = self.activation_broken = False
        self.activations, self.messages, self.picture_headers = [], [], []
        self.rema_status, self.picture_status = 200, 200
        self.discord_failures = self.renewals = 0

    def http(self, method, url, headers=None, body=None, limit=0):
        headers, body = headers or {}, body or b""
        if url == rema.WEBHOOK:
            if self.discord_failures:
                self.discord_failures -= 1
                return 500, b""
            payload = re.search(rb"application/json\r\n\r\n(.*?)\r\n--", body, re.DOTALL)
            assert payload
            self.messages.append((json.loads(payload[1]), body.count(b"filename=")))
            return 204, b""
        if url == rema.AUTH + "/oauth/token":
            return self.token(json.loads(body))
        if urlsplit(url).hostname in rema.IMAGE_HOSTS:
            self.picture_headers.append(headers)
            return 200, WEBP
        assert url.startswith(rema.API), f"unexpected request to {url}"
        if headers["Authorization"] != f"Bearer {self.access_token}":
            return 401, b""
        if self.rema_status != 200:
            return self.rema_status, b""
        if "getproductimg" in url:
            return self.picture_status, WEBP
        if method == "POST":
            self.activations.append(json.loads(body))
            self.active = not self.activation_broken
            return 200, b"{}"
        waiting = [{k: d[k] for k in ("code", "desc", "value", "stop")} for d in DEALS]
        other = {"code": "x", "type": {"code": "def"}, "stop": STOP}
        offers = [other, *DEALS] if self.active else [other]
        return 200, json.dumps({"offers": offers, "nonactivatedoffers": [] if self.active else waiting}).encode()

    def token(self, fields):
        if fields["grant_type"] == "refresh_token" and fields["refresh_token"] != self.refresh_token:
            return 403, b'{"error": "invalid_grant"}'
        self.renewals += 1
        self.refresh_token = f"r{self.renewals}"
        claims = json.dumps({"R_Phone_number": "+4740000000", "n": self.renewals}).encode()
        self.access_token = f"h.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.s"
        answer = {"access_token": self.access_token, "refresh_token": self.refresh_token, "expires_in": 5400}
        return 200, json.dumps(answer).encode()


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World()
    monkeypatch.setattr(rema, "DATA", tmp_path)
    monkeypatch.setattr(rema, "WEBHOOK", "https://discord.test/webhook")
    monkeypatch.setattr(rema, "http", w.http)
    log_in()
    return w


def log_in(refresh_token="r0", expires_in=0):
    rema.save(
        "tokens.json",
        {
            "access_token": "old",
            "refresh_token": refresh_token,
            "expires_at": time.time() + expires_in,
            "device_id": "D",
        },
    )


def text(world, i=0):
    return world.messages[i][0]["content"]


def test_activates_and_reports_once(world):
    assert rema.guarded_check()
    assert rema.guarded_check()
    assert world.activations == [["1", "2", "3"]]
    [(message, pictures)] = world.messages
    assert message["content"].startswith("🛒 **3 price cuts activated**")
    assert [e["title"] for e in message["embeds"]] == ["30% Cola", "25% Pizza", "12.5% Kesam"]
    assert ["thumbnail" in e for e in message["embeds"]] == [True, True, False]
    assert pictures == 2


def test_login_is_not_sent_to_the_picture_host(world):
    rema.guarded_check()
    assert world.picture_headers == [{}]


def test_renewed_login_is_saved_privately(world):
    rema.guarded_check()
    assert rema.load("tokens.json")["refresh_token"] == world.refresh_token != "r0"
    assert (rema.DATA / "tokens.json").stat().st_mode & 0o777 == 0o600


def test_reports_deals_activated_in_the_app(world):
    world.active = True
    rema.guarded_check()
    assert not world.activations
    assert len(world.messages) == 1


def test_renews_when_rema_rejects_an_unexpired_token(world):
    log_in(expires_in=5000)
    assert rema.guarded_check()
    assert world.renewals == 1


def test_dead_login_warns_once(world):
    log_in("dead")
    assert not rema.guarded_check()
    assert not rema.guarded_check()
    assert len(world.messages) == 1
    assert "login" in text(world)


def test_outage_warns_after_three_failures_then_recovers(world):
    world.rema_status = 500
    for expected in (0, 0, 1, 1):
        rema.guarded_check()
        assert len(world.messages) == expected
    world.rema_status = 200
    assert rema.guarded_check()
    assert "activated" in text(world, 1)


def test_message_is_retried_when_discord_is_down(world):
    world.discord_failures = 1
    assert not rema.guarded_check()
    assert rema.guarded_check()
    assert len(world.messages) == len(world.activations) == 1


def test_activation_without_effect_is_a_problem(world):
    world.activation_broken = True
    assert not rema.guarded_check()


@pytest.mark.parametrize("status", [401, 404, 500])
def test_message_is_sent_without_a_picture_that_fails(world, status):
    world.picture_status = status
    assert rema.guarded_check()
    [(message, pictures)] = world.messages
    assert len(message["embeds"]) == 3
    assert pictures == 1


@pytest.mark.parametrize("right_state", [True, False])
def test_login(world, monkeypatch, capsys, right_state):
    def paste(_prompt):
        with open(rema.DATA / "lock", "w") as f:  # scheduled checks can still run while we wait
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        link = re.search(r"https://\S+/authorize\S+", capsys.readouterr().out)
        assert link
        state = parse_qs(urlsplit(link[0]).query)["state"][0]
        return f"{rema.REDIRECT}?code=CODE&state={state if right_state else 'other'}"

    monkeypatch.setattr("builtins.input", paste)
    if right_state:
        assert rema.login()
        assert world.renewals == 1
        assert "activated" in text(world)
    else:
        with pytest.raises(rema.Failed):
            rema.login()
        assert world.renewals == 0


def test_login_without_a_terminal(world, monkeypatch):
    def no_terminal(_prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_terminal)
    with pytest.raises(rema.Failed, match="-it"):
        rema.login()


@pytest.mark.parametrize(
    ("last", "now", "expected"),
    [
        ("2026-12-26 20:00", "2026-12-26 23:50", False),
        ("2026-12-26 20:00", "2026-12-27 00:05", False),
        ("2026-12-26 23:00", "2026-12-27 00:10", True),  # Sunday
        ("2026-12-27 00:10", "2026-12-27 00:50", False),
        ("2026-12-27 00:10", "2026-12-27 01:10", True),
        ("2026-12-29 00:00", "2026-12-29 05:00", False),
        ("2026-12-29 00:00", "2026-12-29 06:00", True),
    ],
)
def test_schedule(last, now, expected):
    at = [datetime.fromisoformat(t).replace(tzinfo=rema.OSLO) for t in (last, now)]
    assert rema.due({"last_check": at[0].timestamp()}, at[1]) is expected
