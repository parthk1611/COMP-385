# Ontario Ignition Atlas

A local Windows demonstration of historical Ontario wildfire ignition scores.
It supports every date from **2019-05-01 to 2019-10-31**, with 9,673 cells per day.

## Launch the prepared demo

Double-click **Start-IgnitionDemo.cmd** in the repository root. Keep its window
open while using the app. Close the server with Ctrl+C.

Alternatively, from PowerShell in the repository root:

```powershell
.\Start-IgnitionDemo.ps1
# Another available port, or keep the browser closed:
.\Start-IgnitionDemo.ps1 -Port 8767 -NoBrowser
```

The default address is <http://127.0.0.1:8766>. Startup checks the retained
80-iteration model and current 39-column cache fingerprints before serving.
The app loads its scripts, map geometry, fonts and styles locally. It needs no
external map service. The Python server binds only to your computer.

The header's **Architecture** link opens the full interactive Archify diagram
at `/architecture` in a new tab. The same self-contained page is committed at
`docs/ignition_demo/architecture.html` and can be opened directly without
starting the prediction server.
**Satellite replay** opens the archived purple animation with observations
from the next satellite pass at `/satellite-replay`.

## Run the seven-day outlook

Atlas uses a second local service for the outlook. Use Python 3.13 for this
service to match the saved research model. From the repository root, run:

```sh
uv venv --python 3.13 .venv-outlook
uv pip install --python .venv-outlook/bin/python -r backend/requirements-outlook.txt
.venv-outlook/bin/python -m backend.ignition_demo.outlook_service --workspace "/path/to/research-data"
```

On Windows, use `.venv-outlook/Scripts/python.exe` in the last two commands.
Keep the Python 3.12 Atlas process running alongside it and open
<http://127.0.0.1:8766/outlook>. The outlook service defaults to port 8772.
When changing that port, pass the same number to Atlas with
`python -m backend.ignition_demo.server --outlook-port PORT`.

Set `--workspace` to the existing research workspace or transfer these inputs
from the team's trusted copy, preserving their paths and checksums.

| Path under the workspace | Used for |
| --- | --- |
| `data/processed/ontario_range_v1/{runtime_manifest.json,grid.parquet,seasonal_2026.npy}` | Seasonal baseline and map grid |
| `data/processed/ontario_7day_v1/model.json` and the joblib file it names | Weather-adjusted outlook |
| `data/interim/cdem_terrain_10km_summary.csv` in the checkout or the workspace | Terrain features for the trained model |
| `data/raw/ontario/fbp/2024/*.tif` and `data/raw/ontario/mrdem_30m/*.tif` | Fuel and terrain for spread |

