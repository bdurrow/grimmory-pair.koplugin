#!/usr/bin/env python3
"""Grimmory Kindle pairing service.

Set up KOReader on a Kindle without typing anything on the Kindle. The flow is the OAuth 2.0 Device
Authorization Grant (RFC 8628) pattern used by TVs:

1. The grimmory-pair KOReader plugin calls POST /pair/device and shows the short code it gets back.
2. Someone opens /pair on a phone, signs in with their Grimmory account and enters the code. An admin
   picks which reader the Kindle is for; anyone else pairs it for themselves. Then what to set up.
3. The service creates that reader's device logins through Grimmory's API (random passwords), and the
   plugin, polling POST /pair/token, receives them, writes KOReader's settings and confirms with
   POST /pair/ack. Until that confirmation (or two minutes) the same Kindle can fetch them again, so a
   reply lost on flaky Wi-Fi doesn't cost a second pairing.

Nothing is stored on disk. The password is used once to sign in and is never kept; the
Grimmory session token lives in memory for the length of the approval session. Pending pairings and
their generated credentials live in memory until the Kindle collects them or they expire.

Standard library only. Configuration is by environment variable, see Config below.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from xml.etree import ElementTree

log = logging.getLogger("grimmory-pair")

# RFC 8628 §6.1: a user code alphabet without vowels or easily confused characters.
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
ATOM = "{http://www.w3.org/2005/Atom}"


# ───────────────────────────── configuration ─────────────────────────────

@dataclass(frozen=True)
class Config:
    grimmory_url: str        # how this service reaches Grimmory's API
    device_server_url: str   # the Grimmory URL written into the Kindle's settings
    public_url: str          # this service's URL as the phone and the Kindle reach it
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    code_ttl: int = 600      # seconds a code stays valid
    poll_interval: int = 5   # seconds the plugin waits between polls
    session_ttl: int = 900   # seconds an admin approval session lasts
    approval_grace: int = 300  # seconds a code is kept alive, at least, once an admin has entered it
    redeliver_window: int = 120  # seconds the Kindle may fetch its settings again, unless it confirms sooner
    max_pending: int = 20    # pending pairings kept at once
    max_code_attempts: int = 5  # wrong codes per admin session

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)

        def url(name: str) -> str:
            value = env.get(name, "").strip().rstrip("/")
            if not re.match(r"^https?://", value):
                raise SystemExit(f"{name} must be an http(s) URL")
            return value

        return Config(
            grimmory_url=url("GRIMMORY_URL"),
            device_server_url=url("DEVICE_SERVER_URL"),
            public_url=url("PAIR_PUBLIC_URL"),
            listen_host=env.get("LISTEN_HOST", "0.0.0.0"),
            listen_port=int(env.get("LISTEN_PORT", "8080")),
            code_ttl=int(env.get("CODE_TTL", "600")),
            poll_interval=int(env.get("POLL_INTERVAL", "5")),
            session_ttl=int(env.get("SESSION_TTL", "900")),
            approval_grace=int(env.get("APPROVAL_GRACE", "300")),
            redeliver_window=int(env.get("REDELIVER_WINDOW", "120")),
        )


METADATA_EMAIL_DOMAIN = "@devices.invalid"


def is_metadata_account(user: dict) -> bool:
    """Accounts this service created for Library Sync's metadata lookups (never a reader)."""
    return str(user.get("email") or "").endswith(METADATA_EMAIL_DOMAIN)


def is_admin(user: dict) -> bool:
    perms = user.get("permissions") or {}
    return bool(perms.get("admin") or perms.get("isAdmin"))


# ───────────────────────────── Grimmory API client ─────────────────────────────

