import json
from dataclasses import replace
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen

import numpy as np
import pandas as pd
import pytest
import requests
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds

from backend.ignition_demo import outlook_service, outlook_spread


@pytest.fixture
def outlook_url(tmp_path):
    with ThreadingHTTPServer(("127.0.0.1", 0), outlook_service.make_handler(tmp_path)) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_spread_crossing_preserves_progress_when_weather_changes():
    def rates(hour):
        return [[1.0 if hour == 0 else 2.0]]

    assert outlook_spread.simulator.hourly_crossing(0, 180, 0, rates, 0, 0, 0, [], 45, 1) == 75
    assert outlook_spread.simulator.hourly_crossing(0, 74, 0, rates, 0, 0, 0, [], 45, 1) == float(
        "inf"
    )
    assert outlook_spread.simulator.directional_rate(1e-200, 5e-201, 3e-201, 45) == 0


@pytest.mark.parametrize("primary_available", [True, False])
def test_forecast_uses_dated_gwis_moisture_only_when_cwfis_fails(monkeypatch, primary_available):
    longitude, latitude = -78.699, 46.346
    now = pd.Timestamp("2026-12-11T19:00:00Z")
    issue = pd.Timestamp("2026-12-17T17:00:00Z")
    day = date(2026, 12, 10)
    seed = {"ffmc": 76.25, "dmc": 0.75, "dc": 178.5}
    providers = []
    weather = pd.DataFrame({"temp_c": [1.0]})
    rolled_weather = pd.DataFrame({"ffmc": [50.1]})

    def load_moisture(source, lon, lat, seed_day):
        assert (lon, lat, seed_day) == (longitude, latitude, day)
        providers.append(source)
        if source == "CWFIS" and not primary_available:
            response = requests.Response()
            response.status_code = 502
            response.raise_for_status()
        return seed

    def roll_moisture(inputs, initial_moisture, noon, start, offset):
        assert inputs is weather
        assert initial_moisture == seed
        assert noon == pd.Timestamp("2026-12-10T17:00:00Z")
        assert start == issue
        assert offset == -5
        return rolled_weather

    monkeypatch.setattr(outlook_spread, "moisture_at", lambda *args: load_moisture("CWFIS", *args))
    monkeypatch.setattr(
        outlook_spread, "gwis_moisture_at", lambda *args: load_moisture("GWIS / ECMWF", *args)
    )
    monkeypatch.setattr(outlook_spread, "hourly_weather", lambda *args: (weather, now.isoformat()))
    monkeypatch.setattr(outlook_spread, "roll_moisture", roll_moisture)

    result, received, seed_day, source = outlook_spread.forecast_at(longitude, latitude, issue, now)

    assert providers == (["CWFIS"] if primary_available else ["CWFIS", "GWIS / ECMWF"])
    assert result is rolled_weather
    assert received == now.isoformat()
    assert seed_day == day
    assert source == providers[-1]


def test_forecast_reports_when_both_moisture_sources_fail(monkeypatch):
    def unavailable(*args):
        raise requests.ConnectionError("test provider unavailable")

    monkeypatch.setattr(outlook_spread, "moisture_at", unavailable)
    monkeypatch.setattr(outlook_spread, "gwis_moisture_at", unavailable)
    monkeypatch.setattr(outlook_spread, "hourly_weather", unavailable)
    now = pd.Timestamp("2026-12-11T19:00:00Z")

    with pytest.raises(ValueError, match=r"CWFIS.*GWIS"):
        outlook_spread.forecast_at(-78.699, 46.346, now, now)


