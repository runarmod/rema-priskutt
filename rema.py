"""Activates REMA 1000 "Personlige Priskutt" and posts them to Discord.

rema.py login   log in once (interactive)
rema.py check   check now, activate anything waiting, report new deals
rema.py run     keep running and check on a schedule (default)
"""

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import sys
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

AUTH = "https://auth.id.reitanhub.no"
API = "https://apiv2.rema.no/app"
CLIENT_ID = "yh5JSburNiTWpprqNwrv4Qr28dUHEdXv"  # the REMA app's public client id
REDIRECT = "https://auth.id.reitanhub.no/ios/no.rema.bella/callback"
AUDIENCE = "https://id-prod.reitanhub.no"
IMAGE_HOSTS = {"rema.papirfly.no", "bellamediaprod.blob.core.windows.net"}
APP_VERSION = os.environ.get("REMA_APP_VERSION") or "5.0.9.1335"
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DATA = Path(os.environ.get("DATA_DIR", "/data"))
OSLO = ZoneInfo("Europe/Oslo")
UA = "rema-priskutt/1.0"
MAX_IMAGE = 5_000_000


class LoginNeeded(Exception):
    pass


class Failed(Exception):
    pass


def log(msg):
    print(datetime.now(OSLO).strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---------- storage ----------
def load(name):
    try:
        return json.loads((DATA / name).read_text("utf-8"))
    except FileNotFoundError:
        return {}


def save(name, value):
    """Write atomically: a half-written token file would mean logging in again."""
    tmp = DATA / (name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, DATA / name)


@contextlib.contextmanager
def locked():
    """Login tokens are single-use, so two processes must never renew at once."""
    DATA.mkdir(parents=True, exist_ok=True)
    with open(DATA / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


# ---------- http ----------
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # never forward the login token elsewhere
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def http(method, url, headers=None, body=None, limit=20_000_000):
    """Return (status, bytes). Network trouble raises Failed."""
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": UA, **(headers or {})})
    try:
        with OPENER.open(req, timeout=30) as r:
            data = r.read(limit + 1)
            if len(data) > limit:
                raise Failed(f"The answer from {urlsplit(url).hostname} was too large")
            return r.status, data
    except urllib.error.HTTPError as e:
        return e.code, e.read(limit)
    except OSError as e:
        raise Failed(f"Could not reach {urlsplit(url).hostname}: {getattr(e, 'reason', e)}") from None


def parse(data, what):
    try:
        return json.loads(data)
    except ValueError:
        raise Failed(f"{what} did not return valid JSON") from None


# ---------- login ----------
def store_tokens(answer):
    old = load("tokens.json")
    if not answer.get("access_token") or not (answer.get("refresh_token") or old.get("refresh_token")):
        raise Failed("The login server's answer had no usable token")
    tokens = {
        "access_token": answer["access_token"],
        "refresh_token": answer.get("refresh_token") or old["refresh_token"],
        "expires_at": time.time() + int(answer.get("expires_in", 3600)),
        "device_id": old.get("device_id") or str(uuid.uuid4()).upper(),
    }
    save("tokens.json", tokens)
    return tokens


def token_request(fields):
    status, data = http(
        "POST",
        AUTH + "/oauth/token",
        {"Content-Type": "application/json"},
        json.dumps({"client_id": CLIENT_ID, **fields}).encode(),
    )
    if status == 200:
        return store_tokens(parse(data, "The login server"))
    try:
        reason = json.loads(data).get("error")
    except (ValueError, AttributeError):
        reason = None
    if reason in ("invalid_grant", "unauthorized_client", "access_denied", "login_required"):
        raise LoginNeeded(f"REMA no longer accepts the saved login ({reason})")
    raise Failed(f"The login server answered {status} ({reason or 'no reason given'})")


def tokens(force=False):
    t = load("tokens.json")
    if not t.get("refresh_token"):
        raise LoginNeeded("Not logged in yet")
    if force or t["expires_at"] - time.time() < 300:
        t = token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
    return t


def login():
    b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    verifier, state = b64(secrets.token_bytes(32)), b64(secrets.token_bytes(32))
    print("\n1. Open this address in a browser ON A COMPUTER (on the phone it opens the REMA app):\n")
    print(
        AUTH
        + "/authorize?"
        + urlencode(
            {
                "client_id": CLIENT_ID,
                "response_type": "code",
                "redirect_uri": REDIRECT,
                "audience": AUDIENCE,
                "scope": "openid offline_access",
                "state": state,
                "nonce": b64(secrets.token_bytes(32)),
                "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
                "code_challenge_method": "S256",
            }
        )
    )
    print("\n2. Log in with Vipps. You end on a blank page or an error page. That is expected.")
    print("3. Copy the whole address of that page from the address bar and paste it here.\n")
    try:
        address = input("Address: ")
    except EOFError:
        raise Failed("Nothing was pasted. With docker exec, remember -it") from None
    q = parse_qs(urlsplit(address.strip()).query)
    if "error" in q:
        raise Failed(f"The login failed: {q.get('error_description', q['error'])[0]}")
    if "code" not in q:
        raise Failed("That address has no login code in it. It should contain 'callback?code='. Run login again.")
    if q.get("state") != [state]:
        raise Failed("That address is from another login attempt. Run login again and use the new link.")
    with locked():  # only now: an abandoned login must not block the scheduled checks
        try:
            token_request(
                {
                    "grant_type": "authorization_code",
                    "code": q["code"][0],
                    "code_verifier": verifier,
                    "redirect_uri": REDIRECT,
                }
            )
        except LoginNeeded:
            raise Failed("The login code was rejected. It is short-lived, so run login again.") from None
        s = load("state.json")
        s.pop("problem", None)
        s.pop("failures", None)
        save("state.json", s)
        log("Logged in.")
        return guarded_check()


# ---------- REMA ----------
def phone(access_token):
    try:
        p = access_token.split(".")[1]
        n = str(json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))).get("R_Phone_number") or "")
    except (IndexError, ValueError, AttributeError):
        return None
    n = "".join(c for c in n if c.isdigit())
    return "+47" + n if len(n) == 8 else "+" + n if n else None


