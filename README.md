# COMP-385

The COMP-385 Ontario Wildfire Atlas replays historical ignition scores, shows
an experimental seven-day outlook, runs what-if fire spread from a selected
cell, and compares historical spread with satellite observations.

## Application layout

```text
backend/
  ignition_demo/            Python APIs for Atlas and the outlook service
  requirements.txt          Pinned historical Atlas dependencies
  requirements-outlook.txt  Pinned seven-day outlook dependencies
  tests/                    Outlook integration tests
frontend/
  atlas/              Atlas dashboard and satellite replay
  tests/              JavaScript unit tests and browser integration checks
eda/
  ignition/           Ignition EDA scripts, notebook, reports and figures
  spread/             Spread EDA scripts, reports and figures
preprocessing/
  ignition/           Label and feature builders, corrected cache and model transforms
  spread/             Spread dataset builders and validation
scripts/              Ignition modelling, source downloads and compatibility entry points
capability_2_fire_spread/
  scripts/            FBP simulator, source downloads and viewer exporter
  tests/              Spread unit and integration suites
data/                 Shared inputs and generated feature cache
docs/                 Architecture, model reports and reproducibility guides
tests/                Ignition and HTTP integration suites
```

## Set up and run the Atlas

Use Python 3.12. Run these commands in PowerShell from the repository root.

```powershell
py -3.12 -m venv .venv-demo
.\.venv-demo\Scripts\python.exe -m pip install -r backend/requirements.txt
# For live FBP spread, add the geospatial dependencies used by the bridge.
.\.venv-demo\Scripts\python.exe -m pip install pyproj==3.8.0 rasterio==1.5.2
```

Transfer the trusted retained HGB80 export at
`artifacts/ignition_modeling/retained_coordinate_hgb/` and its matching
39-feature cache at `data/interim/ignition_modeling_cache/`, or rebuild both
using the [Atlas setup guide](ignition_demo/README.md). The frozen 10 km grid
is tracked. Live FBP spread uses its pinned tuning and cached fuel, terrain
and weather, or the remote source services on the first run. The archived
satellite replay includes its data in Atlas.

```powershell
.\Start-IgnitionDemo.ps1 -NoBrowser
# Or launch the module directly from the repository root.
.\.venv-demo\Scripts\python.exe -m backend.ignition_demo.server
```

