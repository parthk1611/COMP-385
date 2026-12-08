import json
from datetime import timedelta
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen

import numpy as np
import pandas as pd
import pytest

from scripts.ignition_demo import outlook_service, outlook_spread


def test_spread_crossing_preserves_progress_when_weather_changes():
    def rates(hour):
        return [[1.0 if hour == 0 else 2.0]]

    assert outlook_spread.simulator.hourly_crossing(0, 180, 0, rates, 0, 0, 0, [], 45, 1) == 75
    assert outlook_spread.simulator.hourly_crossing(0, 74, 0, rates, 0, 0, 0, [], 45, 1) == float(
        "inf"
    )
    assert outlook_spread.simulator.directional_rate(1e-200, 5e-201, 3e-201, 45) == 0


def test_ranked_spread_keeps_partial_results_and_stationary_timeline(monkeypatch, tmp_path):
    now = pd.Timestamp("2026-11-19T14:30Z")
    cells = pd.DataFrame(
        {
            "grid_id": ["D", "A", "B", "C"],
            "longitude": [-85.0, -84.0, -83.0, -82.0],
            "latitude": [49.0] * 4,
            "probability": [0.01, 0.04, 0.03, 0.03],
        }
    )
    weather = pd.DataFrame(
        {"wind_speed_kmh": [14.0], "wind_direction_deg": [270.0], "ffmc": [86.0], "bui": [30.0]}
    )
    ground = outlook_spread.simulator.FireCase(
        fire_id="test",
        west=0,
        north=270,
        pixel=90,
        fuel=np.ones((3, 3)),
        fuel_as_mapped=np.ones((3, 3)),
        elevation=np.zeros((3, 3)),
        weather=weather,
        convergence_deg=0.0,
        ignition_cell=(1, 1),
        arrival=pd.DataFrame(),
        observation_times=pd.Series(dtype=float),
    )
    attempted = []

    def landscape(workspace, longitude, latitude):
        assert workspace == tmp_path and latitude == 49.0
        attempted.append(longitude)
        if longitude == -83.0:
            raise ValueError("Incomplete landscape")
        return ground, (135, 135), 0.0

    def simulate(case, inputs, issue):
        assert inputs.equals(weather)
        assert issue == pd.Timestamp("2026-11-21T17:00Z")
        arrivals = np.full(case.shape, np.inf)
        arrivals[1, 1] = 0.0
        return case, arrivals

    monkeypatch.setattr(outlook_spread, "ignition_outlook", lambda *args, **kwargs: ({}, cells))
    monkeypatch.setattr(outlook_spread, "landscape_at", landscape)
    monkeypatch.setattr(
        outlook_spread, "forecast_at", lambda *args: (weather, now.isoformat(), now.date())
    )
    monkeypatch.setattr(outlook_spread, "simulate", simulate)

    result = outlook_spread.atlas_outlook(tmp_path, {"date": ["2026-11-21"]}, now)
    first, second, third = result["scenarios"]
    assert sorted(attempted) == [-84.0, -83.0, -82.0]
    assert [scenario["grid_id"] for scenario in result["scenarios"]] == ["A", "B", "C"]
    assert second["message"] == "Incomplete landscape"
    for scenario in (first, third):
        playback = scenario["result"]
        assert playback["spread"] is False
        assert playback["start"]["hours"] == 6
        assert playback["fine_cells"]["minutes"] == [0.0]
        assert playback["area_by_hour_ha"] == [0.81] * 6


def test_outlook_service_routes_json_csv_and_rejects_manual_spread_seed(monkeypatch, tmp_path):
    row = {
        "date": "2026-11-21",
        "cells": 1,
        "expected_positive_cell_days": 0.03,
        "highest_cell_probability": 0.03,
        "method": "historical_seasonal_estimate",
        "weather_cells_used": 0,
        "historical_expected_positive_cell_days": 0.03,
        "outside_evaluated_season": False,
    }
    monkeypatch.setattr(
        outlook_service,
        "outlook",
        lambda *args: (
            {"region": "All Ontario", "rows": [row]},
            pd.DataFrame([{"grid_id": "A", "temp": np.nan}]),
        ),
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), outlook_service.make_handler(tmp_path)) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"
        today = outlook_service.today_in_ontario()
        try:
            with urlopen(base + "/api/ignition-cells", timeout=5) as response:
                assert json.load(response) == {"cells": [{"grid_id": "A", "temp": None}]}
            with urlopen(base + "/api/ignition-outlook?format=csv", timeout=5) as response:
                assert response.headers.get_content_type() == "text/csv"
                assert response.read().startswith(b"date,region,cells")
            with pytest.raises(HTTPError, match="400"):
                urlopen(base + f"/api/atlas-spread?date={today}&grid_id=A", timeout=5)
            with pytest.raises(HTTPError, match="400"):
                urlopen(base + f"/api/atlas-spread?date={today + timedelta(days=7)}", timeout=5)
        finally:
            server.shutdown()
            worker.join(timeout=5)