@pytest.mark.parametrize(
    "raster_kind", ["valid", "no data", "zero tile", "untagged nodata", "service error"]
)
def test_gwis_checks_dated_numeric_raster_values(monkeypatch, raster_kind):
    day = date(2026, 12, 10)
    longitude, latitude = -78.699, 46.346
    values = {"ffmc": 76.25, "dmc": 0.75, "dc": 178.5}
    requested_fields = []

    def get(url, *, params, **kwargs):
        params = {key.lower(): value for key, value in params.items()}
        assert params["request"] == "GetMap"
        assert params["time"] == day.isoformat()
        assert params["format"] == "image/tiff"
        layer = params["layers"]
        assert layer.startswith("ecmwf.")
        field = layer.split(".")[-1]
        requested_fields.append(field)
        bounds = tuple(map(float, params["bbox"].split(",")))
        assert bounds[0] < longitude < bounds[2]
        assert bounds[1] < latitude < bounds[3]
        width, height = int(params["width"]), int(params["height"])
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response.headers["Content-Type"] = "image/tiff"
        if raster_kind == "service error" and field == "ffmc":
            response.headers["Content-Type"] = "application/vnd.ogc.se_xml"
            response._content = b"<ServiceExceptionReport/>"
            return response
        nodata = -9999
        centre = nodata if raster_kind == "no data" and field == "ffmc" else values[field]
        grid = np.full((height, width), 1, dtype="float32")
        grid[height // 2, width // 2] = centre
        if raster_kind == "zero tile" and field == "dmc":
            grid.fill(0)
        if raster_kind == "untagged nodata" and field == "dmc":
            grid.fill(-999)
            grid[height // 2, width // 2] = 0
        with MemoryFile() as body:
            with body.open(
                driver="GTiff",
                height=height,
                width=width,
                count=1,
                crs="EPSG:4326",
                transform=from_bounds(*bounds, width, height),
                dtype="float32",
                nodata=nodata,
            ) as raster:
                raster.write(grid, 1)
            response._content = body.read()
        return response

    monkeypatch.setattr(outlook_spread.requests, "get", get)
    outlook_spread.gwis_moisture_at.cache_clear()
    try:
        if raster_kind == "valid":
            assert outlook_spread.gwis_moisture_at(longitude, latitude, day) == values
            assert sorted(requested_fields) == ["dc", "dmc", "ffmc"]
        else:
            with pytest.raises(ValueError):
                outlook_spread.gwis_moisture_at(longitude, latitude, day)
    finally:
        outlook_spread.gwis_moisture_at.cache_clear()


def test_atlas_spread_preserves_ranked_results_and_runs_the_selected_cell(
    monkeypatch, tmp_path, outlook_url
):
    now = pd.Timestamp.now(tz="UTC")
    day = outlook_service.today_in_ontario(now) + timedelta(days=2)
    ranked_ids = ["ofr10km_10000_20000", "ofr10km_20000_20000", "ofr10km_30000_20000"]
    selected_id = "ofr10km_40000_20000"
    cells = pd.DataFrame(
        {
            "grid_id": [selected_id, *ranked_ids],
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
        case = replace(ground, fire_id=selected_id) if longitude == -85.0 else ground
        return case, (135, 135), 0.0

    def simulate(case, inputs, issue):
        assert inputs.equals(weather)
        assert issue == pd.Timestamp(f"{day}T12:00", tz="America/Toronto").tz_convert("UTC")
        arrivals = np.full(case.shape, np.inf)
        arrivals[1, 1] = 0.0
        if case.fire_id == selected_id:
            arrivals[1, 2] = 90.0
        return case, arrivals

    def daily_cells(workspace, query, *, now):
        assert workspace == tmp_path
        assert query == {"date": [day.isoformat()], "view": ["day"]}
        return {}, cells

    monkeypatch.setattr(outlook_spread, "ignition_outlook", daily_cells)
    monkeypatch.setattr(outlook_spread, "landscape_at", landscape)
    monkeypatch.setattr(
        outlook_spread,
        "forecast_at",
        lambda *args: (weather, now.isoformat(), now.date(), "GWIS / ECMWF"),
    )
    monkeypatch.setattr(outlook_spread, "simulate", simulate)

    spread_url = f"{outlook_url}/api/atlas-spread?date={day}"
    with urlopen(spread_url, timeout=5) as response:
        result = json.load(response)
    first, second, third = result["scenarios"]
    assert sorted(attempted) == [-84.0, -83.0, -82.0]
    assert [scenario["grid_id"] for scenario in result["scenarios"]] == ranked_ids
    assert second["message"] == "Incomplete landscape"
    for scenario in (first, third):
        playback = scenario["result"]
        assert playback["spread"] is False
        assert playback["start"]["hours"] == 6
        assert playback["fine_cells"]["minutes"] == [0.0]
        assert playback["area_by_hour_ha"] == [0.81] * 6

    attempted.clear()
    with urlopen(f"{spread_url}&grid_id={selected_id}", timeout=5) as response:
        result = json.load(response)
    assert attempted == [-85.0]
    assert result["date"] == day.isoformat()
    [scenario] = result["scenarios"]
    assert scenario["rank"] == 4
    assert scenario["grid_id"] == selected_id
    assert scenario["probability"] == 0.01
    playback = scenario["result"]
    assert playback["start"]["grid_id"] == selected_id
    assert playback["start"]["hours"] == 6
    assert playback["moisture_date"] == now.date().isoformat()
    assert playback["moisture_source"] == "GWIS / ECMWF"
    assert playback["fine_cells"]["minutes"] == [0.0, 90.0]
    assert playback["area_by_hour_ha"] == [0.81, 1.62, 1.62, 1.62, 1.62, 1.62]

    attempted.clear()
    with pytest.raises(HTTPError) as error:
        urlopen(f"{spread_url}&grid_id=ofr10km_50000_20000", timeout=5)
    assert error.value.code == 400
    assert attempted == []


def test_outlook_service_routes_json_csv_and_rejects_invalid_spread_requests(
    monkeypatch, outlook_url
):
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
    today = outlook_service.today_in_ontario()
    with urlopen(outlook_url + "/api/ignition-cells", timeout=5) as response:
        assert json.load(response) == {"cells": [{"grid_id": "A", "temp": None}]}
    with urlopen(outlook_url + "/api/ignition-outlook?format=csv", timeout=5) as response:
        assert response.headers.get_content_type() == "text/csv"
        assert response.read().startswith(b"date,region,cells")
    with pytest.raises(HTTPError, match="400"):
        urlopen(f"{outlook_url}/api/atlas-spread?date={today}&grid_id=A", timeout=5)
    with pytest.raises(HTTPError, match="400"):
        urlopen(f"{outlook_url}/api/atlas-spread?date={today + timedelta(days=7)}", timeout=5)