class GrimmoryError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Grimmory:
    """The few Grimmory endpoints pairing needs. Never logs request bodies (they carry passwords)."""

    def __init__(self, base_url: str, timeout: float = 20):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, token: str | None = None, body: Any = None,
              basic: tuple[str, str] | None = None, raw: bool = False) -> Any:
        headers = {"Accept": "application/json" if not raw else "*/*"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        if basic:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as e:
            with e:  # an HTTPError holds the response open until it is closed
                detail = e.read().decode("utf-8", "replace")
            try:
                detail = json.loads(detail).get("message") or detail
            except (ValueError, AttributeError):
                pass
            raise GrimmoryError(e.code, f"{method} {path}: {e.code} {str(detail)[:200]}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise GrimmoryError(502, f"Grimmory unreachable: {e}") from None
        if raw:
            return payload
        return json.loads(payload) if payload else None

    def login(self, username: str, password: str) -> str:
        data = self._call("POST", "/api/v1/auth/login", body={"username": username, "password": password})
        token = (data or {}).get("accessToken")
        if not token:
            raise GrimmoryError(401, "No access token returned")
        return token

    def me(self, token: str) -> dict:
        return self._call("GET", "/api/v1/users/me", token)

    def users(self, token: str) -> list[dict]:
        return self._call("GET", "/api/v1/users", token)

    def user(self, token: str, user_id: int) -> dict:
        return self._call("GET", f"/api/v1/users/{user_id}", token)

    def device_logins(self, token: str, user_id: int) -> dict:
        return self._call("GET", f"/api/v1/users/{user_id}/device-logins", token)

    def create_opds_login(self, token: str, user_id: int, username: str, password: str) -> dict:
        return self._call("POST", f"/api/v1/users/{user_id}/device-logins/opds", token,
                          {"username": username, "password": password})

    def delete_opds_login(self, token: str, user_id: int, opds_id: int) -> None:
        self._call("DELETE", f"/api/v1/users/{user_id}/device-logins/opds/{opds_id}", token)

    def set_koreader_login(self, token: str, user_id: int, username: str, password: str) -> dict:
        return self._call("PUT", f"/api/v1/users/{user_id}/device-logins/koreader", token,
                          {"username": username, "password": password, "syncEnabled": True})

    # A user's own logins (any user with the permission; stock Grimmory). They always act on the signed-in user.
    def own_opds_logins(self, token: str) -> list[dict]:
        return self._call("GET", "/api/v2/opds-users", token) or []

    def create_own_opds_login(self, token: str, username: str, password: str) -> dict:
        return self._call("POST", "/api/v2/opds-users", token, {"username": username, "password": password})

    def delete_own_opds_login(self, token: str, opds_id: int) -> None:
        self._call("DELETE", f"/api/v2/opds-users/{opds_id}", token)

    def set_own_koreader_login(self, token: str, username: str, password: str) -> None:
        self._call("PUT", "/api/v1/koreader-users/me", token, {"username": username, "password": password})
        # A new KOReader login starts with sync off, and the call above doesn't change that.
        self._call("PATCH", "/api/v1/koreader-users/me/sync?enabled=true", token)

    def register_user(self, token: str, request: dict) -> None:
        self._call("POST", "/api/v1/auth/register", token, request)

    def restrictions(self, token: str, user_id: int) -> list[dict]:
        return self._call("GET", f"/api/v1/users/{user_id}/content-restrictions", token) or []

    def add_restriction(self, token: str, user_id: int, restriction: dict) -> None:
        self._call("POST", f"/api/v1/users/{user_id}/content-restrictions", token, restriction)

    def delete_user(self, token: str, user_id: int) -> None:
        self._call("DELETE", f"/api/v1/users/{user_id}", token)

    def sync_sources(self, username: str, password: str) -> list[dict]:
        """What Library Sync offers to mirror, as it builds the list (providers/grimmory.lua sync_sources)."""
        sources = []
        for endpoint, prefix in (("/api/v1/opds/magic-shelves", "[Magic] "),
                                 ("/api/v1/opds/shelves", ""),
                                 ("/api/v1/opds/libraries", "[Library] ")):
            try:
                feed = self._call("GET", endpoint, basic=(username, password), raw=True)
            except GrimmoryError as e:
                log.warning("sync sources %s: %s", endpoint, e)
                continue
            sources.extend(parse_sync_sources(feed, prefix))
        return sources


def parse_sync_sources(feed: bytes, prefix: str) -> list[dict]:
    """Same choice as Library Sync's fetchSyncSources: per entry, prefer an acquisition link, else a subsection."""
    try:
        root = ElementTree.fromstring(feed)
    except ElementTree.ParseError:
        return []
    found = []
    for entry in root.iter(ATOM + "entry"):
        title = (entry.findtext(ATOM + "title") or "").strip()
        href = None
        for link in entry.iter(ATOM + "link"):
            rel, kind, candidate = link.get("rel", ""), link.get("type", ""), link.get("href")
            if href is None and candidate and ("acquisition" in kind or "subsection" in rel):
                href = candidate
                if "acquisition" in kind:
                    break
        if title and href:
            found.append({"label": prefix + title, "href": href})
    return found


class ReaderLogins:
    """An admin acting on any reader's device logins (the admin device-login endpoints)."""

    def __init__(self, grimmory: Grimmory, token: str, user_id: int):
        self.grimmory, self.token, self.user_id = grimmory, token, user_id

    def opds(self) -> list[dict]:
        return self.grimmory.device_logins(self.token, self.user_id).get("opdsUsers") or []

    def create_opds(self, username: str, password: str) -> dict:
        return self.grimmory.create_opds_login(self.token, self.user_id, username, password)

    def delete_opds(self, opds_id: int) -> None:
        self.grimmory.delete_opds_login(self.token, self.user_id, opds_id)

    def set_koreader(self, username: str, password: str) -> None:
        self.grimmory.set_koreader_login(self.token, self.user_id, username, password)


class OwnLogins(ReaderLogins):
    """A reader acting on their own device logins (endpoints every Grimmory user has)."""

    def opds(self) -> list[dict]:
        return self.grimmory.own_opds_logins(self.token)

    def create_opds(self, username: str, password: str) -> dict:
        return self.grimmory.create_own_opds_login(self.token, username, password)

    def delete_opds(self, opds_id: int) -> None:
        self.grimmory.delete_own_opds_login(self.token, opds_id)

    def set_koreader(self, username: str, password: str) -> None:
        self.grimmory.set_own_koreader_login(self.token, username, password)


NO_METADATA_NOTE = ("No metadata account: only a Grimmory admin can create one. Library Sync still syncs the "
                    "books, without metadata enrichment and author photos.")
ALL_BOOKS = "*all*"  # the shelf-page choice for Library Sync's "All books"


# ───────────────────────────── state ─────────────────────────────

def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_user_code() -> str:
    code = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(8))
    return code[:4] + "-" + code[4:]


def normalise_user_code(value: str) -> str:
    letters = re.sub(r"[^A-Z]", "", value.upper())
    return letters[:4] + "-" + letters[4:] if len(letters) == 8 else ""


def random_password() -> str:
    return secrets.token_urlsafe(24)  # 32 characters, ~192 bits


def slug(value: str, limit: int = 20) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:limit] or "kindle"


@dataclass
class Pairing:
    id: str                     # public handle for the approval pages (not the device code)
    device_code_hash: str
    user_code: str
    device_name: str
    expires: float
    status: str = "pending"     # pending | approved | denied | delivered (may be fetched again) | done
    bundle: dict | None = None
    last_poll: float = 0.0
    draft: dict = field(default_factory=dict)  # generated logins, between the two approval steps
    owner: int | None = None    # Grimmory user id of the session that created the draft (see Handler._owned)
    busy: bool = False          # an approval step is running (see Store.claim)


