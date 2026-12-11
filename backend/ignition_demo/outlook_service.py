"""Loopback service for the seven-day Atlas outlook and ranked FBP playback."""

import argparse
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import requests

from .outlook_data import daily_csv, outlook, parse_query, today_in_ontario
from .outlook_spread import UnknownOutlookCell, atlas_outlook, scenario_request
from .outlook_weather import collect_current

LOGGER = logging.getLogger(__name__)


def refresh_weather(workspace, stop):
    receipt = workspace / "data/processed/ontario_7day_v1/current.json"
    while not stop.is_set():
        try:
            now = pd.Timestamp.now(tz="UTC")
            saved = json.loads(receipt.read_text()) if receipt.exists() else {}
            age = (
                (now - pd.Timestamp(saved["received_at"])).total_seconds()
                if saved
                else float("inf")
            )
            if saved.get("start") != today_in_ontario(now).isoformat() or not 0 <= age < 10800:
                collect_current(workspace, now)
        except (OSError, ValueError, KeyError, requests.RequestException) as error:
            LOGGER.warning("Outlook weather refresh unavailable: %s", error)
        stop.wait(60)


def make_handler(workspace):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, result, content_type="application/json"):
            body = (
                json.dumps(result, allow_nan=False)
                if content_type == "application/json"
                else result
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            request = urlsplit(self.path)
            path = request.path
            if path not in ("/api/ignition-outlook", "/api/ignition-cells", "/api/atlas-spread"):
                return self.reply(404, {"message": "Route not found"})

            now = pd.Timestamp.now(tz="UTC")
            query = parse_qs(request.query, keep_blank_values=True)
            try:
                if path == "/api/atlas-spread":
                    scenario_request(query, now)
                else:
                    formats = query.pop("format", ["json"])
                    if formats not in (["json"], ["csv"]):
                        raise ValueError("Choose JSON or CSV output")
                    parse_query(query, now)
            except ValueError as error:
                return self.reply(400, {"message": str(error)})

            try:
                if path == "/api/atlas-spread":
                    return self.reply(200, atlas_outlook(workspace, query, now))
                summary, cells = outlook(workspace, query, now)
                if formats == ["csv"]:
                    body = (
                        daily_csv(summary)
                        if path == "/api/ignition-outlook"
                        else cells.to_csv(index=False)
                    )
                    return self.reply(200, body, "text/csv")
                if path == "/api/ignition-outlook":
                    return self.reply(200, summary)
                records = cells.astype(object).where(pd.notna(cells), None).to_dict("records")
                return self.reply(200, {"cells": records})
            except UnknownOutlookCell as error:
                return self.reply(400, {"message": str(error)})
            except FileNotFoundError:
                return self.reply(
                    503,
                    {
                        "message": "Outlook assets are missing. Check the workspace path in the Atlas setup guide."
                    },
                )
            except (OSError, ValueError, KeyError, requests.RequestException) as error:
                self.log_error("Outlook unavailable: %s", error)
                return self.reply(
                    503,
                    {
                        "message": "The outlook could not load its model or data. See the outlook service log."
                    },
                )

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace", type=Path, required=True, help="Root of the existing research data"
    )
    parser.add_argument("--port", type=int, default=8772)
    parser.add_argument(
        "--saved-weather-only",
        action="store_true",
        help="Read existing forecast receipts without refreshing them",
    )
    args = parser.parse_args()
    if not args.workspace.is_dir():
        parser.error("--workspace must point to the research data directory")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    workspace = args.workspace.resolve()

    with ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(workspace)) as server:
        stop = Event()
        if not args.saved_weather_only:
            Thread(
                target=refresh_weather, args=(workspace, stop), daemon=True, name="outlook-weather"
            ).start()
        print(f"Atlas outlook ready: http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


if __name__ == "__main__":
    main()