def rema(method, path, body=None, accept="application/json"):
    for attempt in (0, 1):
        t = tokens(force=attempt == 1)
        headers = {
            "Authorization": "Bearer " + t["access_token"],
            "Accept": accept,
            "Accept-Language": "no",
            "X-App": "Bella",
            "X-Platform": "iOS",
            "X-App-Version": APP_VERSION,
            "X-Device-ID": t["device_id"],
            "X-Correlation-ID": str(uuid.uuid4()).upper(),
        }
        if number := phone(t["access_token"]):
            headers["X-Mobile-NR"] = number
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        status, data = http(method, API + path, headers, None if body is None else json.dumps(body).encode())
        if status != 401:
            break
    if status == 401:
        raise LoginNeeded("REMA rejected the login")
    if not 200 <= status < 300:
        raise Failed(f"REMA answered {status} to {method} {path.partition('?')[0]}")
    return data


def get_offers():
    d = parse(rema("GET", "/v1/bella/offers/v2/available-offers"), "The deal list")
    if (
        not isinstance(d, dict)
        or not isinstance(d.get("offers"), list)
        or not isinstance(d.get("nonactivatedoffers"), list)
    ):
        raise Failed("The deal list has a new format, so the script needs an update")
    now = time.time() * 1000
    waiting = [o for o in d["nonactivatedoffers"] if o.get("stop", now + 1) > now]
    active = [o for o in d["offers"] if (o.get("type") or {}).get("code") == "ppk" and o.get("stop", 0) > now]
    return waiting, active


def picture(offer):
    """The deal's own picture, otherwise a lookup by barcode, otherwise None."""

    def kind(b):
        if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
            return "webp"
        if b[:8] == b"\x89PNG\r\n\x1a\n":
            return "png"
        if b[:3] == b"\xff\xd8\xff":
            return "jpg"

    url = urlsplit(offer.get("dutyText") or "")
    if url.scheme == "https" and url.hostname in IMAGE_HOSTS:
        with contextlib.suppress(Failed):
            status, data = http("GET", url.geturl(), limit=MAX_IMAGE)
            if status == 200 and kind(data):
                return data, kind(data)
    for gtin in (offer.get("gtins") or [])[:3]:
        with contextlib.suppress(Failed, LoginNeeded):  # a missing picture must not stop the message
            data = rema(
                "GET",
                "/papirfly/getproductimg?" + urlencode({"gtin": gtin, "quality": 6, "webpformat": "true"}),
                accept="*/*",
            )
            if len(data) <= MAX_IMAGE and kind(data):
                return data, kind(data)
    return None


# ---------- Discord ----------
def discord(content, embeds=(), files=()):
    if not WEBHOOK:
        raise Failed("DISCORD_WEBHOOK_URL is not set")
    boundary = uuid.uuid4().hex
    payload = {"username": "REMA 1000", "content": content, "embeds": list(embeds), "allowed_mentions": {"parse": []}}
    parts = [("payload_json", None, "application/json", json.dumps(payload).encode())]
    parts += [
        (f"files[{i}]", name, "image/" + name.rsplit(".")[-1].replace("jpg", "jpeg"), data)
        for i, (name, data) in enumerate(files)
    ]
    body = b""
    for field, name, ctype, data in parts:
        extra = f'; filename="{name}"' if name else ""
        body += (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"{extra}\r\n'
                f"Content-Type: {ctype}\r\n\r\n"
            ).encode()
            + data
            + b"\r\n"
        )
    body += f"--{boundary}--\r\n".encode()
    for _ in range(3):
        status, data = http("POST", WEBHOOK, {"Content-Type": f"multipart/form-data; boundary={boundary}"}, body)
        if status != 429:
            break
        try:
            wait = float(json.loads(data).get("retry_after", 2))
        except (ValueError, TypeError, AttributeError):
            wait = 2
        time.sleep(min(wait, 30))
    if not 200 <= status < 300:
        raise Failed(f"Discord answered {status}")