class Store:
    def __init__(self, config: Config):
        self.config = config
        self.lock = threading.Lock()
        self.pairings: dict[str, Pairing] = {}
        self.sessions: dict[str, dict] = {}

    def _purge(self) -> None:
        now = time.time()
        for key in [k for k, p in self.pairings.items() if p.expires < now or p.status == "done"]:
            del self.pairings[key]
        for key in [k for k, s in self.sessions.items() if s["expires"] < now]:
            del self.sessions[key]

    def start(self, device_name: str) -> tuple[Pairing, str]:
        with self.lock:
            self._purge()
            if sum(1 for p in self.pairings.values() if p.status == "pending") >= self.config.max_pending:
                raise GrimmoryError(429, "Too many pending pairings")
            device_code = secrets.token_urlsafe(32)
            codes = {p.user_code for p in self.pairings.values()}
            user_code = new_user_code()
            while user_code in codes:
                user_code = new_user_code()
            pairing = Pairing(id=secrets.token_urlsafe(12), device_code_hash=_digest(device_code),
                              user_code=user_code, device_name=device_name[:40] or "Kindle",
                              expires=time.time() + self.config.code_ttl)
            self.pairings[pairing.id] = pairing
            return pairing, device_code

    def by_device_code(self, device_code: str) -> Pairing | None:
        wanted = _digest(device_code)
        with self.lock:
            self._purge()
            for pairing in self.pairings.values():
                if hmac.compare_digest(pairing.device_code_hash, wanted):
                    return pairing
        return None

    def by_user_code(self, user_code: str) -> Pairing | None:
        with self.lock:
            self._purge()
            for pairing in self.pairings.values():
                if pairing.status == "pending" and hmac.compare_digest(pairing.user_code, user_code):
                    return pairing
        return None

    def get(self, pairing_id: str) -> Pairing | None:
        with self.lock:
            self._purge()
            return self.pairings.get(pairing_id)

    def extend(self, pairing: Pairing) -> None:
        """An admin is working on this pairing: don't let the code run out under them. The Kindle learns
        the new deadline from its next poll (expires_in)."""
        with self.lock:
            pairing.expires = max(pairing.expires, time.time() + self.config.approval_grace)

    def claim(self, pairing: Pairing) -> bool:
        """One approval step at a time per pairing, so a double tap can't create two sets of logins."""
        with self.lock:
            if pairing.busy:
                return False
            pairing.busy = True
            return True

    def release(self, pairing: Pairing) -> None:
        with self.lock:
            pairing.busy = False

    def new_session(self, token: str, me: dict) -> str:
        """me: the signed-in user as /api/v1/users/me returned it at sign-in."""
        sid = secrets.token_urlsafe(32)
        with self.lock:
            self._purge()
            self.sessions[sid] = {"token": token, "name": me.get("username") or "?", "me": me,
                                  "is_admin": is_admin(me), "csrf": secrets.token_urlsafe(24),
                                  "expires": time.time() + self.config.session_ttl, "bad_codes": 0}
        return sid

    def session(self, sid: str | None) -> dict | None:
        if not sid:
            return None
        with self.lock:
            self._purge()
            return self.sessions.get(sid)

    def end_session(self, sid: str | None) -> None:
        with self.lock:
            self.sessions.pop(sid or "", None)


# ───────────────────────────── pairing logic ─────────────────────────────

