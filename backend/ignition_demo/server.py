"""Loopback-only, dependency-light HTTP service for the historical ignition demo."""
import os
os.environ.setdefault("OMP_NUM_THREADS", "2")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")

import argparse
import csv
import io
import json
import logging
import subprocess
import sys
import threading
import webbrowser
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import joblib
import numpy as np
import pandas as pd
from shapely import box, union_all
from shapely.geometry import mapping
from threadpoolctl import threadpool_limits

from scripts.ignition_modeling.contract import CACHE_VERSION, FEATURE_NAMES, RETAINED_HGB_PARAMS, ROOT, SEED
from scripts.ignition_modeling.data import load_cache
from scripts.ignition_modeling.run import predict_bundle
from scripts.ignition_modeling.weather import sha256
from .auth import (
    ANALYST_PATHS, ANALYST_ROLE, DASHBOARD_PATHS, OUTLOOK_VIEWER_ROLE, TECHNICAL_ADMINISTRATOR_ROLE,
    UNASSIGNED_ROLE, AuthError, AuthStore, landing_path, safe_next,
)
from .common import CACHE, OUTPUT, WEB, alert_policy, checked_probabilities, confusion, nullable, read_json, validate_date
from .outlook_view import validate_viewer_date, validate_viewer_grid_id, viewer_dates, viewer_day, viewer_spread


SPREAD_ROOT = ROOT / "capability_2_fire_spread"
SPREAD_TIMEOUT_S = 600
STATIC_FILES = {
    "/": (WEB / "index.html", "text/html"),
    "/outlook": (WEB / "index.html", "text/html"),
    "/outlook-view": (WEB / "outlook-view.html", "text/html"),
    "/outlook-view.js": (WEB / "outlook-view.js", "text/javascript"),
    "/outlook-view.css": (WEB / "outlook-view.css", "text/css"),
    "/satellite-replay": (WEB / "satellite-replay.html", "text/html"),
    "/app.js": (WEB / "app.js", "text/javascript"),
    "/spread-playback.mjs": (WEB / "spread-playback.mjs", "text/javascript"),
    "/style.css": (WEB / "style.css", "text/css"),
    "/login": (WEB / "login.html", "text/html"),
    "/login.js": (WEB / "login.js", "text/javascript"),
    "/auth-controls.js": (WEB / "auth-controls.js", "text/javascript"),
    "/access-pending": (WEB / "access-pending.html", "text/html"),
    "/manage-users": (WEB / "manage-users.html", "text/html"),
    "/manage-users.js": (WEB / "manage-users.js", "text/javascript"),
    "/manage-users.css": (WEB / "manage-users.css", "text/css"),
    "/architecture": (ROOT / "docs/ignition_demo/architecture.html", "text/html"),
}
AUTH_PUBLIC_FILES = frozenset({"/login", "/login.js", "/style.css", "/favicon.ico"})
ADMIN_USERS = "/api/admin/users"
ADMIN_ROLE = "/api/admin/users/role"
ADMIN_ROUTES = frozenset({"/manage-users", "/manage-users.js", "/manage-users.css", ADMIN_USERS, ADMIN_ROLE})
VIEWER_DATES = "/api/outlook-view/dates"
VIEWER_DAY = "/api/outlook-view/day"
VIEWER_SPREAD = "/api/outlook-view/spread"
VIEWER_ROUTES = frozenset({"/outlook-view", "/outlook-view.js", "/outlook-view.css", VIEWER_DATES, VIEWER_DAY})
OUTLOOK_APIS = frozenset({"/api/ignition-outlook", "/api/ignition-cells", "/api/atlas-spread"})
REPLAY_APIS = frozenset({"/api/predictions", "/api/cell", "/api/download", "/api/spread"})
ANALYST_ROUTES = ANALYST_PATHS | OUTLOOK_APIS | REPLAY_APIS | frozenset({
    "/app.js", "/spread-playback.mjs", "/api/metadata", "/api/grid",
})
ROLE_GET_ROUTES = {
    ANALYST_ROLE: ANALYST_ROUTES,
    OUTLOOK_VIEWER_ROLE: VIEWER_ROUTES,
    TECHNICAL_ADMINISTRATOR_ROLE: ADMIN_ROUTES,
    UNASSIGNED_ROLE: frozenset({"/access-pending"}),
}
SESSION_COOKIE = "atlas_session"