Open <http://127.0.0.1:8766/> to use **2019 replay** in Atlas. Double-clicking
`Start-IgnitionDemo.cmd` also starts the server and opens Atlas in a browser.
For **Seven-day outlook** and the purple selected-cell animation, start the
[outlook service](ignition_demo/README.md#run-the-seven-day-outlook) alongside
Atlas. **Satellite replay** opens the archived purple comparison viewer.

### Run Atlas with sign-in

Install the sign-in dependencies, then run the Atlas with a path to a private
SQLite database. Use the same Python 3.12 environment as the Atlas.

```sh
python -m pip install -r backend/requirements-auth.txt
python -m backend.ignition_demo.server --auth-db "$HOME/.atlas/accounts.sqlite3"
```

Open <http://127.0.0.1:8766/login>. Users can create an account with an email
and password. Accounts start on **Access pending** until a Technical
Administrator assigns a role. Atlas includes the two operational roles in
the report and a simplified Outlook Viewer.

- **Analyst** opens the research dashboard with ignition results, downloads,
  outlook, and spread replay and simulation.
- **Technical Administrator** opens **Manage users** to assign roles.
  Preparing datasets and running model experiments remains an offline workflow.
- **Outlook Viewer** opens a single page with the seven-day ignition outlook
  and a six-hour spread simulation for the selected area.

Keep the SQLite database outside the repository. Confirm who controls an
account before assigning its role, since sign-up uses the email as an account
ID. Select an account's role and save in Manage users. Choose **No role** to
return it to pending access. The affected account signs back in after a
role change.

On an upgrade, existing Analyst and Firefighter accounts use Analyst access,
Admin accounts become Technical Administrators, and Community accounts
wait for an assignment. The accounts keep their passwords.

An account from an earlier installation that never had a password requires
operator-assisted recovery before it can sign in by password.

To set up the first Technical Administrator on a new installation, register
the account and run this command once from a terminal that can access the
local database.

```sh
python -m backend.ignition_demo.server --auth-db "$HOME/.atlas/accounts.sqlite3" --set-role owner@example.org technical_administrator
```

When using an HTTPS reverse proxy, pass its public origin with
`--auth-origin`, preserve its Host header, and expose only the Atlas port.
The outlook service belongs on the private loopback interface.

With the sign-in dependencies installed, run the account and session tests
with `python -m unittest discover -s backend/tests -p test_auth.py`.

## Run the tests

```powershell
.\.venv-demo\Scripts\python.exe -m unittest discover -s tests -v
node --test frontend/tests/spread-playback.test.mjs
py -3.12 -m venv .venv-spread
.\.venv-spread\Scripts\python.exe -m pip install -r capability_2_fire_spread/requirements.txt
Push-Location capability_2_fire_spread
..\.venv-spread\Scripts\python.exe -m unittest discover -s tests -v
Pop-Location
```

Use Node.js 20 or later for the browser tests. With the Atlas running, follow
the [Playwright instructions](ignition_demo/README.md#checks) to verify the
dashboard, CSV export and historical replay end to end. The Python suites run
their fixture tests on a fresh checkout and identify which real-artifact
checks need generated files. The [spread guide](capability_2_fire_spread/README.md)
lists the commands to rebuild those files.

The established baseline is a 2010–2019 Ontario Fire Region 10 km fire-season
cell/day ignition label panel. The large label and feature panels are
reproducible build artifacts, while their compact inputs, manifests, audits, and
the v1 feature implementation are tracked. The current `ignition-feature-v1.1.0`
build has 51 columns and 39 selected predictors: calendar, static CDEM terrain,
prior-day CWFIS weather/FWI, past-only ignition history with its explicit
censor flag, and two static cell-centre coordinates, without changing the panel's row universe. The
coordinates are `grid_x_m + 5000` and `grid_y_m + 5000` in EPSG:3978 metres,
fixed per full 10 km cell, not ignition locations or clipped centroids.

See [the ignition feature documentation](docs/ignition_features.md) for source
provenance, leakage boundaries, deferred feature families, and reproducible
build commands.

See [the completed model comparison](docs/modeling/final_report.md) for the
logistic regression and histogram gradient boosting results, independent
verification, threshold tradeoffs and reproduction commands. The modelling
cache corrects v1 weather station selection and source-date joins; the original
v1 EDA below describes the uncorrected download.
The [development-only HGB tuning guide](docs/modeling/README.md#development-only-hgb-tuning)
describes the bounded follow-up experiments without reusing the 2019 test.

The [Ontario Ignition Atlas](ignition_demo/README.md) turns the verified model
into a local historical risk-map demo. Double-click `Start-IgnitionDemo.cmd`
on a prepared Windows checkout. It includes date-based predictions, cell
inspection, validation-selected alert controls and CSV exports. Read the
[implementation report](docs/ignition_demo/report.md),
[learning guide](docs/ignition_demo/learning_guide.md), and
[presentation](docs/ignition_demo/presentation.pptx).
The [interactive architecture map](docs/ignition_demo/architecture.html) also
shows both AI capabilities, the ignition demo API, the separate ignition
development branch, and the learned fire-spread pipeline. Open **Architecture**
in the demo site's header, or open the standalone HTML directly. Component
source links point to the verified 18 November 2026 code snapshot.

See [the ignition EDA](eda/ignition/reports/README.md) for historical v1.0.0 (48-column)
full-panel counts and missingness from the 2026-10-05 rebuild, feature
explanations, figures, the notebook, and reproduction commands. The current
`data/metadata/ignition_feature_selection_v1.json` is the only authoritative
39-predictor list: 36 original fields, history-censor flag, then coordinates.
The main corrected-weather cache, HGB and demo all consume these persisted
fields without appending duplicates; old 36-column caches are rejected.

Run preprocessing modules from the repository root, for example
`python -m preprocessing.ignition.build_ignition_feature_panel --help` or
`python -m preprocessing.spread.build_spread_master --help`. The existing commands
under `scripts/` also work.

The 2026-11-19 main-pipeline rebuild completed the 51-column panel and
39-column corrected-weather cache. Its retained 80-iteration joblib model
matches the experiment pickle bit-for-bit on all 2010–2016 development rows.
The demo serves that export and displays the frozen 10 km grid footprint.
See `docs/modeling/README.md` for commands, provenance and verification.
Static geometry adds no dynamic source or operational forecasting claim.

The second AI capability, wind-driven fire spread, has its own folder:
[`capability_2_fire_spread/`](capability_2_fire_spread/README.md). It holds a
separate dataset of 752 Ontario fires from 2012–2025 with their growth rebuilt
from satellite passes, hourly wind and fire-weather codes, fuel and terrain,
the Canadian FBP spread simulator, and ten learned models compared with it on
2021–2024 fires. Its README gives the results of every experiment. It is never
an ignition input.