class Pairer:
    def __init__(self, config: Config, grimmory: Grimmory, store: Store):
        self.config = config
        self.grimmory = grimmory
        self.store = store

    def logins(self, session: dict, user_id: int) -> ReaderLogins:
        """Whose logins, through which endpoints: an admin's session reaches another reader through the admin
        endpoints; one's own logins go through the endpoints every user has (stock Grimmory)."""
        if session["is_admin"] and user_id != session["me"]["id"]:
            return ReaderLogins(self.grimmory, session["token"], user_id)
        return OwnLogins(self.grimmory, session["token"], session["me"]["id"])

    def approve(self, session: dict, pairing: Pairing, user_id: int, options: dict) -> dict:
        """Creates the reader's OPDS login and metadata account. Returns the draft (no secrets shown in pages).

        A session that isn't an admin's pairs its own account only: user_id is ignored, and no metadata
        account is made (that takes an admin).

        Nothing may be left half done: every check comes before anything is created, and what was created
        is removed again if a later step fails. The KOReader sync login is not set here but in finish(),
        when the settings are sent: Grimmory keeps one per user, so setting it stops the one in use."""
        token, admin = session["token"], session["is_admin"]
        if admin:
            reader = self.grimmory.user(token, user_id)
        else:
            reader, user_id = session["me"], session["me"]["id"]
            options = {**options, "metadata_account": False}
        logins = self.logins(session, user_id)
        perms = reader.get("permissions") or {}
        reader_is_admin = is_admin(reader)
        wants_opds = bool(options.get("opds") or options.get("library_sync"))
        if wants_opds and not (reader_is_admin or perms.get("canAccessOpds")):
            raise GrimmoryError(400, f"{reader.get('username')} doesn't have the OPDS permission")
        if options.get("kosync") and not (reader_is_admin or perms.get("canSyncKoReader")):
            raise GrimmoryError(400, f"{reader.get('username')} doesn't have the KOReader sync permission")
        name = slug(reader.get("username") or f"user{user_id}", 16)
        device = slug(pairing.device_name, 16)
        tag = secrets.token_hex(2)
        draft: dict = {"user_id": user_id, "own": not admin,
                       "reader": {"id": user_id, "username": reader.get("username"), "name": reader.get("name")},
                       "options": options, "created": [], "notes": [], "kosync_username": f"{name}-kosync"}
        if options.get("library_sync") and not admin:
            draft["notes"].append(NO_METADATA_NOTE)
        try:
            if wants_opds:
                username, password = f"{name}-{device}-{tag}", random_password()
                created = logins.create_opds(username, password)
                draft["opds"] = {"username": username, "password": password, "id": (created or {}).get("id")}
                draft["created"].append(f"OPDS login {username}")

            if options.get("library_sync") and options.get("metadata_account"):
                draft["metadata"] = self._create_metadata_account(token, reader, device, tag)
                draft["created"].append(f"metadata account {draft['metadata']['username']}")

            if options.get("library_sync"):
                draft["sources"] = self.grimmory.sync_sources(draft["opds"]["username"], draft["opds"]["password"])
        except Exception:
            self._undo(session, draft)
            raise
        self._remove_earlier(session, logins, name, device, draft)
        pairing.draft, pairing.owner = draft, session["me"]["id"]
        return draft

    def _undo(self, session: dict, draft: dict) -> None:
        """Removes what approve() created for this draft. Best effort: if Grimmory can't be reached now,
        the next pairing of this Kindle for this reader removes it (_remove_earlier)."""
        try:
            opds_id = (draft.get("opds") or {}).get("id")
            if opds_id is not None:
                self.logins(session, draft["user_id"]).delete_opds(opds_id)
            meta_id = (draft.get("metadata") or {}).get("id")
            if meta_id is not None:
                self.grimmory.delete_user(session["token"], meta_id)
        except GrimmoryError as e:
            log.warning("couldn't remove the logins of a failed approval: HTTP %s", e.status)

    def abandon(self, session: dict, pairing: Pairing) -> None:
        """The settings couldn't be sent: remove the draft's logins so the code can be used again."""
        self._undo(session, pairing.draft)
        pairing.draft, pairing.owner = {}, None

    def _remove_earlier(self, session: dict, logins: ReaderLogins, name: str, device: str, draft: dict) -> None:
        """Pairing the same Kindle again for the same reader replaces what the last pairing created for it, so
        old logins don't pile up. Matched by the name prefix this service gives them. Best effort. Metadata
        accounts are users, which only an admin can list or delete: a reader pairing for themselves leaves an
        earlier one in place."""
        token = session["token"]
        try:
            if "opds" in draft:
                prefix = f"{name}-{device}-"
                for login in logins.opds():
                    if login.get("username", "").startswith(prefix) and login.get("id") != draft["opds"].get("id"):
                        logins.delete_opds(login["id"])
                        draft["created"].append(f"removed this Kindle's earlier OPDS login {login['username']}")
            if draft["options"].get("library_sync") and session["is_admin"]:
                prefix = f"{name}-meta-{device}-"
                keep = (draft.get("metadata") or {}).get("id")
                for user in self.grimmory.users(token):
                    if (user.get("username", "").startswith(prefix) and user.get("id") != keep
                            and is_metadata_account(user)):
                        self.grimmory.delete_user(token, user["id"])
                        draft["created"].append(f"removed this Kindle's earlier metadata account {user['username']}")
        except GrimmoryError as e:
            log.warning("couldn't remove earlier logins for this Kindle: HTTP %s", e.status)
            draft["created"].append("couldn't remove this Kindle's earlier logins; check Grimmory")

    def _create_metadata_account(self, token: str, reader: dict, device: str, tag: str) -> dict:
        """A separate read-only web account with the reader's libraries and content restrictions, so Library
        Sync's metadata lookups never hold the reader's own password."""
        username = f"{slug(reader.get('username') or 'reader', 16)}-meta-{device}-{tag}"
        password = random_password()
        libraries = [lib["id"] for lib in reader.get("assignedLibraries") or [] if "id" in lib]
        self.grimmory.register_user(token, {
            "username": username, "password": password, "name": f"{reader.get('name') or username} (Kindle metadata)",
            "email": username + METADATA_EMAIL_DOMAIN, "selectedLibraries": libraries,
        })
        new_id = next((u["id"] for u in self.grimmory.users(token) if u.get("username") == username), None)
        if new_id is None:
            raise GrimmoryError(500, "Metadata account was created but not found")
        try:
            for restriction in self.grimmory.restrictions(token, reader["id"]):
                self.grimmory.add_restriction(token, new_id, {k: restriction[k] for k in ("restrictionType", "mode", "value")})
        except GrimmoryError:
            # Never leave an account that sees more than the reader.
            self.grimmory.delete_user(token, new_id)
            raise
        return {"username": username, "password": password, "id": new_id}

    def finish(self, session: dict, pairing: Pairing, feed_href: str | None) -> dict:
        """Sets the reader's KOReader sync login, then hands the settings to the Kindle's next poll.
        feed_href: the chosen shelf or library, ALL_BOOKS, or None when there was nothing to choose."""
        draft = pairing.draft
        if draft["options"].get("kosync") and "kosync" not in draft:
            # Last of all, and only now that the settings really go out: from here on the reader's
            # previous sync login no longer works.
            username, password = draft["kosync_username"], random_password()
            self.logins(session, draft["user_id"]).set_koreader(username, password)
            draft["kosync"] = {"username": username, "userkey": hashlib.md5(password.encode()).hexdigest()}
            draft["created"].append(f"KOReader sync login {username} (replaces any earlier one)")
            log.info("KOReader sync login %r set for user %s", username, draft["user_id"])
        server = self.config.device_server_url
        bundle: dict = {"version": 1, "server_url": server, "reader": draft["reader"],
                        "device_name": pairing.device_name}
        if draft.get("notes"):
            bundle["notes"] = list(draft["notes"])  # shown in the Kindle's summary (plugin 0.4.0 and later)
        if "kosync" in draft:
            bundle["kosync"] = {"custom_server": server + "/api/koreader", "username": draft["kosync"]["username"],
                                "userkey": draft["kosync"]["userkey"], "auto_sync": True}
        if draft["options"].get("opds"):
            bundle["opds"] = {"title": "Grimmory", "url": server + "/api/v1/opds",
                              "username": draft["opds"]["username"], "password": draft["opds"]["password"]}
        if draft["options"].get("library_sync"):
            source = next((s for s in draft.get("sources", []) if s["href"] == feed_href), None)
            all_books = feed_href == ALL_BOOKS
            meta = draft.get("metadata") or {}
            bundle["library_sync"] = {
                "server_type": "grimmory", "server_url": server,
                "username": draft["opds"]["username"], "password": draft["opds"]["password"],
                "api_username": meta.get("username", ""), "api_password": meta.get("password", ""),
                "sync_author_images": bool(meta),
                "selected_feed": source["href"] if source else "",
                "selected_feed_label": source["label"] if source else "",
                "mirror_selected_sync_source": bool(draft["options"].get("mirror")) and bool(source or all_books),
            }
        with self.store.lock:
            pairing.bundle = bundle
            pairing.status = "approved"
            # Drop the secrets from the draft; keep what the confirmation page shows.
            pairing.draft = {"reader": draft["reader"], "created": draft["created"], "notes": draft.get("notes", [])}
        return bundle