class SpreadUnavailable(RuntimeError):
    """The spread simulation could not run (missing tuning, network failure, bad source data)."""


def spread_parameters(params):
    """Validate the spread request's start hour (local standard time, 0-23) and duration (1-72 h)."""
    try:
        hour = int(params.get("start_hour", ["14"])[0])
        hours = int(params.get("hours", ["24"])[0])
    except ValueError:
        raise ValueError("start_hour and hours must be whole numbers") from None
    if not 0 <= hour <= 23:
        raise ValueError("start_hour must be 0-23")
    if not 1 <= hours <= 72:
        raise ValueError("hours must be 1-72")
    return hour, hours


def run_spread_bridge(longitude, latitude, day, hour, hours):
    """Run capability 2's FBP bridge in its own process; the two capabilities' `scripts` packages must not mix."""
    command = [sys.executable, "-m", "scripts.spread_modeling.ignition_bridge", "--longitude", repr(float(longitude)),
               "--latitude", repr(float(latitude)), "--date", day, "--hour", str(hour), "--hours", str(hours)]
    try:
        done = subprocess.run(command, cwd=SPREAD_ROOT, capture_output=True, text=True, timeout=SPREAD_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise SpreadUnavailable(f"The spread simulation took longer than {SPREAD_TIMEOUT_S} s") from None
    lines = done.stdout.strip().splitlines()
    try:
        result = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        result = None
    if done.returncode != 0 or not isinstance(result, dict) or "error" in result:
        logging.error("Spread bridge failed (%s): %s", done.returncode, done.stderr[-2000:])
        message = result.get("error") if isinstance(result, dict) else None
        raise SpreadUnavailable(message or "The spread simulation failed; see the local server window")
    return result


class DemoStore:
    def __init__(self, output=OUTPUT, cache=CACHE, grid_path=None):
        output, cache = Path(output), Path(cache)
        self.output = output
        required = [output / name for name in ("selected_system.joblib", "model_metadata.json", "verification.json")]
        required.append(cache / "manifest.json")
        missing = [str(p) for p in required if not p.exists()]
        if missing:
            raise FileNotFoundError("Missing demo artifacts: " + ", ".join(missing) + ". Run python -m backend.ignition_demo.reconstruct first.")
        self.model_metadata = read_json(output / "model_metadata.json")
        metadata = self.model_metadata
        self.verification = read_json(output / "verification.json")
        if self.verification["status"] != "PASS":
            raise ValueError("Main model export verification did not pass")
        if sha256(output / "model_metadata.json") != self.verification["metadata_sha256"]:
            raise ValueError("Model metadata checksum mismatch")
        digest = sha256(output / "selected_system.joblib")
        if digest != metadata["model_sha256"] or digest != self.verification["model_sha256"]:
            raise ValueError("Model checksum mismatch")
        if (metadata["artifact_version"] != "retained-coordinate-hgb-v1"
                or metadata["features"] != list(FEATURE_NAMES)
                or metadata["cache_version"] != CACHE_VERSION
                or metadata["fit_years"] != [2010, 2016]
                or metadata["training"]["years"] != list(range(2010, 2017))
                or metadata["params"].get("random_state") != SEED
                or metadata["params"].get("early_stopping") is not False
                or metadata["params"].get("categorical_features") is not None
                or any(metadata["params"].get(key) != value for key, value in RETAINED_HGB_PARAMS.items())):
            raise ValueError("Model feature schema/version or retained training configuration mismatch")
        fingerprints = metadata["cache_sha256"]
        if set(fingerprints) != {"manifest.json", "X.f64", "y.u8", "grid.u16"}:
            raise ValueError("Incomplete cache fingerprints")
        for name, checksum in fingerprints.items():
            if sha256(cache / name) != checksum:
                raise ValueError(f"Cache fingerprint mismatch: {name}; reconstruct before serving")
        if (fingerprints["manifest.json"] != metadata["cache_manifest_sha256"]
                or fingerprints["manifest.json"] != self.verification["cache_manifest_sha256"]):
            raise ValueError("Cache manifest checksum mismatch")
        self.X, self.y, self.manifest = load_cache(cache)
        if self.manifest["original_panel_sha256"] != metadata["source_panel_sha256"]:
            raise ValueError("Cache and model use different source panels")
        self.bundle = joblib.load(output / "selected_system.joblib")
        if (self.bundle["features"] != list(FEATURE_NAMES)
                or self.bundle["cache_version"] != CACHE_VERSION
                or self.bundle["calibrator"] is not None):
            raise ValueError("Model feature schema/version mismatch")
        classifier = self.bundle["pipeline"].steps[-1][1]
        if (any(classifier.get_params().get(key) != value for key, value in metadata["params"].items())
                or classifier.n_iter_ != RETAINED_HGB_PARAMS["max_iter"]
                or classifier.n_features_in_ != len(FEATURE_NAMES)
                or self.bundle["training"] != metadata["training"]):
            raise ValueError("Model parameters or training disagree with exported metadata")
        self.policy = alert_policy()
        self.grid = pd.read_csv(grid_path or ROOT / "data/interim/ontario_fire_region_10km_grid.csv")
        self.lookup = {value: i for i, value in enumerate(self.grid.grid_id)}
        if len(self.lookup) != len(self.grid):
            raise ValueError("Duplicate reference grid IDs")
        self.ids = np.memmap(cache / "grid.u16", dtype="uint16", mode="r", shape=(len(self.y),))
        self.lock = threading.RLock()
        self.spread_lock = threading.Lock()
        self.spread_results = {}
        self.results = {}
        self.metadata = {
            "title": "Ontario Ignition Atlas", "first_date": "2019-05-01", "last_date": "2019-10-31",
            "default_date": "2019-07-01", "timezone": "America/Toronto", "cells": len(self.grid),
            "model": f"Histogram gradient boosting · {metadata['params']['max_iter']} iterations",
            "fit_years": metadata["fit_years"], "feature_count": len(FEATURE_NAMES),
            "features": metadata["features"], "params": metadata["params"],
            "model_metadata": metadata, "policy": self.policy, "verification": self.verification,
            "results": self.results, "published_2019": None,
            "performance_note": "No global reserved-year evaluation was recomputed for this export. Historical 40-iteration results do not describe this model.",
            "colour_breaks": [self.policy["choices"][i]["threshold"] for i in (0, 1, 3, 4, 6)],
            "limitations": ["Historical hindcast on a frozen study grid, May–October 2019.",
                            "Archive publication times are unknown; this is not a live forecast.",
                            "The study grid includes event-informed edge cells; province-wide generalisation is unverified.",
                            "Cutoffs are illustrative, not validated operational decisions.",
                            "Daily observed counts are descriptive, not global test performance.",
                            "Shown inputs provide context, not causal explanations."]}

    @lru_cache(maxsize=1)
    def map_grid(self):
        footprint = union_all([
            box(row.grid_x_m, row.grid_y_m, row.grid_x_m + 10000, row.grid_y_m + 10000)
            for row in self.grid.itertuples()
        ])
        return {"crs": "EPSG:3978", "cell_size_m": 10000,
                "cells": [{"id": row.grid_id, "x": int(row.grid_x_m), "y": int(row.grid_y_m),
                           "longitude": row.centroid_longitude, "latitude": row.centroid_latitude}
                          for row in self.grid.itertuples()],
                "boundary": mapping(footprint),
                "boundary_kind": "frozen_10km_grid_footprint",
                "attribution": "Map outline: frozen 10 km grid footprint, not an official sector boundary. Terrain: NRCan CDEM. Weather: CWFIS. Ignitions: NFDB."}

    @lru_cache(maxsize=8)
    def _day(self, day):
        validate_date(day)
        start, stop = self.manifest["date_slices"][day]
        ids = self.ids[start:stop]
        if not np.array_equal(np.sort(ids), np.arange(len(self.grid))):
            raise ValueError("Incomplete daily grid")
        order = np.argsort(ids)
        X = np.asarray(self.X[start:stop])[order]
        y = np.asarray(self.y[start:stop])[order]
        p = checked_probabilities(predict_bundle(self.bundle, X), len(self.grid))
        return X, y, p

    def day(self, day):
        # Serialise inference and cache population; the HTTP server remains responsive.
        with self.lock:
            return self._day(day)

    def predictions(self, day):
        X, y, p = self.day(day)
        missing = X[:, FEATURE_NAMES.index("cwfis_missing")].astype(int)
        counts = X[:, FEATURE_NAMES.index("cwfis_station_count")].astype(int)
        return {"date": day, "timezone": "America/Toronto", "scores": p.tolist(),
                "observed": y.astype(int).tolist(), "weather_missing": missing.tolist(),
                "station_counts": counts.tolist(),
                "summary": {"cells": len(p), "weather_missing": int(missing.sum()),
                            "maximum_score": float(p.max()), "mean_score": float(p.mean())},
                "tradeoffs": [confusion(y, p, item["threshold"]) for item in self.policy["choices"]]}

    def cell(self, day, grid_id):
        if grid_id not in self.lookup:
            raise KeyError("Unknown grid cell")
        X, y, p = self.day(day)
        i = self.lookup[grid_id]
        return {"date": day, "grid_id": grid_id, "score": float(p[i]), "observed": int(y[i]),
                "features": {name: nullable(X[i, j]) for j, name in enumerate(FEATURE_NAMES)},
                "context_note": "Inputs are context, not causal explanations of this score."}

    def spread(self, day, grid_id, hour, hours):
        """FBP spread from this cell's centre, starting at `hour` local standard time on `day` (retrospective)."""
        if grid_id not in self.lookup:
            raise KeyError("Unknown grid cell")
        _, _, p = self.day(day)
        row = self.grid.iloc[self.lookup[grid_id]]
        key = (day, grid_id, hour, hours)
        with self.spread_lock:  # one simulation at a time; repeated requests are served from memory
            if key not in self.spread_results:
                result = run_spread_bridge(row.centroid_longitude, row.centroid_latitude, day, hour, hours)
                result["ignition"] = {"grid_id": grid_id, "date": day, "score": float(p[self.lookup[grid_id]]),
                                      "seed": "10 km cell centre"}
                if len(self.spread_results) >= 64:
                    self.spread_results.pop(next(iter(self.spread_results)))
                self.spread_results[key] = result
            return self.spread_results[key]

    def download(self, day):
        X, y, p = self.day(day)
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(["grid_id", "ignition_date", "longitude", "latitude", "score", "observed_ignition", "weather_missing", "station_count"])
        for i, row in enumerate(self.grid.itertuples()):
            writer.writerow([row.grid_id, day, row.centroid_longitude, row.centroid_latitude, repr(float(p[i])),
                             int(y[i]), int(X[i, FEATURE_NAMES.index("cwfis_missing")]),
                             int(X[i, FEATURE_NAMES.index("cwfis_station_count")])])
        return stream.getvalue().encode("utf-8")


def make_handler(store, outlook_port=8772, auth=None):
    allowed_host = urlsplit(auth.origin).netloc.casefold() if auth else None
    secure_cookies = auth is not None and urlsplit(auth.origin).scheme == "https"

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, content_type="application/json; charset=utf-8", download=None, headers=()):
            if not isinstance(body, bytes):
                body = json.dumps(body, allow_nan=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if auth is not None:
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Frame-Options", "DENY")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def redirect(self, destination):
            self.reply(303, b"", "text/plain; charset=utf-8", headers=(("Location", destination),))

        def auth_cookie(self, name):
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except CookieError:
                return None
            return jar[name].value if name in jar else None

        def set_auth_cookie(self, name, value, age):
            attributes = f"{name}={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax"
            if secure_cookies:
                attributes += "; Secure"
            return "Set-Cookie", attributes

        def check_auth_host(self):
            if auth is None:
                return True
            if [host.casefold() for host in self.headers.get_all("Host", [])] == [allowed_host]:
                return True
            self.reply(400, {"error": "Use the configured Atlas address."})
            return False

        def auth_get(self, path):
            if path == "/api/auth/status":
                role = auth.role_for_session(self.auth_cookie(SESSION_COOKIE)) if auth else None
                self.reply(200, {
                    "enabled": auth is not None,
                    "authenticated": role is not None,
                    "role": role,
                })
                return True
            if path == "/community":
                self.redirect("/")
                return True
            if auth is None:
                if path == "/login":
                    self.redirect("/")
                    return True
                if path == "/access-pending" or path in ADMIN_ROUTES or path in VIEWER_ROUTES:
                    self.reply(404, {"error": "Route not found"})
                    return True
                return False
            if path in AUTH_PUBLIC_FILES:
                return False
            role = auth.role_for_session(self.auth_cookie(SESSION_COOKIE))
            if role is not None:
                if path == "/auth-controls.js" or path in ROLE_GET_ROUTES.get(role, ()):
                    return False
                if path in ADMIN_ROUTES:
                    self.reply(403, {"error": "Only Technical Administrators can manage users."})
                elif path in DASHBOARD_PATHS:
                    self.redirect(landing_path(role, self.path))
                elif path in ANALYST_ROUTES:
                    self.reply(403, {"error": "Analyst access is required."})
                elif path in VIEWER_ROUTES:
                    self.reply(403, {"error": "Outlook Viewer access is required."})
                else:
                    self.reply(404, {"error": "Route not found"})
                return True
            if path in DASHBOARD_PATHS:
                self.redirect("/login?" + urlencode({"next": safe_next(self.path)}))
            elif path in STATIC_FILES or path.startswith("/api/"):
                self.reply(401, {"error": "Sign in to use the Atlas."})
            else:
                self.reply(404, {"error": "Route not found"})
            return True

        def auth_json(self):
            if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
                raise AuthError(415, "Send a JSON request.")
            try:
                lengths = self.headers.get_all("Content-Length", [])
                size = int(lengths[0]) if len(lengths) == 1 else 0
            except ValueError:
                size = 0
            if not 0 < size <= 4096:
                raise AuthError(400, "Invalid request size.")
            self.connection.settimeout(10)
            try:
                data = json.loads(self.rfile.read(size))
            except (ValueError, UnicodeError, TimeoutError, RecursionError):
                raise AuthError(400, "Invalid request.") from None
            if not isinstance(data, dict):
                raise AuthError(400, "Invalid request.")
            return data

        def do_POST(self):
            if not self.check_auth_host():
                return
            action = {
                "/api/auth/login": "login",
                "/api/auth/register": "register",
                "/api/auth/logout": "logout",
                ADMIN_ROLE: "role",
                VIEWER_SPREAD: "outlook_spread",
            }.get(self.path)
            if auth is None or action is None:
                self.reply(404, {"error": "Route not found"})
                return
            if self.headers.get_all("Origin", []) != [auth.origin]:
                self.reply(403, {"error": "Open the Atlas at its configured sign-in address."})
                return
            try:
                if action in ("login", "register"):
                    auth.limit_attempt(self.client_address[0], action)
                data = self.auth_json()
                old_session = self.auth_cookie(SESSION_COOKIE)
                if action == "outlook_spread":
                    role = auth.role_for_session(old_session)
                    if role is None:
                        raise AuthError(401, "Sign in to simulate spread.")
                    if role != OUTLOOK_VIEWER_ROLE:
                        raise AuthError(403, "Outlook Viewer access is required.")
                    try:
                        if set(data) != {"date", "gridId"}:
                            raise ValueError("Choose one outlook date and area.")
                        day = validate_viewer_date(data["date"])
                        grid_id = validate_viewer_grid_id(data["gridId"])
                    except ValueError as error:
                        raise AuthError(400, str(error)) from error
                    query = urlencode({"date": day, "grid_id": grid_id})
                    self.reply_outlook(
                        "/api/atlas-spread?" + query,
                        transform=lambda payload: viewer_spread(payload, day, grid_id),
                    )
                    return
                if action == "role":
                    email, role = data.get("email"), data.get("role")
                    changed = auth.assign_role_as_admin(old_session, email, role)
                    self.reply(200, {"email": email, "role": role, "changed": changed})
                    return
                if action == "logout":
                    auth.revoke_session(old_session)
                    self.reply(200, {"authenticated": False}, headers=(self.set_auth_cookie(SESSION_COOKIE, "", 0),))
                    return
                authenticate = auth.register if action == "register" else auth.login
                user = authenticate(data.get("email"), data.get("password"))
                role = auth.role_for_user(user)
                destination = landing_path(role, data.get("next"))
                auth.revoke_session(old_session)
                session = self.set_auth_cookie(SESSION_COOKIE, auth.new_session(user), auth.session_ttl)
                self.reply(201 if action == "register" else 200,
                           {"authenticated": True, "destination": destination}, headers=(session,))
            except AuthError as error:
                self.reply(error.status, {"error": error.message})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as error:
                logging.error("Atlas authentication request failed (%s)", type(error).__name__)
                self.reply(500, {"error": "The account service is unavailable."})

        def reply_outlook(self, path, transform=None):
            timeout = 75 if path.split("?", 1)[0] == "/api/atlas-spread" else 8
            connection = HTTPConnection("127.0.0.1", outlook_port, timeout=timeout)
            try:
                if outlook_port == self.server.server_port:
                    raise HTTPException("Outlook port matches Atlas port")
                connection.request("GET", path)
                with connection.getresponse() as response:
                    status = response.status
                    kind = response.headers.get_content_type()
                    if kind not in ("application/json", "text/csv"):
                        raise HTTPException("Unexpected outlook data format")
                    body = response.read()
            except TimeoutError:
                self.reply(504, {"message": "The outlook service did not respond in time."})
                return
            except (OSError, HTTPException):
                if outlook_port == self.server.server_port:
                    message = "Use --outlook-port to point the Atlas to the outlook service on a different port."
                else:
                    message = f"Start the local outlook service on port {outlook_port}, then reload."
                self.reply(503, {"message": message})
                return
            finally:
                connection.close()
            if transform is not None:
                if status != 200:
                    self.reply(status, {"error": "The outlook service could not load this date or area."})
                    return
                try:
                    projected = transform(json.loads(body))
                except (ValueError, TypeError, KeyError):
                    self.reply(502, {"error": "The outlook service returned incomplete data."})
                    return
                self.reply(200, projected)
                return
            download = "ontario_estimates.csv" if kind == "text/csv" else None
            self.reply(status, body, kind + "; charset=utf-8", download)

        def do_GET(self):
            try:
                if not self.check_auth_host():
                    return
                request = urlsplit(self.path)
                params = parse_qs(request.query, keep_blank_values=True)
                if self.auth_get(request.path):
                    return
                if request.path == ADMIN_USERS:
                    if params:
                        raise ValueError("The user list does not take filters.")
                    self.reply(200, auth.list_users(self.auth_cookie(SESSION_COOKIE)))
                elif request.path == VIEWER_DATES:
                    if params:
                        raise ValueError("The outlook date list does not take filters.")
                    self.reply_outlook("/api/ignition-outlook", transform=viewer_dates)
                elif request.path == VIEWER_DAY:
                    if set(params) != {"date"} or len(params["date"]) != 1:
                        raise ValueError("Choose one outlook date.")
                    day = validate_viewer_date(params["date"][0])
                    query = urlencode({"view": "day", "date": day})
                    self.reply_outlook("/api/ignition-cells?" + query,
                                       transform=lambda payload: viewer_day(payload, day))
                elif request.path == "/api/metadata":
                    self.reply(200, store.metadata)
                elif request.path == "/api/grid":
                    self.reply(200, store.map_grid())
                elif request.path in OUTLOOK_APIS:
                    path = request.path + ("?" + request.query if request.query else "")
                    self.reply_outlook(path)
                elif request.path in REPLAY_APIS:
                    if len(params.get("date", [])) != 1:
                        raise ValueError("Supply exactly one date")
                    day = validate_date(params["date"][0])
                    if request.path == "/api/predictions":
                        self.reply(200, store.predictions(day))
                    elif request.path == "/api/cell":
                        if len(params.get("grid_id", [])) != 1:
                            raise ValueError("Supply exactly one grid_id")
                        self.reply(200, store.cell(day, params["grid_id"][0]))
                    elif request.path == "/api/spread":
                        if len(params.get("grid_id", [])) != 1:
                            raise ValueError("Supply exactly one grid_id")
                        hour, hours = spread_parameters(params)
                        self.reply(200, store.spread(day, params["grid_id"][0], hour, hours))
                    else:
                        self.reply(200, store.download(day), "text/csv; charset=utf-8", f"ignition_{day}.csv")
                elif request.path in STATIC_FILES:
                    path, kind = STATIC_FILES[request.path]
                    self.reply(200, path.read_bytes(), kind + "; charset=utf-8")
                elif request.path == "/favicon.ico":
                    self.reply(204, b"", "image/x-icon")
                else:
                    self.reply(404, {"error": "Route not found"})
            except AuthError as error:
                self.reply(error.status, {"error": error.message})
            except ValueError as error:
                self.reply(400, {"error": str(error)})
            except KeyError as error:
                self.reply(404, {"error": str(error).strip("'")})
            except SpreadUnavailable as error:
                self.reply(502, {"error": str(error)})
            except FileNotFoundError:
                self.reply(503, {"error": "Required local artifact is unavailable; rebuild the demo"})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                logging.exception("Prediction request failed")
                self.reply(500, {"error": "Prediction failed; see the local server window for details"})

        def log_message(self, format, *args):
            logging.info(format, *args)

        def log_request(self, code="-", size="-"):
            if auth is None:
                super().log_request(code, size)
            else:
                logging.info("%s %s %s", self.command, self.path.split("?", 1)[0], code)
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--outlook-port", type=int, default=8772, help="Port of the local outlook service")
    parser.add_argument("--auth-db", type=Path, help="Enable sign-in using a private SQLite database")
    parser.add_argument("--auth-origin", help="Browser origin, for example http://127.0.0.1:8766")
    parser.add_argument("--set-role", nargs=2, metavar=("EMAIL", "ROLE"),
                        help="Assign analyst, outlook_viewer, technical_administrator or unassigned")
    parser.add_argument("--open", action="store_true", help="Open the demo in your browser")
    args = parser.parse_args()
    if not 1 <= args.outlook_port <= 65535:
        parser.error("--outlook-port must be between 1 and 65535")
    if args.auth_origin and not args.auth_db:
        parser.error("--auth-origin requires --auth-db")
    if args.set_role and not args.auth_db:
        parser.error("--set-role requires --auth-db")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        url = f"http://127.0.0.1:{args.port}"
        auth = None
        if args.auth_db:
            auth = AuthStore(args.auth_db, args.auth_origin or url)
        if args.set_role:
            changed = auth.assign_role(*args.set_role)
            print(f"Role {'assigned' if changed else 'already assigned'}: {args.set_role[1]}.")
            return
        with threadpool_limits(limits=2):
            store = DemoStore()
            server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(store, args.outlook_port, auth))
            if auth is not None:
                url = auth.origin + "/login"
            print(f"Ignition demo ready: {url}\nPress Ctrl+C to stop.", flush=True)
            if args.open:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
    except (FileNotFoundError, ValueError, OSError) as error:
        parser.exit(1, f"Cannot start ignition demo: {error}\n")
    except AuthError as error:
        parser.exit(1, error.message + "\n")


if __name__ == "__main__":
    main()
