"""Tests for grimmory_pair.py against a fake Grimmory. Run: python3 -m unittest -v test_grimmory_pair

Fixed fake credentials only.
"""
import hashlib
import json
import logging
import re
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import grimmory_pair as gp

logging.getLogger("grimmory-pair").addHandler(logging.NullHandler())  # keep expected errors out of the test output

ADMIN = ("admin", "lab-admin-pass-1")
KID_ID = 5
READER = ("reader", "lab-reader-pass-1")   # not an admin; has the OPDS and KOReader sync permissions
READER_ID = 9
PLAIN = ("plain", "lab-plain-pass-1")      # not an admin; no device permissions

OPDS_MAGIC = b"""<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>kidtest</title><link rel="subsection" href="/api/v1/opds/catalog?magicShelfId=3"
 type="application/atom+xml;profile=opds-catalog;kind=acquisition"/></entry></feed>"""
OPDS_LIBS = b"""<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Books &amp; More</title><link rel="subsection" href="/api/v1/opds/catalog?libraryId=1"
 type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry></feed>"""


class FakeGrimmory:
    """Just enough of Grimmory's API, recording what pairing created."""

    def __init__(self):
        self.opds_logins, self.koreader, self.registered, self.restrictions_added = [], {}, [], []
        self.deleted_users, self.deleted_opds = [], []
        self.koreader_sets = 0
        self.own_opds, self.own_koreader, self.own_sync_enabled = [], {}, {}  # the self-service endpoints
        self.own_deleted = []
        self.admin_calls_by_others = []  # admin routes called with a non-admin token (pairing must not)
        self.fail_on = set()  # "koreader", "restrictions", "users": answer 500 there
        self.users = [
            {"id": 1, "username": "admin", "name": "Admin", "permissions": {"admin": True}, "assignedLibraries": [{"id": 1}]},
            {"id": KID_ID, "username": "kidtest", "name": "Kid", "assignedLibraries": [{"id": 1}],
             "permissions": {"admin": False, "canAccessOpds": True, "canSyncKoReader": True}},
            {"id": 6, "username": "noperm", "name": "No Perm", "permissions": {"admin": False}},
            {"id": 7, "username": "plain", "name": "Plain", "permissions": {"admin": False}},
            {"id": 8, "username": "opdsonly", "name": "Opds Only",
             "permissions": {"admin": False, "canAccessOpds": True, "canSyncKoReader": False}},
            {"id": READER_ID, "username": "reader", "name": "Rea Der", "assignedLibraries": [{"id": 1}],
             "permissions": {"admin": False, "canAccessOpds": True, "canSyncKoReader": True}},
        ]
        self.tokens = {"tok-admin": 1, "tok-plain": 7, "tok-reader": READER_ID}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, status, data=None, raw=None, ctype="application/json"):
                body = raw if raw is not None else (json.dumps(data).encode() if data is not None else b"")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _token(self):
                auth = self.headers.get("Authorization", "")
                return auth[7:] if auth.startswith("Bearer ") else None

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def _me(self):
                uid = fake.tokens.get(self._token())
                return next((u for u in fake.users if u["id"] == uid), None)

            @staticmethod
            def _may(user, permission):  # as Grimmory's @PreAuthorize: the permission, or admin
                perms = user.get("permissions") or {}
                return bool(perms.get("admin") or perms.get(permission))

            def do_POST(self):
                p, body = self.path, self._body()
                if p == "/api/v1/auth/login":
                    if (body["username"], body["password"]) == ADMIN:
                        return self._reply(200, {"accessToken": "tok-admin"})
                    if (body["username"], body["password"]) == PLAIN:
                        return self._reply(200, {"accessToken": "tok-plain"})
                    if (body["username"], body["password"]) == READER:
                        return self._reply(200, {"accessToken": "tok-reader"})
                    return self._reply(401, {"message": "bad"})
                if p == "/api/v2/opds-users":
                    me = self._me()
                    if me is None or not self._may(me, "canAccessOpds"):
                        return self._reply(403)
                    fake.own_opds.append({"id": 500 + len(fake.own_opds), "userId": me["id"],
                                          "username": body["username"], "password": body["password"]})
                    return self._reply(200, {k: v for k, v in fake.own_opds[-1].items() if k != "password"})
                if self._token() != "tok-admin":
                    fake.admin_calls_by_others.append(("POST", p))
                    return self._reply(403)
                m = re.match(r"/api/v1/users/(\d+)/device-logins/opds$", p)
                if m:
                    fake.opds_logins.append((int(m[1]), body["username"], body["password"]))
                    return self._reply(200, {"id": len(fake.opds_logins), "username": body["username"]})
                if p == "/api/v1/auth/register":
                    fake.registered.append(body)
                    fake.users.append({"id": 100 + len(fake.registered), "username": body["username"],
                                       "email": body["email"], "permissions": {}})
                    return self._reply(204)
                m = re.match(r"/api/v1/users/(\d+)/content-restrictions$", p)
                if m:
                    if "restrictions" in fake.fail_on:
                        return self._reply(500, {"message": "boom"})
                    fake.restrictions_added.append((int(m[1]), body))
                    return self._reply(200, body)
                self._reply(404)

            def do_PATCH(self):
                me = self._me()
                if self.path == "/api/v1/koreader-users/me/sync?enabled=true" and me and self._may(me, "canSyncKoReader"):
                    if me["id"] not in fake.own_koreader:
                        return self._reply(404)
                    fake.own_sync_enabled[me["id"]] = True
                    return self._reply(204)
                self._reply(403 if me else 401)

            def do_PUT(self):
                p, body = self.path, self._body()
                if p == "/api/v1/koreader-users/me":
                    me = self._me()
                    if me is None or not self._may(me, "canSyncKoReader"):
                        return self._reply(403)
                    if "koreader" in fake.fail_on:
                        return self._reply(500, {"message": "boom"})
                    fake.own_koreader[me["id"]] = body
                    fake.own_sync_enabled[me["id"]] = False  # a new KOReader login starts with sync off
                    return self._reply(200, {"id": 1, "username": body["username"], "syncEnabled": False})
                m = re.match(r"/api/v1/users/(\d+)/device-logins/koreader$", p)
                if m and self._token() != "tok-admin":
                    fake.admin_calls_by_others.append(("PUT", p))
                if m and self._token() == "tok-admin":
                    if "koreader" in fake.fail_on:
                        return self._reply(500, {"message": "boom"})
                    fake.koreader_sets += 1
                    fake.koreader[int(m[1])] = body
                    return self._reply(200, {"id": 1, "username": body["username"], "syncEnabled": True})
                self._reply(404)

            def do_DELETE(self):
                m = re.match(r"/api/v2/opds-users/(\d+)$", self.path)
                if m:
                    me = self._me()
                    login = next((o for o in fake.own_opds if o["id"] == int(m[1])), None)
                    if me is None or login is None or login["userId"] != me["id"]:
                        return self._reply(403)
                    fake.own_opds.remove(login)
                    fake.own_deleted.append(login["id"])
                    return self._reply(204)
                if self._token() != "tok-admin":
                    fake.admin_calls_by_others.append(("DELETE", self.path))
                    return self._reply(403)
                m = re.match(r"/api/v1/users/(\d+)$", self.path)
                if m:
                    fake.deleted_users.append(int(m[1]))
                    fake.users = [u for u in fake.users if u["id"] != int(m[1])]
                    return self._reply(204)
                m = re.match(r"/api/v1/users/(\d+)/device-logins/opds/(\d+)$", self.path)
                if m:
                    fake.deleted_opds.append(int(m[2]))
                    return self._reply(204)
                self._reply(404)

            def do_GET(self):
                p = self.path
                if p.startswith("/api/v1/opds/"):
                    auth = self.headers.get("Authorization", "")
                    if not auth.startswith("Basic "):
                        return self._reply(401)
                    if p == "/api/v1/opds/magic-shelves":
                        return self._reply(200, raw=OPDS_MAGIC, ctype="application/atom+xml")
                    if p == "/api/v1/opds/libraries":
                        return self._reply(200, raw=OPDS_LIBS, ctype="application/atom+xml")
                    return self._reply(200, raw=b'<feed xmlns="http://www.w3.org/2005/Atom"/>')
                tok = self._token()
                if p == "/api/v1/users/me":
                    me = self._me()
                    return self._reply(200, me) if me else self._reply(401)
                if p == "/api/v2/opds-users":
                    me = self._me()
                    if me is None or not self._may(me, "canAccessOpds"):
                        return self._reply(403)
                    return self._reply(200, [{k: v for k, v in o.items() if k != "password"}
                                             for o in fake.own_opds if o["userId"] == me["id"]])
                if tok != "tok-admin":
                    fake.admin_calls_by_others.append(("GET", p))
                    return self._reply(403)
                if p == "/api/v1/users":
                    if "users" in fake.fail_on:
                        return self._reply(500, {"message": "boom"})
                    return self._reply(200, fake.users)
                m = re.match(r"/api/v1/users/(\d+)$", p)
                if m:
                    return self._reply(200, next(u for u in fake.users if u["id"] == int(m[1])))
                m = re.match(r"/api/v1/users/(\d+)/device-logins$", p)
                if m:
                    mine = [{"id": i + 1, "username": u} for i, (uid, u, _) in enumerate(fake.opds_logins)
                            if uid == int(m[1]) and i + 1 not in fake.deleted_opds]
                    return self._reply(200, {"userId": int(m[1]), "opdsUsers": mine, "koreader": None})
                m = re.match(r"/api/v1/users/(\d+)/content-restrictions$", p)
                if m:
                    rs = [{"id": 9, "userId": KID_ID, "restrictionType": "TAG", "mode": "ALLOW_ONLY", "value": "kid:test"}]
                    return self._reply(200, rs if int(m[1]) == KID_ID else [])
                self._reply(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


class Client:
    """A browser with a cookie jar that doesn't follow redirects."""

    def __init__(self, base):
        self.base, self.cookie = base, None

    def request(self, method, path, form=None, json_body=None):
        headers, data = {}, None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = self.cookie

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(urllib.request.Request(self.base + path, data=data, method=method, headers=headers)) as resp:
                status, hdrs, body = resp.status, resp.headers, resp.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                status, hdrs, body = e.code, e.headers, e.read().decode()
        set_cookie = hdrs.get("Set-Cookie")
        if set_cookie:
            value = set_cookie.split(";")[0]
            self.cookie = None if value.endswith("=") else value
        return status, hdrs, body

    def csrf(self, body):
        return re.search(r'name="csrf" value="([^"]+)"', body)[1]


class PairingTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeGrimmory()
        self.config = gp.Config(grimmory_url=self.fake.url, device_server_url="https://gateway.example.test",
                                public_url="http://pair.example.test", listen_host="127.0.0.1", listen_port=0,
                                poll_interval=1)
        self.server = gp.make_server(self.config)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.kindle = Client(self.base)
        self.phone = Client(self.base)

    def tearDown(self):
        for server in (self.server, self.fake.server):
            server.shutdown()
            server.server_close()

    def start(self):
        status, _, body = self.kindle.request("POST", "/pair/device", json_body={"device_name": "Kindle Voyage"})
        self.assertEqual(status, 200)
        return json.loads(body)

    def poll(self, device_code):
        status, _, body = self.kindle.request("POST", "/pair/token", json_body={"device_code": device_code})
        return status, json.loads(body)

    def ack(self, device_code):
        status, _, body = self.kindle.request("POST", "/pair/ack", json_body={"device_code": device_code})
        return status, json.loads(body)

    def sign_in(self, user=ADMIN):
        status, hdrs, _ = self.phone.request("POST", "/pair/login", form={"username": user[0], "password": user[1]})
        return status, hdrs

    def approve(self, start, **options):
        status, _, body = self.phone.request("GET", "/pair")
        csrf = self.phone.csrf(body)
        status, hdrs, _ = self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": start["user_code"].lower()})
        self.assertEqual(status, 303)
        location = hdrs["Location"]
        status, _, body = self.phone.request("GET", location)
        self.assertEqual(status, 200)
        self.assertIn("Kindle Voyage", body)
        form = {"csrf": csrf, "p": location.split("p=")[1], "user_id": str(options.pop("user_id", KID_ID))}
        form.update({k: "on" for k, v in options.items() if v})
        return self.phone.request("POST", "/pair/approve", form=form), form

    def test_device_start_returns_rfc8628_fields(self):
        start = self.start()
        self.assertRegex(start["user_code"], r"^[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}$")
        self.assertGreaterEqual(len(start["device_code"]), 40)
        self.assertEqual(start["verification_uri"], "http://pair.example.test/pair")
        status, pending = self.poll(start["device_code"])
        self.assertEqual((status, pending["error"]), (400, "authorization_pending"))
        self.assertTrue(590 <= pending["expires_in"] <= 600, pending)

    def test_polling_too_fast_gets_slow_down(self):
        start = self.start()
        s = gp.Config(**{**self.server.RequestHandlerClass.config.__dict__, "poll_interval": 10})
        self.server.RequestHandlerClass.config = s
        self.poll(start["device_code"])
        self.assertEqual(self.poll(start["device_code"])[1]["error"], "slow_down")

    def test_unknown_device_code_is_expired(self):
        self.assertEqual(self.poll("not-a-code"), (400, {"error": "expired_token"}))

    def test_wrong_password_cannot_sign_in(self):
        status, _ = self.sign_in(("admin", "wrong"))
        self.assertEqual(status, 401)
        self.assertIsNone(self.phone.cookie)
        status, _ = self.sign_in(READER)  # any Grimmory user can sign in
        self.assertEqual(status, 303)
        self.assertIsNotNone(self.phone.cookie)

    def test_full_pairing_delivers_settings_once(self):
        start = self.start()
        status, hdrs = self.sign_in()
        self.assertEqual(status, 303)
        self.assertIn("HttpOnly", hdrs["Set-Cookie"])
        self.assertIn("SameSite=Strict", hdrs["Set-Cookie"])
        (status, _, body), form = self.approve(start, kosync=True, opds=True, library_sync=True, mirror=True)
        self.assertEqual(status, 200, body)
        self.assertIn("[Magic] kidtest", body)
        self.assertIn("[Library] Books &amp; More", body)
        self.assertNotIn(self.fake.opds_logins[0][2], body)  # the generated password is never shown
        self.assertEqual(self.poll(start["device_code"])[1]["error"], "authorization_pending")
        self.assertEqual(self.fake.koreader, {})  # the sync login is only replaced when the settings are sent

        status, _, body = self.phone.request("POST", "/pair/finish", form={
            "csrf": form["csrf"], "p": form["p"], "feed": "/api/v1/opds/catalog?magicShelfId=3"})
        self.assertEqual(status, 200, body)
        time.sleep(1.1)
        status, bundle = self.poll(start["device_code"])
        self.assertEqual(status, 200)

        kid_opds = self.fake.opds_logins[0]
        self.assertEqual(kid_opds[0], KID_ID)
        self.assertTrue(kid_opds[1].startswith("kidtest-kindle-voyage-"))
        ko = self.fake.koreader[KID_ID]
        self.assertEqual((ko["username"], ko["syncEnabled"]), ("kidtest-kosync", True))
        self.assertEqual(bundle["kosync"], {"custom_server": "https://gateway.example.test/api/koreader",
                                            "username": "kidtest-kosync", "auto_sync": True,
                                            "userkey": hashlib.md5(ko["password"].encode()).hexdigest()})
        self.assertNotIn("password", bundle["kosync"])
        self.assertEqual(bundle["opds"], {"title": "Grimmory", "url": "https://gateway.example.test/api/v1/opds",
                                          "username": kid_opds[1], "password": kid_opds[2]})
        ls = bundle["library_sync"]
        self.assertEqual((ls["server_url"], ls["username"], ls["password"]), ("https://gateway.example.test", kid_opds[1], kid_opds[2]))
        self.assertEqual((ls["selected_feed"], ls["selected_feed_label"], ls["mirror_selected_sync_source"]),
                         ("/api/v1/opds/catalog?magicShelfId=3", "[Magic] kidtest", True))
        self.assertEqual((ls["api_username"], ls["api_password"], ls["sync_author_images"]), ("", "", False))
        self.assertEqual(bundle["reader"]["username"], "kidtest")
        # Until the Kindle confirms, it can fetch the same settings again (a lost reply) ...
        time.sleep(1.1)
        self.assertEqual(self.poll(start["device_code"]), (200, bundle))
        # ... and once it has confirmed they are gone.
        self.assertEqual(self.ack(start["device_code"]), (200, {}))
        self.assertEqual(self.poll(start["device_code"]), (400, {"error": "expired_token"}))
        self.assertEqual(self.ack(start["device_code"]), (200, {}))  # repeating it changes nothing

    def test_metadata_account_copies_libraries_and_restrictions(self):
        start = self.start()
        self.sign_in()
        (status, _, body), form = self.approve(start, library_sync=True, metadata_account=True)
        self.assertEqual(status, 200, body)
        self.phone.request("POST", "/pair/finish", form={"csrf": form["csrf"], "p": form["p"], "feed": gp.ALL_BOOKS})
        bundle = self.poll(start["device_code"])[1]
        reg = self.fake.registered[0]
        self.assertTrue(reg["username"].startswith("kidtest-meta-kindle-voyage-"))
        self.assertEqual(reg["selectedLibraries"], [1])
        self.assertFalse(any(k.startswith("permission") and v for k, v in reg.items()))
        self.assertEqual(self.fake.restrictions_added, [(101, {"restrictionType": "TAG", "mode": "ALLOW_ONLY", "value": "kid:test"})])
        ls = bundle["library_sync"]
        self.assertEqual((ls["api_username"], ls["api_password"], ls["sync_author_images"]), (reg["username"], reg["password"], True))
        self.assertEqual((ls["selected_feed"], ls["mirror_selected_sync_source"]), ("", False))
        self.assertNotIn("kosync", bundle)
        self.assertNotIn("opds", bundle)

    def test_pairing_again_replaces_this_kindles_earlier_logins(self):
        def pair():
            start = self.start()
            (status, _, body), form = self.approve(start, opds=True, library_sync=True, metadata_account=True)
            self.assertEqual(status, 200, body)
            self.phone.request("POST", "/pair/finish", form={"csrf": form["csrf"], "p": form["p"], "feed": gp.ALL_BOOKS})
            return self.poll(start["device_code"])[1]

        self.sign_in()
        first = pair()
        # An unrelated OPDS login of the same reader (another Kindle) must survive.
        self.fake.opds_logins.append((KID_ID, "kidtest-kindle-paperwh-ab12", "x"))
        second = pair()
        self.assertNotEqual(first["opds"]["username"], second["opds"]["username"])
        self.assertEqual(self.fake.deleted_opds, [1])  # the first pairing's login only
        self.assertEqual(self.fake.deleted_users, [101])  # the first metadata account
        self.assertEqual([u["username"] for u in self.fake.users if u["id"] > 100], [second["library_sync"]["api_username"]])
        # Metadata accounts are never offered as readers.
        status, _, body = self.phone.request("GET", "/pair")
        start = self.start()
        _, hdrs, _ = self.phone.request("POST", "/pair/code", form={"csrf": self.phone.csrf(body), "user_code": start["user_code"]})
        _, _, page = self.phone.request("GET", hdrs["Location"])
        self.assertIn("kidtest", page)
        self.assertNotIn("-meta-", page)

    def test_progress_sync_only_finishes_without_shelf_step(self):
        start = self.start()
        self.sign_in()
        (status, _, body), _ = self.approve(start, kosync=True)
        self.assertEqual(status, 200)
        self.assertIn("Done.", body)
        bundle = self.poll(start["device_code"])[1]
        self.assertEqual(set(bundle) & {"kosync", "opds", "library_sync"}, {"kosync"})
        self.assertEqual(self.fake.opds_logins, [])

    def test_reader_without_permission_is_refused(self):
        start = self.start()
        self.sign_in()
        (status, _, body), _ = self.approve(start, user_id=6, opds=True)
        self.assertEqual(status, 400)
        self.assertIn("OPDS permission", body)
        self.assertEqual(self.fake.opds_logins, [])

    def test_forms_need_the_session_csrf_token(self):
        start = self.start()
        self.sign_in()
        status, _, body = self.phone.request("POST", "/pair/code", form={"csrf": "forged", "user_code": start["user_code"]})
        self.assertEqual(status, 400)
        status, _, body = Client(self.base).request("POST", "/pair/code", form={"user_code": start["user_code"]})
        self.assertIn("Sign in", body)  # no session: the login form

    def test_wrong_codes_are_limited(self):
        self.start()
        self.sign_in()
        csrf = self.phone.csrf(self.phone.request("GET", "/pair")[2])
        for _ in range(5):
            self.assertEqual(self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": "BBBB-BBBB"})[0], 404)
        self.assertEqual(self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": "BBBB-BBBB"})[0], 429)

    def test_deny(self):
        start = self.start()
        self.sign_in()
        csrf = self.phone.csrf(self.phone.request("GET", "/pair")[2])
        location = self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": start["user_code"]})[1]["Location"]
        self.phone.request("POST", "/pair/deny", form={"csrf": csrf, "p": location.split("p=")[1]})
        self.assertEqual(self.poll(start["device_code"]), (400, {"error": "access_denied"}))

    def test_codes_expire(self):
        self.server.RequestHandlerClass.store.config = gp.Config(**{**self.config.__dict__, "code_ttl": 0})
        start = self.start()
        time.sleep(0.05)
        self.assertEqual(self.poll(start["device_code"]), (400, {"error": "expired_token"}))

    def test_pages_escape_device_names(self):
        status, _, body = self.kindle.request("POST", "/pair/device", json_body={"device_name": "<script>x</script>"})
        start = json.loads(body)
        self.sign_in()
        csrf = self.phone.csrf(self.phone.request("GET", "/pair")[2])
        location = self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": start["user_code"]})[1]["Location"]
        body = self.phone.request("GET", location)[2]
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)

    # ── nothing half done: checks first, undo on failure, sync login replaced last ──

    def finish(self, form, feed=gp.ALL_BOOKS):
        return self.phone.request("POST", "/pair/finish", form={"csrf": form["csrf"], "p": form["p"], "feed": feed})

    def test_permissions_are_checked_before_anything_is_created(self):
        start = self.start()
        self.sign_in()
        (status, _, body), _ = self.approve(start, user_id=8, opds=True, kosync=True)  # has OPDS, lacks KOReader sync
        self.assertEqual(status, 400)
        self.assertIn("KOReader sync permission", body)
        self.assertEqual((self.fake.opds_logins, self.fake.koreader), ([], {}))

    def test_failed_approval_removes_what_it_created_and_can_be_retried(self):
        start = self.start()
        self.sign_in()
        self.fake.fail_on = {"restrictions"}
        (status, _, body), _ = self.approve(start, kosync=True, library_sync=True, metadata_account=True)
        self.assertEqual(status, 502, body)
        self.assertEqual(self.fake.deleted_opds, [1])    # the OPDS login made before the failure
        self.assertEqual(self.fake.deleted_users, [101])  # the half-set-up metadata account
        self.assertEqual(self.fake.koreader, {})          # the reader's sync login was never touched
        self.fake.fail_on = set()
        (status, _, body), form = self.approve(start, kosync=True, library_sync=True, metadata_account=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.finish(form)[0], 200)
        self.assertEqual(self.poll(start["device_code"])[0], 200)

    def test_failed_send_can_be_repeated_from_the_same_page(self):
        start = self.start()
        self.sign_in()
        (status, _, body), form = self.approve(start, kosync=True, library_sync=True)
        self.fake.fail_on = {"koreader"}
        self.assertEqual(self.finish(form)[0], 502)
        self.assertEqual(self.poll(start["device_code"])[1]["error"], "authorization_pending")
        self.assertEqual(self.fake.deleted_opds, [])  # kept: the admin sends again
        self.fake.fail_on = set()
        self.assertEqual(self.finish(form)[0], 200)
        status, bundle = self.poll(start["device_code"])
        self.assertEqual(status, 200)
        self.assertEqual(bundle["kosync"]["userkey"], hashlib.md5(self.fake.koreader[KID_ID]["password"].encode()).hexdigest())

    def test_failed_send_without_a_second_step_takes_the_logins_back(self):
        start = self.start()
        self.sign_in()
        self.fake.fail_on = {"koreader"}
        (status, _, body), _ = self.approve(start, kosync=True, opds=True)
        self.assertEqual(status, 502, body)
        self.assertEqual(self.fake.deleted_opds, [1])
        self.assertEqual(self.poll(start["device_code"])[1]["error"], "authorization_pending")
        self.fake.fail_on = set()
        (status, _, body), _ = self.approve(start, kosync=True, opds=True)  # the same code still works
        self.assertEqual(status, 200, body)
        self.assertIn("Done.", body)
        self.assertEqual(self.poll(start["device_code"])[1]["opds"]["username"], self.fake.opds_logins[1][1])

    def test_deny_after_creating_logins_takes_them_back(self):
        start = self.start()
        self.sign_in()
        (status, _, _), form = self.approve(start, opds=True, library_sync=True)
        self.phone.request("POST", "/pair/deny", form={"csrf": form["csrf"], "p": form["p"]})
        self.assertEqual(self.fake.deleted_opds, [1])
        self.assertEqual(self.poll(start["device_code"]), (400, {"error": "access_denied"}))

    def test_second_tap_does_not_do_a_step_twice(self):
        start = self.start()
        self.sign_in()
        (status, _, body), form = self.approve(start, kosync=True, library_sync=True)
        status, _, body = self.phone.request("POST", "/pair/approve", form=form)  # "Create logins" again
        self.assertEqual(status, 200)
        self.assertIn("Send to the Kindle", body)
        self.assertEqual(len(self.fake.opds_logins), 1)
        # Reopening the link from the code page also lands on the second step.
        status, _, body = self.phone.request("GET", "/pair/approve?p=" + form["p"])
        self.assertIn("Send to the Kindle", body)
        self.assertEqual(self.finish(form)[0], 200)
        status, _, body = self.finish(form)  # "Send to the Kindle" again
        self.assertEqual(status, 200)
        self.assertIn("Already sent", body)
        self.assertEqual(self.fake.koreader_sets, 1)

    def test_a_step_already_running_is_not_started_again(self):
        start = self.start()
        self.sign_in()
        store = self.server.RequestHandlerClass.store
        pairing = store.by_user_code(start["user_code"])
        self.assertTrue(store.claim(pairing))  # as if the first tap were still talking to Grimmory
        (status, _, body), _ = self.approve(start, opds=True)
        self.assertEqual(status, 409)
        self.assertEqual(self.fake.opds_logins, [])
        store.release(pairing)

    def test_code_stays_alive_once_an_admin_has_entered_it(self):
        self.server.RequestHandlerClass.store.config = gp.Config(**{**self.config.__dict__, "code_ttl": 1, "approval_grace": 30})
        start = self.start()
        self.sign_in()
        (status, _, body), form = self.approve(start, kosync=True, library_sync=True)  # enters the code within the second
        time.sleep(1.2)                                                             # the original lifetime is over
        status, pending = self.poll(start["device_code"])
        self.assertEqual(pending["error"], "authorization_pending")
        self.assertTrue(20 <= pending["expires_in"] <= 30, pending)  # what the plugin moves its own deadline to
        self.assertEqual(self.finish(form)[0], 200)
        self.assertEqual(self.poll(start["device_code"])[0], 200)

    # ── delivery survives one lost reply ──

    def test_unconfirmed_settings_are_dropped_when_the_window_ends(self):
        self.server.RequestHandlerClass.config = gp.Config(**{**self.config.__dict__, "redeliver_window": 1})
        start = self.start()
        self.sign_in()
        self.approve(start, kosync=True)
        self.assertEqual(self.poll(start["device_code"])[0], 200)
        time.sleep(1.2)
        self.assertEqual(self.poll(start["device_code"]), (400, {"error": "expired_token"}))

    def test_confirming_early_or_with_a_wrong_code_drops_nothing(self):
        start = self.start()
        self.sign_in()
        self.assertEqual(self.ack("not-a-code"), (200, {}))
        self.assertEqual(self.ack(start["device_code"]), (200, {}))  # nothing delivered yet
        self.assertEqual(self.poll(start["device_code"])[1]["error"], "authorization_pending")
        self.approve(start, kosync=True)
        self.assertEqual(self.ack(start["device_code"]), (200, {}))  # approved, but the Kindle hasn't fetched it
        self.assertEqual(self.poll(start["device_code"])[0], 200)

    # ── every failure is a response, never a closed connection ──

    def approval_link(self, start):
        csrf = self.phone.csrf(self.phone.request("GET", "/pair")[2])
        return self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": start["user_code"]})[1]["Location"]

    def test_grimmory_trouble_on_a_page_gives_an_error_page(self):
        start = self.start()
        self.sign_in()
        location = self.approval_link(start)
        self.fake.fail_on = {"users"}
        status, _, body = self.phone.request("GET", location)
        self.assertEqual(status, 502)
        self.assertIn('href="/pair"', body)
        self.fake.server.shutdown()
        self.fake.server.server_close()  # Grimmory gone altogether
        status, _, body = self.phone.request("GET", location)
        self.assertEqual(status, 502)
        self.assertIn("Grimmory unreachable", body)

    def test_reader_id_must_be_a_number(self):
        start = self.start()
        self.sign_in()
        (status, _, body), _ = self.approve(start, user_id="abc", opds=True)
        self.assertEqual(status, 400)
        self.assertIn("Pick a reader", body)

    def test_unexpected_errors_give_a_500_not_a_closed_connection(self):
        def boom(*a, **k):
            raise RuntimeError("unexpected")

        handler = self.server.RequestHandlerClass
        start = self.start()
        self.sign_in()
        handler.pairer.approve = boom
        (status, _, body), _ = self.approve(start, opds=True)
        self.assertEqual(status, 500)
        self.assertIn("Something went wrong", body)
        self.assertNotIn("unexpected", body)  # details go to the log, not the page
        handler.store.start = boom
        status, _, body = self.kindle.request("POST", "/pair/device", json_body={"device_name": "Kindle"})
        self.assertEqual((status, json.loads(body)), (500, {"error": "server_error"}))

    # ── a reader pairs their own Kindle ──

    def test_reader_pairs_their_own_kindle_through_their_own_endpoints(self):
        start = self.start()
        self.assertEqual(self.sign_in(READER)[0], 303)
        csrf = self.phone.csrf(self.phone.request("GET", "/pair")[2])
        location = self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": start["user_code"]})[1]["Location"]
        page = self.phone.request("GET", location)[2]
        self.assertNotIn("<select", page)             # no reader picker
        self.assertIn("For you", page)
        self.assertIn("only a Grimmory admin can create one", page)
        self.assertNotIn('name="metadata_account"', page)
        # A forged form (another reader, a metadata account) changes nothing: the reader is paired as themselves.
        form = {"csrf": csrf, "p": location.split("p=")[1], "user_id": str(KID_ID),
                "kosync": "on", "opds": "on", "library_sync": "on", "metadata_account": "on"}
        status, _, body = self.phone.request("POST", "/pair/approve", form=form)
        self.assertEqual(status, 200, body)
        self.assertIn("Logins created for <b>Rea Der</b>", body)
        self.assertEqual(self.fake.registered, [])     # no metadata account
        self.assertEqual(self.fake.opds_logins, [])    # nothing through the admin endpoints
        self.assertEqual(len(self.fake.own_opds), 1)
        self.assertEqual(self.fake.own_opds[0]["userId"], READER_ID)
        self.assertTrue(self.fake.own_opds[0]["username"].startswith("reader-kindle-voyage-"))
        self.assertIn("replaces your KOReader sync login", body)

        status, _, body = self.finish(form, "/api/v1/opds/catalog?magicShelfId=3")
        self.assertEqual(status, 200, body)
        self.assertIn("Library Sync keeps: <b>[Magic] kidtest</b>", body)
        self.assertIn("only a Grimmory admin can create one", body)
        bundle = self.poll(start["device_code"])[1]
        self.assertEqual(bundle["reader"]["username"], "reader")
        ko = self.fake.own_koreader[READER_ID]
        self.assertEqual(bundle["kosync"]["username"], "reader-kosync")
        self.assertEqual(bundle["kosync"]["userkey"], hashlib.md5(ko["password"].encode()).hexdigest())
        self.assertTrue(self.fake.own_sync_enabled[READER_ID], "sync switched on after the login was set")
        self.assertEqual(self.fake.koreader, {})       # the kid's sync login untouched
        ls = bundle["library_sync"]
        self.assertEqual((ls["username"], ls["api_username"], ls["sync_author_images"]),
                         (self.fake.own_opds[0]["username"], "", False))
        self.assertEqual(bundle["notes"], [gp.NO_METADATA_NOTE])
        self.assertEqual(self.fake.admin_calls_by_others, [])  # never tried an admin endpoint

    def test_reader_pairing_again_replaces_their_earlier_login_for_this_kindle(self):
        self.sign_in(READER)
        self.fake.own_opds.append({"id": 400, "userId": READER_ID, "username": "reader-kindle-paperwh-ab12", "password": "x"})
        names = []
        for _ in range(2):
            start = self.start()
            (status, _, body), _ = self.approve(start, opds=True)
            self.assertEqual(status, 200, body)
            names.append(self.poll(start["device_code"])[1]["opds"]["username"])
        self.assertEqual([o["username"] for o in self.fake.own_opds], ["reader-kindle-paperwh-ab12", names[1]])
        self.assertEqual(self.fake.admin_calls_by_others, [])

    def test_reader_without_permissions_sees_them_off_and_is_refused(self):
        start = self.start()
        self.sign_in(PLAIN)
        csrf = self.phone.csrf(self.phone.request("GET", "/pair")[2])
        location = self.phone.request("POST", "/pair/code", form={"csrf": csrf, "user_code": start["user_code"]})[1]["Location"]
        page = self.phone.request("GET", location)[2]
        self.assertIn('name="kosync" disabled', page)
        self.assertIn('name="opds" disabled', page)
        self.assertIn("needs the OPDS permission", page)
        status, _, body = self.phone.request("POST", "/pair/approve", form={
            "csrf": csrf, "p": location.split("p=")[1], "opds": "on"})
        self.assertEqual(status, 400)
        self.assertIn("OPDS permission", body)
        self.assertEqual((self.fake.own_opds, self.fake.admin_calls_by_others), ([], []))

    def test_reader_failed_send_takes_their_own_login_back(self):
        start = self.start()
        self.sign_in(READER)
        self.fake.fail_on = {"koreader"}
        (status, _, body), _ = self.approve(start, kosync=True, opds=True)
        self.assertEqual(status, 502, body)
        self.assertEqual((len(self.fake.own_deleted), self.fake.own_opds), (1, []))
        self.assertEqual(self.fake.admin_calls_by_others, [])

    def test_an_admin_pairing_for_themselves_uses_their_own_endpoints(self):
        start = self.start()
        self.sign_in()
        (status, _, body), _ = self.approve(start, user_id=1, kosync=True, opds=True)
        self.assertEqual(status, 200, body)
        self.assertEqual((self.fake.opds_logins, self.fake.koreader), ([], {}))  # no admin endpoint
        self.assertEqual([o["userId"] for o in self.fake.own_opds], [1])
        self.assertTrue(self.fake.own_sync_enabled[1])

    def test_only_whoever_created_the_logins_can_carry_on(self):
        start = self.start()
        self.sign_in()  # the admin drafts logins for the kid
        (status, _, body), form = self.approve(start, kosync=True, library_sync=True)
        self.assertEqual(status, 200, body)
        other = Client(self.base)  # a reader who read the same code off the Kindle
        other.request("POST", "/pair/login", form={"username": READER[0], "password": READER[1]})
        csrf = other.csrf(other.request("GET", "/pair")[2])
        status, hdrs, _ = other.request("POST", "/pair/code", form={"csrf": csrf, "user_code": start["user_code"]})
        self.assertEqual(status, 303)
        status, _, body = other.request("GET", hdrs["Location"])
        self.assertEqual(status, 409)
        self.assertNotIn("[Magic] kidtest", body)  # the kid's shelves aren't shown
        theirs = {"csrf": csrf, "p": form["p"]}
        for path, extra in (("/pair/approve", {"opds": "on"}), ("/pair/finish", {"feed": gp.ALL_BOOKS}), ("/pair/deny", {})):
            status, _, _ = other.request("POST", path, form={**theirs, **extra})
            self.assertEqual(status, 409, path)
        self.assertEqual((self.fake.own_koreader, self.fake.own_opds, self.fake.deleted_opds), ({}, [], []))
        self.assertEqual(self.poll(start["device_code"])[1]["error"], "authorization_pending")
        self.assertEqual(self.finish(form)[0], 200)  # the admin still can
        self.assertEqual(self.poll(start["device_code"])[1]["reader"]["username"], "kidtest")

    # ── the shelf is chosen, never assumed ──

    def test_no_shelf_is_chosen_in_advance_and_send_needs_one(self):
        start = self.start()
        self.sign_in()
        (status, _, body), form = self.approve(start, kosync=True, library_sync=True)
        self.assertEqual(status, 200, body)
        self.assertNotIn("checked", body)
        self.assertEqual(body.count('type="radio" name="feed"'), 3)  # two sources and "All books"
        self.assertEqual(body.count(" required>"), 3)
        for feed in ("", "/api/v1/opds/catalog?magicShelfId=999"):
            status, _, body = self.finish(form, feed)
            self.assertEqual(status, 400, feed)
            self.assertIn("Pick what Library Sync keeps", body)
        self.assertEqual(self.fake.koreader, {})  # nothing sent, the sync login untouched
        self.assertEqual(self.poll(start["device_code"])[1]["error"], "authorization_pending")
        status, _, body = self.finish(form, "/api/v1/opds/catalog?libraryId=1")
        self.assertEqual(status, 200, body)
        self.assertIn("Library Sync keeps: <b>[Library] Books &amp; More</b>", body)

    def test_all_books_is_an_explicit_choice_and_can_be_mirrored(self):
        start = self.start()
        self.sign_in()
        (status, _, body), form = self.approve(start, library_sync=True, mirror=True)
        self.assertIn("Mirror tidies only the shelf chosen here", body)
        status, _, body = self.finish(form, gp.ALL_BOOKS)
        self.assertIn("Library Sync keeps: <b>All books this reader can see</b>", body)
        ls = self.poll(start["device_code"])[1]["library_sync"]
        self.assertEqual((ls["selected_feed"], ls["selected_feed_label"], ls["mirror_selected_sync_source"]), ("", "", True))

    def test_parse_sync_sources_matches_library_sync(self):
        # Library Sync's fetchSyncSources keeps the first acquisition-or-subsection link of an entry.
        feed = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title>
        <link rel="subsection" href="/nav" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>
        <link rel="x" href="/acq" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/></entry>
        <entry><title>No link</title></entry></feed>"""
        self.assertEqual(gp.parse_sync_sources(feed, "[Magic] "), [{"label": "[Magic] A", "href": "/nav"}])
        self.assertEqual(gp.parse_sync_sources(b"not xml", ""), [])


if __name__ == "__main__":
    unittest.main()