def day(ms):
    d = datetime.fromtimestamp(ms / 1000, OSLO)
    return f"{d:%A} {d.day} {d:%B}"


def percent(o):
    v = o.get("value")
    return f"{v:g}%" if isinstance(v, (int, float)) else "Price cut"


def report(offers, state):
    offers = sorted(offers, key=lambda o: -(o.get("value") or 0))
    for i in range(0, len(offers), 10):  # Discord allows 10 cards per message
        group, embeds, files = offers[i : i + 10], [], []
        for n, o in enumerate(group):
            card = {"title": f"{percent(o)} {o.get('desc', '')}"[:256], "color": 0x0B4A9E}
            unit = o.get("productUnit") or ""
            if unit and not unit.startswith("Trykk for"):
                card["description"] = unit[:300]
            if pic := picture(o):
                name = f"deal{n}.{pic[1]}"
                files.append((name, pic[0]))
                card["thumbnail"] = {"url": f"attachment://{name}"}
            embeds.append(card)
        s = "" if len(offers) == 1 else "s"
        text = f"🛒 **{len(offers)} price cut{s} activated**\nValid until {day(min(o['stop'] for o in offers))}"
        discord(text if i == 0 else "", embeds, files)
        state.setdefault("reported", {}).update({str(o["code"]): o["stop"] for o in group})
        save("state.json", state)


# ---------- the check ----------
def check():
    state = load("state.json")
    waiting, active = get_offers()
    if waiting:
        log(f"Activating {len(waiting)}: " + ", ".join(str(o.get("desc")) for o in waiting))
        codes = [str(o["code"]) for o in waiting]
        rema("POST", "/v1/bella/offers/activate", codes)
        waiting, active = get_offers()  # trust the list, not the status code
        if left := [o for o in waiting if str(o["code"]) in codes]:
            log("Still waiting after activation: " + ", ".join(str(o.get("desc")) for o in left))
    now = time.time() * 1000
    state["reported"] = {c: stop for c, stop in state.get("reported", {}).items() if stop > now}
    new = [o for o in active if str(o["code"]) not in state["reported"]]
    if new:
        report(new, state)
        log(f"Reported {len(new)} deals to Discord.")
    else:
        log(f"Nothing new ({len(active)} active).")
    save("state.json", state)
    if waiting:
        raise Failed("REMA accepted the request, but some deals are still not active")


def has_deals(state):
    return any(stop > time.time() * 1000 for stop in state.get("reported", {}).values())


def guarded_check():
    """One check. Problems are reported to Discord once, not every time."""
    problem = None
    try:
        check()
    except LoginNeeded as e:
        problem = f"{e}. Run the login command again."
        urgent = True
    except Failed as e:
        problem, urgent = str(e), False
    except Exception as e:  # noqa: BLE001 - the loop must survive, and the user must hear about it
        traceback.print_exc()
        problem, urgent = f"Unexpected error ({type(e).__name__}). See the container log.", False
    state = load("state.json")
    state["last_check"] = time.time()
    if problem:
        log("PROBLEM: " + problem)
        state["failures"] = state.get("failures", 0) + 1
        if (urgent or state["failures"] >= 3) and state.get("problem") != problem:
            with contextlib.suppress(Failed):
                discord(
                    f"⚠️ **REMA script needs attention**\n{problem}\n"
                    "Until it is fixed, activate the deals in the REMA app."
                )
                state["problem"] = problem
    else:
        state["failures"] = 0
        state.pop("problem", None)
        now = datetime.now(OSLO)
        sunday = str((now - timedelta(days=(now.weekday() + 1) % 7)).date())
        if now.weekday() == 0 and now.hour >= 12 and not has_deals(state) and state.get("no_deals_note") != sunday:
            with contextlib.suppress(Failed):
                discord("📭 No personal price cuts from REMA so far this week. I'll keep checking.")
                state["no_deals_note"] = sunday
    save("state.json", state)
    return problem is None


def due(state, now):
    """Hourly from Sunday 00:10 until the new deals are in, otherwise every 6 hours."""
    last = datetime.fromtimestamp(state.get("last_check", 0), OSLO)
    if now.weekday() == 6 and not has_deals(state):
        start = now.replace(hour=0, minute=10, second=0, microsecond=0)
        if now >= start and (last < start or now.timestamp() - last.timestamp() >= 3600):
            return True
    return now.timestamp() - last.timestamp() >= 6 * 3600


def run():
    log("Started.")
    told = False
    while True:
        with locked():
            if not load("tokens.json").get("refresh_token"):
                if not told:
                    log("Not logged in yet. Waiting for the login command.")
                    told = True
            elif due(load("state.json"), datetime.now(OSLO)):
                guarded_check()
        time.sleep(60)


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "run":
        run()
    elif command == "login":
        if not WEBHOOK:
            raise Failed("DISCORD_WEBHOOK_URL is not set. Put it in .env first")
        return 0 if login() else 1
    elif command == "check":
        with locked():
            return 0 if guarded_check() else 1
    else:
        print(__doc__)
        return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Failed as e:
        log(f"PROBLEM: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