# ───────────────────────────── HTML ─────────────────────────────

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Pair a Kindle · Grimmory</title>
<style>
body{{font:16px/1.4 system-ui,sans-serif;max-width:32rem;margin:1.5rem auto;padding:0 1rem;color:#222}}
h1{{font-size:1.4rem}} label{{display:block;margin:.6rem 0}} input[type=text],input[type=password],select{{width:100%;
padding:.5rem;font-size:1rem;box-sizing:border-box}} button{{font-size:1rem;padding:.55rem 1rem;margin-top:.8rem}}
.code{{font:700 1.6rem ui-monospace,monospace;letter-spacing:.15em}} .err{{color:#b00020}} .muted{{color:#666;font-size:.9rem}}
fieldset{{border:1px solid #ccc;padding:.6rem 1rem;margin:1rem 0}} .row{{display:flex;gap:.5rem;align-items:center}}
form.shelf:invalid button{{opacity:.45}} input:disabled+span,label.off{{color:#888}}
</style></head><body><h1>Pair a Kindle</h1>{body}</body></html>"""


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def feed_label(library_sync: dict) -> str:
    """What Library Sync keeps, as the pages and the Kindle name it."""
    if library_sync.get("selected_feed"):
        return library_sync.get("selected_feed_label") or library_sync["selected_feed"]
    return "All books this reader can see"



# ───────────────────────────── HTTP ─────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "grimmory-pair"
    config: Config
    store: Store
    pairer: Pairer
    grimmory: Grimmory

    def log_message(self, fmt: str, *args: Any) -> None:  # no query strings or bodies in logs
        log.info("%s %s %s", self.address_string(), self.command, self.path.split("?")[0])

    # ── helpers ──
    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(length, 64 * 1024)) if length else b""

    def _form(self) -> dict[str, str]:
        return {k: v[0] for k, v in urllib.parse.parse_qs(self._body().decode("utf-8", "replace")).items()}

    def _json_body(self) -> dict:
        try:
            data = json.loads(self._body() or b"{}")
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def _send(self, status: int, body: bytes, content_type: str, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
            self.send_header("X-Frame-Options", "DENY")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _page(self, body: str, status: int = 200, headers: dict | None = None) -> None:
        self._send(status, PAGE.format(body=body).encode(), "text/html; charset=utf-8", headers)

    def _redirect(self, location: str, headers: dict | None = None) -> None:
        self._send(HTTPStatus.SEE_OTHER, b"", "text/plain", {"Location": location, **(headers or {})})

    def _sid(self) -> str | None:
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        return cookie["pair_session"].value if "pair_session" in cookie else None

    def _cookie(self, sid: str, max_age: int) -> dict:
        secure = "; Secure" if self.config.public_url.startswith("https://") else ""
        return {"Set-Cookie": f"pair_session={sid}; Path=/pair; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"}

    def _session_or_login(self, form: dict | None = None) -> dict | None:
        session = self.store.session(self._sid())
        if session is None:
            self._login_page()
            return None
        if form is not None and not hmac.compare_digest(form.get("csrf", ""), session["csrf"]):
            self._page('<p class="err">The form expired. <a href="/pair">Start again</a>.</p>', 400)
            return None
        return session

    def _owned(self, session: dict, pairing: Pairing) -> bool:
        """Once logins exist for a pairing, only the user who created them may carry on, send or deny it: the
        draft's logins belong to their session (another reader's session would set its own sync login
        instead). Answers the page itself when it isn't theirs."""
        if pairing.owner is None or pairing.owner == session["me"]["id"]:
            return True
        self._page('<p class="err">Someone else is already pairing this Kindle.</p><p><a href="/pair">Back</a></p>', 409)
        return False

    # ── routes ──
    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if path in ("/pair", "/pair/"):
            return self._run(path, lambda: self._home(params.get("code", "")))
        if path == "/pair/approve":
            return self._run(path, lambda: self._approve_page(params.get("p", "")))
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        routes = {
            "/pair/device": self._device_start, "/pair/token": self._device_poll, "/pair/ack": self._device_ack,
            "/pair/login": self._login, "/pair/logout": self._logout, "/pair/code": self._code,
            "/pair/approve": self._approve, "/pair/finish": self._finish, "/pair/deny": self._deny,
        }
        route = routes.get(path)
        if route is None:
            return self._send(404, b"not found", "text/plain")
        self._run(path, route)

    def _run(self, path: str, route: Any) -> None:
        """Every failure becomes a response: a closed connection tells the admin (or the Kindle) nothing.
        The log gets the path and the traceback, which holds code lines but no request data."""
        device = path in ("/pair/device", "/pair/token", "/pair/ack")
        try:
            route()
        except GrimmoryError as e:
            log.warning("%s: %s", path, e)
            if device:
                self._json(e.status if 400 <= e.status < 600 else 502, {"error": "server_error"})
            else:
                self._page(f'<p class="err">{esc(e)}</p><p><a href="/pair">Back</a></p>', 400 if e.status < 500 else 502)
        except ConnectionError:
            log.info("%s: client went away", path)
        except Exception:
            log.exception("%s failed", path)
            if device:
                self._json(500, {"error": "server_error"})
            else:
                self._page('<p class="err">Something went wrong on this page; the grimmory-pair log has the details.</p>'
                           '<p><a href="/pair">Back</a></p>', 500)

    # ── device endpoints (RFC 8628 §3.1–3.5) ──
    def _device_start(self) -> None:
        data = self._json_body()
        pairing, device_code = self.store.start(str(data.get("device_name") or "Kindle"))
        log.info("pairing started for device %r", pairing.device_name)
        self._json(200, {
            "device_code": device_code, "user_code": pairing.user_code,
            "verification_uri": self.config.public_url + "/pair",
            "verification_uri_complete": self.config.public_url + "/pair?code=" + pairing.user_code,
            "expires_in": self.config.code_ttl, "interval": self.config.poll_interval,
        })

    def _device_poll(self) -> None:
        device_code = str(self._json_body().get("device_code") or "")
        pairing = self.store.by_device_code(device_code) if device_code else None
        if pairing is None:
            return self._json(400, {"error": "expired_token"})
        now = time.time()
        with self.store.lock:
            too_fast = now - pairing.last_poll < self.config.poll_interval - 1
            pairing.last_poll = now
            remaining = max(0, int(pairing.expires - now))  # grows when an admin starts on this code
            status, bundle = pairing.status, pairing.bundle
            if status == "approved":
                # Kept until the Kindle confirms (POST /pair/ack) or the window ends, whichever is first:
                # a reply lost on the way must not cost the admin a second pairing. Only the holder of
                # the device code, which is the Kindle that asked, can fetch it again.
                pairing.status = "delivered"
                pairing.expires = now + self.config.redeliver_window
        if status in ("approved", "delivered") and bundle is not None:
            log.info("pairing delivered%s to device %r for reader %r", "" if status == "approved" else " again",
                     pairing.device_name, bundle["reader"]["username"])
            return self._json(200, bundle)
        if status == "denied":
            return self._json(400, {"error": "access_denied"})
        if too_fast:
            return self._json(400, {"error": "slow_down", "expires_in": remaining})
        self._json(400, {"error": "authorization_pending", "expires_in": remaining})

    def _device_ack(self) -> None:
        """The Kindle has written its settings: forget them now instead of when the window ends."""
        device_code = str(self._json_body().get("device_code") or "")
        pairing = self.store.by_device_code(device_code) if device_code else None
        if pairing is not None:
            with self.store.lock:
                if pairing.status == "delivered":
                    pairing.status, pairing.bundle = "done", None
                    log.info("device %r confirmed its settings", pairing.device_name)
        self._json(200, {})  # the same answer whatever the code was

    # ── admin pages ──
    def _login_page(self, error: str = "", code: str = "") -> None:
        err = f'<p class="err">{esc(error)}</p>' if error else ""
        self._page(f"""{err}<p>Sign in with your Grimmory account. An admin can pair a Kindle for any reader;
everyone else pairs it for themselves.</p>
<form method="post" action="/pair/login"><input type="hidden" name="code" value="{esc(code)}">
<label>Username <input type="text" name="username" autocomplete="username" autocapitalize="none" required></label>
<label>Password <input type="password" name="password" autocomplete="current-password" required></label>
<button>Sign in</button></form>""", 401 if error else 200)

    def _home(self, code: str) -> None:
        session = self.store.session(self._sid())
        if session is None:
            return self._login_page(code=code)
        role = " (admin)" if session["is_admin"] else ""
        self._page(f"""<p class="muted">Signed in as {esc(session['name'])}{role}.</p>
<form method="post" action="/pair/code"><input type="hidden" name="csrf" value="{esc(session['csrf'])}">
<label>Code shown on the Kindle <input type="text" name="user_code" value="{esc(code)}" autocomplete="off"
 autocapitalize="characters" placeholder="BCDF-GHJK" required></label><button>Continue</button></form>
<form method="post" action="/pair/logout"><input type="hidden" name="csrf" value="{esc(session['csrf'])}">
<button>Sign out</button></form>""")

    def _login(self) -> None:
        form = self._form()
        username, password = form.get("username", "").strip(), form.get("password", "")
        try:
            token = self.grimmory.login(username, password)
            me = self.grimmory.me(token)
        except GrimmoryError as e:
            if e.status >= 500:
                raise
            return self._login_page("Sign-in failed.", form.get("code", ""))
        if not isinstance(me, dict) or not re.fullmatch(r"[0-9]{1,18}", str(me.get("id", ""))):
            raise GrimmoryError(502, "Grimmory didn't say who signed in")
        sid = self.store.new_session(token, me)
        log.info("%s %r signed in", "admin" if is_admin(me) else "user", me.get("username"))
        code = normalise_user_code(form.get("code", ""))
        self._redirect("/pair" + (f"?code={code}" if code else ""), self._cookie(sid, self.config.session_ttl))

    def _logout(self) -> None:
        form = self._form()
        if self._session_or_login(form) is None:
            return
        self.store.end_session(self._sid())
        self._redirect("/pair", self._cookie("", 0))

    def _code(self) -> None:
        form = self._form()
        session = self._session_or_login(form)
        if session is None:
            return
        if session["bad_codes"] >= self.config.max_code_attempts:
            return self._page('<p class="err">Too many wrong codes. Sign out and in again.</p>', 429)
        pairing = self.store.by_user_code(normalise_user_code(form.get("user_code", "")))
        if pairing is None:
            session["bad_codes"] += 1
            return self._page('<p class="err">No Kindle is waiting with that code (codes expire after '
                              f'{self.config.code_ttl // 60} minutes).</p><p><a href="/pair">Try again</a></p>', 404)
        self.store.extend(pairing)
        self._redirect("/pair/approve?p=" + pairing.id)

    def _approve_page(self, pairing_id: str) -> None:
        session = self._session_or_login()
        if session is None:
            return
        pairing = self.store.get(pairing_id)
        if pairing is None or pairing.status != "pending":
            return self._page('<p class="err">This pairing has expired or is done.</p><p><a href="/pair">Back</a></p>', 404)
        if not self._owned(session, pairing):
            return
        if pairing.draft:  # logins already created: carry on at the second step
            return self._shelf_page(session, pairing)
        csrf = esc(session["csrf"])
        if session["is_admin"]:
            users = [u for u in self.grimmory.users(session["token"]) if not is_metadata_account(u)]
            options = "".join(f'<option value="{esc(u["id"])}">{esc(u.get("name") or u["username"])} ({esc(u["username"])})</option>'
                              for u in sorted(users, key=lambda u: (u.get("name") or u["username"]).lower()))
            reader = f'<label>Reader <select name="user_id" required>{options}</select></label>'
            can_sync = can_opds = True  # checked against the chosen reader on "Create logins"
            metadata = """<label class="row"><input type="checkbox" name="metadata_account"> Metadata account for Library Sync
 <span class="muted">(separate read-only account with this reader's libraries and restrictions; series and author images)</span></label>"""
            whose = "this reader's"
        else:
            me = session["me"]
            perms = me.get("permissions") or {}
            reader = f'<p>For you: <b>{esc(me.get("name") or me.get("username"))}</b> ({esc(me.get("username"))})</p>'
            can_sync, can_opds = bool(perms.get("canSyncKoReader")), bool(perms.get("canAccessOpds"))
            metadata = f'<p class="muted">{esc(NO_METADATA_NOTE)}</p>'
            whose = "your"

        def box(name: str, allowed: bool, checked: bool, text: str, note: str = "", needs: str = "OPDS") -> str:
            if not allowed:
                return (f'<label class="row off"><input type="checkbox" name="{name}" disabled> {text}'
                        f' <span class="muted">(needs the {needs} permission in Grimmory)</span></label>')
            hint = f' <span class="muted">({esc(note)})</span>' if note else ""
            return f'<label class="row"><input type="checkbox" name="{name}"{" checked" if checked else ""}> {text}{hint}</label>'

        boxes = "\n".join([
            box("kosync", can_sync, True, "KOReader progress sync", f"replaces {whose} previous sync login", "KOReader sync"),
            box("opds", can_opds, True, "KOReader OPDS catalog"),
            box("library_sync", can_opds, True, "Library Sync plugin"),
            box("mirror", can_opds, False, "Library Sync mirror mode", "books dropped from the shelf move to the plugin's trash"),
        ])
        self._page(f"""<p>Device <b>{esc(pairing.device_name)}</b>, code <span class="code">{esc(pairing.user_code)}</span></p>
<form method="post" action="/pair/approve"><input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="p" value="{esc(pairing.id)}">
{reader}
<fieldset><legend>Set up on the Kindle</legend>
{boxes}
{metadata}
</fieldset><button>Create logins</button></form>
<form method="post" action="/pair/deny"><input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="p" value="{esc(pairing.id)}"><button>Deny</button></form>""")

    def _approve(self) -> None:
        form = self._form()
        session = self._session_or_login(form)
        if session is None:
            return
        pairing = self.store.get(form.get("p", ""))
        if pairing is not None and pairing.status in ("approved", "delivered"):
            return self._sent_page()  # a second tap on "Create logins" when there was no second step
        if pairing is None or pairing.status != "pending":
            return self._page('<p class="err">This pairing has expired or is done.</p><p><a href="/pair">Back</a></p>', 404)
        options = {k: form.get(k) == "on" for k in ("kosync", "opds", "library_sync", "mirror", "metadata_account")}
        if not (options["kosync"] or options["opds"] or options["library_sync"]):
            return self._page('<p class="err">Pick at least one thing to set up.</p>'
                              f'<p><a href="/pair/approve?p={esc(pairing.id)}">Back</a></p>', 400)
        # Only an admin picks the reader; anyone else is paired as themselves, whatever the form says.
        user_id = form.get("user_id", "") if session["is_admin"] else str(session["me"]["id"])
        if not re.fullmatch(r"[0-9]{1,18}", user_id):
            return self._page('<p class="err">Pick a reader.</p>'
                              f'<p><a href="/pair/approve?p={esc(pairing.id)}">Back</a></p>', 400)
        if not self.store.claim(pairing):
            return self._busy_page()
        try:
            if not self._owned(session, pairing):
                return
            # A second tap that waited for the first lands here: don't do the step twice.
            if pairing.status != "pending":
                return self._sent_page()
            if pairing.draft:
                return self._shelf_page(session, pairing)
            draft = self.pairer.approve(session, pairing, int(user_id), options)
            self.store.extend(pairing)
            log.info("%r approved device %r for user %s: %s", session["name"], pairing.device_name,
                     draft["user_id"], ", ".join(draft["created"]))
            if options["library_sync"]:
                return self._shelf_page(session, pairing)
            try:
                bundle = self.pairer.finish(session, pairing, None)
            except Exception:
                # No second step to retry from: take back what was created, so the code can be used again.
                self.pairer.abandon(session, pairing)
                raise
            self._done(pairing, bundle)
        finally:
            self.store.release(pairing)

    def _busy_page(self) -> None:
        self._page('<p class="err">This pairing is already being set up; give it a few seconds.</p>'
                   '<p><a href="/pair">Back</a></p>', 409)

    def _sent_page(self) -> None:
        self._page('<p>Already sent to the Kindle.</p><p><a href="/pair">Pair another Kindle</a></p>')

    def _shelf_page(self, session: dict, pairing: Pairing) -> None:
        """Second step, with Library Sync: pick what it keeps on the Kindle. Can be reopened until sent."""
        draft = pairing.draft
        sources = draft.get("sources") or []
        # Nothing is chosen in advance: "Send" stays inactive until one is (required radios; no scripts).
        radios = "".join(f'<label class="row"><input type="radio" name="feed" value="{esc(s["href"])}" required>'
                         f' {esc(s["label"])}</label>' for s in sources)
        if radios:
            radios += (f'<label class="row"><input type="radio" name="feed" value="{ALL_BOOKS}" required>'
                       ' All books this reader can see</label>')
        else:
            radios = '<p class="muted">No shelves or libraries visible to this reader; Library Sync is set up without one.</p>'
        notes = []
        if draft["options"].get("mirror"):
            notes.append("Mirror tidies only the shelf chosen here: books an earlier pairing brought from another "
                         "shelf stay on the Kindle.")
        if draft["options"].get("kosync"):
            notes.append("Sending also replaces " + ("your" if draft.get("own") else "this reader's")
                         + " KOReader sync login.")
        note = "".join(f'<p class="muted">{esc(n)}</p>' for n in notes)
        csrf = esc(session["csrf"])
        self._page(f"""<p>Logins created for <b>{esc(draft['reader']['name'] or draft['reader']['username'])}</b>.</p>
<form class="shelf" method="post" action="/pair/finish"><input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="p" value="{esc(pairing.id)}"><fieldset><legend>What Library Sync keeps on the Kindle</legend>
{radios}</fieldset>{note}<button>Send to the Kindle</button></form>""")

    def _finish(self) -> None:
        form = self._form()
        session = self._session_or_login(form)
        if session is None:
            return
        pairing = self.store.get(form.get("p", ""))
        if pairing is not None and pairing.status in ("approved", "delivered"):
            return self._sent_page()  # a second tap on "Send to the Kindle"
        if pairing is None or pairing.status != "pending" or not pairing.draft:
            return self._page('<p class="err">This pairing has expired or is done.</p><p><a href="/pair">Back</a></p>', 404)
        if not self.store.claim(pairing):
            return self._busy_page()
        try:
            if not self._owned(session, pairing):
                return
            if pairing.status != "pending":  # the first tap finished while this one waited
                return self._sent_page()
            feed = form.get("feed") or None
            sources = pairing.draft.get("sources") or []
            if sources and feed != ALL_BOOKS and feed not in {s["href"] for s in sources}:
                return self._page('<p class="err">Pick what Library Sync keeps on the Kindle.</p>'
                                  f'<p><a href="/pair/approve?p={esc(pairing.id)}">Back</a></p>', 400)
            # If this fails the draft stays, and the same page can send again.
            self._done(pairing, self.pairer.finish(session, pairing, feed))
        finally:
            self.store.release(pairing)

    def _done(self, pairing: Pairing, bundle: dict) -> None:
        parts = [k for k in ("kosync", "opds", "library_sync") if k in bundle]
        names = {"kosync": "progress sync", "opds": "OPDS catalog", "library_sync": "Library Sync"}
        shelf = ""
        if "library_sync" in bundle:
            shelf = f'<p>Library Sync keeps: <b>{esc(feed_label(bundle["library_sync"]))}</b></p>'
        notes = "".join(f'<p class="muted">{esc(n)}</p>' for n in pairing.draft.get("notes") or [])
        self._page(f"""<p>Done. <b>{esc(pairing.device_name)}</b> picks up its settings within
{self.config.poll_interval} seconds: {esc(', '.join(names[p] for p in parts))}.</p>{shelf}
<ul>{''.join(f'<li>{esc(c)}</li>' for c in pairing.draft['created'])}</ul>{notes}<p><a href="/pair">Pair another Kindle</a></p>""")

    def _deny(self) -> None:
        form = self._form()
        session = self._session_or_login(form)
        if session is None:
            return
        pairing = self.store.get(form.get("p", ""))
        if pairing is not None and pairing.status == "pending":
            if not self._owned(session, pairing):
                return
            with self.store.lock:
                pairing.status = "denied"
            if pairing.draft:  # denied after "Create logins": take the logins back
                self.pairer.abandon(session, pairing)
        self._page('<p>Denied. The Kindle shows that pairing was refused.</p><p><a href="/pair">Back</a></p>')


def make_server(config: Config, grimmory: Grimmory | None = None) -> ThreadingHTTPServer:
    store = Store(config)
    grimmory = grimmory or Grimmory(config.grimmory_url)
    handler = type("BoundHandler", (Handler,), {
        "config": config, "store": store, "grimmory": grimmory, "pairer": Pairer(config, grimmory, store)})
    server = ThreadingHTTPServer((config.listen_host, config.listen_port), handler)
    server.daemon_threads = True
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = Config.from_env()
    server = make_server(config)
    log.info("listening on %s:%s; Grimmory %s; devices will use %s", config.listen_host, config.listen_port,
             config.grimmory_url, config.device_server_url)
    server.serve_forever()


if __name__ == "__main__":
    main()
