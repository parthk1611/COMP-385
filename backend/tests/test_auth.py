"""Check the Atlas account, HTTP session, and Google callback contracts."""

from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from backend.ignition_demo.auth import AuthError, AuthStore
from backend.ignition_demo.server import SESSION_COOKIE, make_handler


EMAIL = "analyst@example.test"
PASSWORD = "atlas test passphrase"


def cookie_value(headers, name):
    cookies = SimpleCookie()
    for key, value in headers:
        if key == "Set-Cookie":
            cookies.load(value)
    return cookies[name].value


@unittest.skipUnless(find_spec("argon2"), "Install backend/requirements-auth.txt to test Atlas sign-in.")
class AtlasAuthTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "accounts.sqlite3"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(None))
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_port
        self.origin = f"http://127.0.0.1:{self.port}"
        self.auth = AuthStore(self.db_path, self.origin)
        store = SimpleNamespace(metadata={"model": "HGB80"})
        self.server.RequestHandlerClass = make_handler(store, auth=self.auth)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(self, path, *, data=None, cookie=None, origin=None):
        headers = {}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            headers["Origin"] = origin or self.origin
            body = json.dumps(data)
        if cookie is not None:
            headers["Cookie"] = cookie
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as connection:
            connection.request("POST" if data is not None else "GET", path, body, headers)
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()

    def test_password_account_persists_and_logout_revokes_session(self):
        for path in ("/", "/outlook", "/satellite-replay", "/architecture", "/access-pending", "/manage-users"):
            with self.subTest(path=path):
                status, headers, _ = self.request(path)
                self.assertEqual(status, 303)
                self.assertIn(("Location", "/login?" + urlencode({"next": path})), headers)
        for path in ("/api/metadata", "/api/download", "/api/ignition-outlook", "/api/atlas-spread"):
            self.assertEqual(self.request(path)[0], 401)
        self.assertEqual(self.request("/login")[0], 200)
        self.assertFalse(json.loads(self.request("/api/auth/status")[2])["authenticated"])

        credentials = {"email": EMAIL, "password": PASSWORD}
        proposed = {**credentials, "role": "technical_administrator", "next": "/outlook"}
        status, headers, body = self.request("/api/auth/register", data=proposed)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["destination"], "/access-pending")
        token = cookie_value(headers, SESSION_COOKIE)
        cookie = f"{SESSION_COOKIE}={token}"
        self.assertTrue(any("HttpOnly; SameSite=Lax" in value for key, value in headers if key == "Set-Cookie"))
        self.assertEqual(json.loads(self.request("/api/auth/status", cookie=cookie)[2])["role"], "unassigned")
        self.assertEqual(self.request("/api/metadata", cookie=cookie)[0], 403)
        self.assertEqual(self.request("/access-pending", cookie=cookie)[0], 200)
        for path in ("/outlook", "/satellite-replay", "/architecture"):
            self.assertEqual(dict(self.request(path, cookie=cookie)[1])["Location"], "/access-pending")
        self.assertEqual(self.request("/api/auth/register", data=credentials)[0], 409)
        self.assertEqual(self.request("/api/auth/login", data={**credentials, "password": "incorrect"})[0], 401)
        self.assertEqual(self.request("/api/auth/logout", data={}, cookie=cookie)[0], 200)
        self.assertEqual(self.request("/api/metadata", cookie=cookie)[0], 401)

        with closing(sqlite3.connect(self.db_path)) as db:
            digest = db.execute("SELECT password_hash FROM users WHERE email = ?", (EMAIL,)).fetchone()[0]
        self.assertTrue(digest.startswith("$argon2id$"))
        self.assertNotIn(PASSWORD, digest)
        self.auth = AuthStore(self.db_path, self.origin)
        self.server.RequestHandlerClass = make_handler(SimpleNamespace(metadata={}), auth=self.auth)
        status, _, _ = self.request("/api/auth/login", data=credentials)
        self.assertEqual(status, 200)

    def test_report_role_permissions_and_session_revocation(self):
        credentials = {"email": EMAIL, "password": PASSWORD}
        _, headers, _ = self.request("/api/auth/register", data=credentials)
        old_cookie = f"{SESSION_COOKIE}={cookie_value(headers, SESSION_COOKIE)}"
        self.assertTrue(self.auth.assign_role(EMAIL, "analyst"))
        self.assertEqual(self.request("/api/metadata", cookie=old_cookie)[0], 401)
        status, headers, body = self.request("/api/auth/login", data={**credentials, "next": "/outlook"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["destination"], "/outlook")
        analyst_cookie = f"{SESSION_COOKIE}={cookie_value(headers, SESSION_COOKIE)}"
        self.assertEqual(json.loads(self.request("/api/metadata", cookie=analyst_cookie)[2]), {"model": "HGB80"})
        self.assertEqual(self.request("/satellite-replay", cookie=analyst_cookie)[0], 200)
        self.assertEqual(self.request("/manage-users", cookie=analyst_cookie)[0], 403)
        self.assertEqual(self.request("/api/outlook-view/dates", cookie=analyst_cookie)[0], 403)
        viewer_case = {"date": "2026-12-12", "gridId": "ofr10km_0_0"}
        self.assertEqual(self.request("/api/outlook-view/spread", data=viewer_case, cookie=analyst_cookie)[0], 403)
        self.assertEqual(self.request("/api/community/outlook", cookie=analyst_cookie)[0], 404)
        self.assertEqual(dict(self.request("/community", cookie=analyst_cookie)[1])["Location"], "/")

        self.assertTrue(self.auth.assign_role(EMAIL, "technical_administrator"))
        self.assertEqual(self.request("/api/metadata", cookie=analyst_cookie)[0], 401)
        status, headers, body = self.request("/api/auth/login", data={**credentials, "next": "/outlook"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["destination"], "/manage-users")
        administrator_cookie = f"{SESSION_COOKIE}={cookie_value(headers, SESSION_COOKIE)}"
        self.assertEqual(self.request("/manage-users", cookie=administrator_cookie)[0], 200)
        self.assertEqual(self.request("/api/outlook-view/dates", cookie=administrator_cookie)[0], 403)
        self.assertEqual(self.request("/api/outlook-view/spread", data=viewer_case, cookie=administrator_cookie)[0], 403)
        for path in ("/api/metadata", "/api/ignition-cells", "/api/atlas-spread", "/app.js"):
            self.assertEqual(self.request(path, cookie=administrator_cookie)[0], 403)
        self.assertEqual(dict(self.request("/satellite-replay", cookie=administrator_cookie)[1])["Location"],
                         "/manage-users")
        self.assertTrue(self.auth.assign_role(EMAIL, "unassigned"))
        self.assertEqual(self.request("/api/admin/users", cookie=administrator_cookie)[0], 401)

    def test_outlook_viewer_has_only_viewer_forecast_and_spread(self):
        day, grid_id = "2026-12-12", "ofr10km_0_0"
        input_case = {"date": day, "gridId": grid_id}
        spread_path = "/api/outlook-view/spread"
        self.assertEqual(self.request(spread_path, data=input_case)[0], 401)

        self.auth.register(EMAIL, PASSWORD)
        self.assertTrue(self.auth.assign_role(EMAIL, "outlook_viewer"))
        status, headers, body = self.request("/api/auth/login", data={"email": EMAIL, "password": PASSWORD,
                                                                    "next": "/satellite-replay"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["destination"], "/outlook-view")
        viewer_cookie = f"{SESSION_COOKIE}={cookie_value(headers, SESSION_COOKIE)}"
        self.assertEqual(self.request("/outlook-view", cookie=viewer_cookie)[0], 200)
        self.assertEqual(self.request(spread_path, data=input_case, cookie=viewer_cookie,
                                      origin="http://localhost:8000")[0], 403)
        for path in ("/", "/satellite-replay", "/architecture"):
            self.assertEqual(dict(self.request(path, cookie=viewer_cookie)[1])["Location"], "/outlook-view")
        for path in ("/api/metadata", "/api/download", "/api/ignition-outlook", "/api/atlas-spread",
                     "/manage-users", "/api/admin/users"):
            self.assertEqual(self.request(path, cookie=viewer_cookie)[0], 403)

        source_dates = {"rows": [{"date": day, "cells": 1, "weather_cells_used": 1,
                                 "outside_evaluated_season": True}], "model": "research"}
        source_day = {"cells": [{"grid_id": grid_id, "date": day, "region": "Northwest",
                                 "priority": True, "weather_days_used": 1, "probability": 0.004,
                                 "candidate_probability": 0.005}]}
        source_scenario = {"date": day, "scenarios": [{"grid_id": grid_id, "probability": 0.004, "result": {
            "start": {"grid_id": grid_id, "hours": 6, "x_3978": 5000, "y_3978": 5000},
            "fine_cells": {"west": 4955, "north": 5045, "pixel_m": 90,
                           "rows": [0, 1], "cols": [0, 0], "minutes": [0, 47]},
            "summary": {"area_ha": 1.62}, "spread": True, "moisture_source": "GWIS / ECMWF",
            "hourly_weather": [{"ignored": True}],
        }}]}
        with patch("backend.ignition_demo.server.HTTPConnection") as outlook:
            connection = outlook.return_value
            upstream = connection.getresponse.return_value.__enter__.return_value
            upstream.status = 200
            upstream.headers.get_content_type.return_value = "application/json"
            upstream.read.side_effect = [json.dumps(v).encode() for v in (source_dates, source_day, source_scenario)]
            status, _, body = self.request("/api/outlook-view/dates", cookie=viewer_cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"rows": [{"date": day, "source": "weather", "outsideSeason": True}]})
            status, _, body = self.request(f"/api/outlook-view/day?date={day}", cookie=viewer_cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["areas"],
                             [{"id": grid_id, "x": 5000, "y": 5000, "region": "Northwest", "probability": 0.004}])
            status, _, body = self.request(spread_path, data=input_case, cookie=viewer_cookie)
            self.assertEqual(status, 200)
            result = json.loads(body)
            self.assertTrue(result["available"] and result["spread"])
            self.assertEqual(result["fine_cells"]["minutes"], [0, 47])
            self.assertEqual(result["moistureSource"], "GWIS / ECMWF")
            self.assertNotIn("hourly_weather", result)
            connection.request.assert_called_with("GET", f"/api/atlas-spread?date={day}&grid_id={grid_id}")
        self.assertEqual(self.request(spread_path, data={**input_case, "gridId": "invalid"}, cookie=viewer_cookie)[0],
                         400)

    def test_migrate_existing_account_and_session(self):
        user = self.auth.register(EMAIL, PASSWORD)
        token = self.auth.new_session(user)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("ALTER TABLE users DROP COLUMN role")
        migrated = AuthStore(self.db_path, self.origin)
        self.assertEqual(migrated.login(EMAIL, PASSWORD), user)
        self.assertEqual(migrated.role_for_session(token), "unassigned")

    def test_migrate_roles_in_existing_database(self):
        self.auth.register(EMAIL, PASSWORD)
        with closing(sqlite3.connect(self.db_path)) as db:
            digest = db.execute("SELECT password_hash FROM users WHERE email = ?", (EMAIL,)).fetchone()[0]
        old_roles = {"community": "unassigned", "analyst": "analyst",
                     "firefighter": "analyst", "admin": "technical_administrator"}
        legacy_path = Path(self.directory.name) / "roles.sqlite3"
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.executescript("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'community' CHECK (role IN ('community', 'analyst', 'firefighter', 'admin'))
                );
                CREATE TABLE sessions (
                    token_digest TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                    expires_at INTEGER NOT NULL
                );
            """)
            for user_id, role in enumerate(old_roles, 1):
                db.execute("INSERT INTO users VALUES (?, ?, ?, ?)", (user_id, role + "@example.test", digest, role))
                db.execute("INSERT INTO sessions VALUES (?, ?, 9999999999)",
                           (sha256((str(user_id) * 43).encode()).hexdigest(), user_id))
        migrated = AuthStore(legacy_path, self.origin)
        for user_id, (old, new) in enumerate(old_roles.items(), 1):
            with self.subTest(old_role=old):
                self.assertEqual(migrated.login(old + "@example.test", PASSWORD), user_id)
                self.assertEqual(migrated.role_for_session(str(user_id) * 43), new)

    def test_legacy_provider_only_account_cannot_authorize(self):
        legacy_path = Path(self.directory.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.execute(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, "
                "password_hash TEXT, google_subject TEXT UNIQUE, role TEXT NOT NULL DEFAULT 'community')"
            )
            db.execute(
                "INSERT INTO users (id, email, google_subject, role) VALUES (1, ?, 'old-subject', 'admin')",
                (EMAIL,),
            )
        legacy = AuthStore(legacy_path, self.origin)
        token = "a" * 43
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.execute("INSERT INTO sessions VALUES (?, 1, 9999999999)", (sha256(token.encode()).hexdigest(),))
        self.assertIsNone(legacy.role_for_session(token))
        with self.assertRaises(AuthError) as duplicate:
            legacy.register(EMAIL, PASSWORD)
        self.assertEqual(duplicate.exception.status, 409)

    def test_auth_post_requires_atlas_origin(self):
        credentials = {"email": EMAIL, "password": PASSWORD}
        status, _, _ = self.request("/api/auth/register", data=credentials, origin="http://localhost:8000")
        self.assertEqual(status, 403)
        self.assertEqual(self.request("/api/auth/register", data=credentials)[0], 201)

    def test_technical_administrator_can_assign_roles(self):
        admin_email = "admin@example.test"
        credentials = {"email": EMAIL, "password": PASSWORD}
        admin_credentials = {"email": admin_email, "password": PASSWORD}
        roster_path = "/api/admin/users"
        assignment_path = roster_path + "/role"
        assignment = {"email": EMAIL, "role": "analyst"}
        self.assertEqual(self.request(roster_path)[0], 401)
        self.assertEqual(self.request(assignment_path, data=assignment)[0], 401)

        _, headers, _ = self.request("/api/auth/register", data=credentials)
        account_session = f"{SESSION_COOKIE}={cookie_value(headers, SESSION_COOKIE)}"
        for path in ("/manage-users", "/manage-users.js", "/manage-users.css", roster_path):
            self.assertEqual(self.request(path, cookie=account_session)[0], 403)
        self.assertEqual(self.request(assignment_path, data=assignment, cookie=account_session)[0], 403)

        self.auth.register(admin_email, PASSWORD)
        self.assertTrue(self.auth.assign_role(admin_email, "technical_administrator"))
        status, headers, body = self.request("/api/auth/login", data={**admin_credentials, "next": "/manage-users"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["destination"], "/manage-users")
        admin_session = f"{SESSION_COOKIE}={cookie_value(headers, SESSION_COOKIE)}"
        self.assertEqual(self.request("/manage-users", cookie=admin_session)[0], 200)
        roster = json.loads(self.request(roster_path, cookie=admin_session)[2])
        self.assertEqual(roster, {"currentEmail": admin_email, "users": [
            {"email": admin_email, "role": "technical_administrator"}, {"email": EMAIL, "role": "unassigned"},
        ]})
        self.assertEqual(self.request(assignment_path, data=assignment, cookie=admin_session,
                                      origin="http://localhost:8000")[0], 403)
        for retired_role in ("admin", "firefighter", "community"):
            self.assertEqual(self.request(assignment_path, data={**assignment, "role": retired_role},
                                          cookie=admin_session)[0], 400)
        self.assertEqual(self.request(assignment_path, data={**assignment, "email": admin_email}, cookie=admin_session)[0], 409)
        status, _, body = self.request(assignment_path, data=assignment, cookie=admin_session)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {**assignment, "changed": True})
        self.assertFalse(json.loads(self.request("/api/auth/status", cookie=account_session)[2])["authenticated"])
        status, headers, body = self.request("/api/auth/login", data={**credentials, "next": "/manage-users"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["destination"], "/")
        analyst_session = f"{SESSION_COOKIE}={cookie_value(headers, SESSION_COOKIE)}"
        self.assertEqual(self.request(roster_path, cookie=analyst_session)[0], 403)
        self.assertEqual(self.request(assignment_path, data=assignment, cookie=analyst_session)[0], 403)
        self.assertFalse(json.loads(self.request(assignment_path, data=assignment, cookie=admin_session)[2])["changed"])
        self.assertEqual(self.request("/api/metadata", cookie=analyst_session)[0], 200)
        self.assertEqual(self.request("/api/auth/google", cookie=admin_session)[0], 404)
        self.assertEqual(self.request("/api/auth/google/callback", cookie=admin_session)[0], 404)
        self.assertNotIn(b"Continue with Google", self.request("/login")[2])
        self.assertNotIn("googleAvailable", json.loads(self.request("/api/auth/status")[2]))


if __name__ == "__main__":
    unittest.main()