The outlook refreshes Open-Meteo weather while running. Use
`--saved-weather-only` to read existing outlook receipts. Spread still
requires live weather and dated starting moisture. It checks CWFIS first and
uses [Copernicus GWIS / ECMWF](https://gwis.jrc.ec.europa.eu/applications/data-and-services)
modeled moisture when CWFIS is unavailable. The result shows the source and date.

Select a date and a cell, then choose **Simulate six-hour spread** in the Cell
Inspector. **Simulate top three** runs the three highest-scored cells for that
date. If a scenario cannot run, its cell stays in the results list with the
reason. Use **Play** or the slider on the map to watch the purple-to-blue
arrival times. Today's scenarios start near the current time. Later scenarios
start at noon Eastern time. The outlook and spread results are research estimates.

## Setup on another Windows machine

Use Python **3.12**. The packages below match the reconstructed model. An
isolated environment keeps this project's dependencies separate.

```powershell
py -3.12 -m venv .venv-demo
.\.venv-demo\Scripts\python.exe -m pip install -r backend/requirements.txt
# Optional for ignition-only use. Required for live FBP spread.
.\.venv-demo\Scripts\python.exe -m pip install pyproj==3.8.0 rasterio==1.5.2
```

If using `uv`:

```powershell
uv venv --python 3.12 .venv-demo
uv pip install --python .venv-demo/Scripts/python.exe -r backend/requirements.txt
uv pip install --python .venv-demo/Scripts/python.exe pyproj==3.8.0 rasterio==1.5.2
```

Large generated artifacts are intentionally ignored by Git. Transfer the
trusted `artifacts/ignition_modeling/retained_coordinate_hgb/` export and
`data/interim/ignition_modeling_cache/` together, or rebuild the current
51-column panel and 39-column cache using
[the main modelling guide](../docs/modeling/README.md).

The old downloadable 48-column CSV and v2 36-column cache are not accepted
by the current model. Recover the pinned NFDB, grid, terrain and CWFIS inputs
using `ABOUT.md`; do not bypass a weather archive checksum mismatch.
The map displays the existing frozen 10 km grid footprint, explicitly labelled
as such. The pinned Ontario boundary asset is unavailable; do not substitute a
different boundary file whose checksum does not match. No boundary download
is required for this grid-footprint view.

Once the current panel exists, reconstruction delegates to the same cache
builder and retained main trainer:

```powershell
.\.venv-demo\Scripts\python.exe -m backend.ignition_demo.reconstruct
```

It fits the 80-iteration coordinate HGB on 2010–2016 only. It does not run the
old model search, fit a calibrator, tune thresholds or globally evaluate
2018/2019. Existing model output directories are rejected; choose a new
`--output` directory for another run. The default server consumes the main
retained export, not `artifacts/ignition_demo/reconstruction/`.

## What is generated

| Location | Contents |
| --- | --- |
| `data/interim/ignition_modeling_cache/` | Corrected 39-feature memory-mapped inputs, labels, grid indices, date slices and weather index; v3 rejects old caches |
| `artifacts/ignition_modeling/retained_coordinate_hgb/` | Main joblib model, settings/ordered features/training scope/commit/checksums JSON, training diagnostics and verification |
| `docs/ignition_demo/` | Current 80-iteration/39-input report, learning guide, walkthrough and verification plan; presentation files and `reconstruction_evidence.json` are historical 40-iteration materials |

## Prediction interface

All JSON uses UTF-8, dates use local `America/Toronto` calendar days, and missing
numeric values are JSON `null`. Scores are fractions between 0 and 1.

| GET endpoint | Response |
| --- | --- |
| `/architecture` | Full interactive architecture of both AI capabilities |
| `/satellite-replay` | Archived purple replay and satellite comparison |
| `/outlook` | Experimental seven-day ignition dashboard |
| `/api/atlas-spread?date=YYYY-MM-DD&grid_id=...` | Six-hour outlook spread for a selected cell. Omit `grid_id` to run the top three. |
| `/api/metadata` | Date range, 80-iteration model provenance, ordered 39 features, illustrative cutoffs and limitations |
| `/api/grid` | EPSG:3978 cell origins, geographic centroids and the frozen 10 km grid footprint (not an official boundary) |
| `/api/predictions?date=2019-07-01` | Scores, recorded labels, weather quality and all eight daily confusion tables |
| `/api/cell?date=2019-07-01&grid_id=...` | Score and exact ordered 39 inputs for a cell |
| `/api/download?date=2019-07-01` | Full-precision CSV containing all 9,673 cells |
| `/api/spread?date=2019-07-01&grid_id=...` | FBP results for a what-if fire, or a 502 JSON error if the simulator is unavailable |

Prediction arrays align with the cell order returned by `/api/grid`. The
service explicitly reorders the cache's daily rows by grid index. Missing or
duplicate dates and out-of-range dates return 400; unknown cells and routes
return 404. Missing startup artifacts produce a recovery instruction.

## Checks

```powershell
.\.venv-demo\Scripts\python.exe -m unittest discover -s tests -v
node --test frontend/tests/spread-playback.test.mjs
```

Run `python -m pytest backend/tests/test_outlook.py` in the outlook environment
with pytest installed to check the outlook routes, selected-cell run and
fuel-moisture fallback.

Real-artifact checks run when the main retained export exists. Otherwise,
isolated joblib/cache fixtures exercise the model-selection, HTTP and integrity
contracts without downloaded data. Demo cutoffs are illustrative, not the
previous model's validated policy; daily observed counts are descriptive.

Run the browser integration checks with Node.js 20 or later. Keep the Atlas
running on its default port in a separate terminal. From the repository root:

```powershell
New-Item -ItemType Directory -Force output/playwright
npx --yes --package @playwright/cli playwright-cli install-browser chromium
npx --yes --package @playwright/cli playwright-cli -s=atlas open http://127.0.0.1:8766/
npx --yes --package @playwright/cli playwright-cli -s=atlas run-code --filename frontend/tests/verify_browser.js
npx --yes --package @playwright/cli playwright-cli -s=atlas close
```

The browser check verifies the model metadata, grid and scores, the selected
cell, CSV row alignment, replay controls, and the live FBP response. A live FBP
request can take several minutes when it needs to download its inputs.

## Learning materials

Read `docs/ignition_demo/learning_guide.md`, then follow
`docs/ignition_demo/demo_script.md`. The current report and verification plan
describe the retained 80-iteration, 39-input model and clean export provenance.
The existing presentation and its generator remain historical materials, not
current-model performance evidence.

The shared `docs/ignition_demo/architecture.html` map includes the API and
frontend connections, the separate ignition development branch, and the
learned fire-spread pipeline. Its source links open the exact 18 November 2026
code snapshot on GitHub. Generated model/data files still require local
rebuilding or transfer. The editable Archify specification and compact
verification record are beside the HTML as `architecture.json` and
`architecture-verification.json`.

The editable presentation is ready to use. Regenerating it with
`build_presentation.mjs` additionally requires the bundled Artifact Tool,
the captured app screenshot, and `IGNITION_PRESENTATION_SKILL_DIR` and
`IGNITION_PRESENTATION_RUNTIME_DIR` set to the installed presentation tools
and dependency directory. These authoring tools are separate from running
the app.
