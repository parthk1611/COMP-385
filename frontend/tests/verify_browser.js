async (page) => {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const assert = (value, message) => { if (!value) throw new Error(message); };
  const assets = new Map();
  page.on('response', response => assets.set(new URL(response.url()).pathname, response.status()));
  await page.setViewportSize({width: 1440, height: 1000});
  await page.goto('http://127.0.0.1:8766/');
  await page.locator('#status').filter({hasText: '9,673 cells scored'}).waitFor();
  for (const path of ['/', '/style.css', '/app.js', '/spread-playback.mjs', '/api/grid']) {
    assert(assets.get(path) === 200, 'Failed to load ' + path);
  }
  const metadata = await (await page.request.get('http://127.0.0.1:8766/api/metadata')).json();
  assert(metadata.params.max_iter === 80 && metadata.feature_count === 39, 'Retained 80-iteration, 39-input model not served');
  assert(metadata.policy.metric === null && metadata.policy.selection_year === null, 'Cutoffs must remain illustrative');
  assert(await page.locator('#threshold').inputValue() === String(metadata.policy.default_index), 'Illustrative default cutoff not selected');
  assert(await page.locator('#ranking-body button').count() === 30, 'Top-30 ranking absent');
  await page.locator('#ranking-body button').first().click();
  await page.locator('#cell-detail').waitFor({state: 'visible'});
  const selected = await page.locator('#cell-title').innerText();
  assert(await page.locator('#all-features > div').count() === 39, 'Inspector must show all 39 persisted inputs');
  await page.getByRole('button', {name: 'Next day', exact: true}).click();
  await page.locator('#status').filter({hasText: '9,673 cells scored'}).waitFor();
  await page.locator('#cell-detail').waitFor({state: 'visible'});
  assert(await page.locator('#date').inputValue() === '2019-07-02', 'Date step failed');
  assert(await page.locator('#cell-title').innerText() === selected, 'Selection lost across dates');
  const before = Number((await page.locator('#daily-metrics strong').first().innerText()).replaceAll(',', ''));
  await page.locator('#threshold').selectOption('1');
  const after = Number((await page.locator('#daily-metrics strong').first().innerText()).replaceAll(',', ''));
  assert(after >= before, 'Lower cutoff reduced alert count');
  await page.getByRole('checkbox', {name: 'Show recorded ignitions', exact: true}).check();
  await page.getByRole('checkbox', {name: 'Alerts only', exact: true}).check();
  await page.getByRole('button', {name: 'Zoom in', exact: true}).click();
  await page.getByRole('button', {name: 'Reset view', exact: true}).click();
  await page.locator('#ranking-filter').selectOption('observed');
  assert(await page.locator('#ranking-caption').innerText().then(value => value.includes('recorded ignition cells')), 'Recorded-ignition filter failed');
  const downloadPromise = page.waitForEvent('download');
  await page.getByRole('link', {name: 'Download day ↓', exact: true}).click();
  const download = await downloadPromise;
  assert(download.suggestedFilename() === 'ignition_2019-07-02.csv', 'Download date differs');
  await download.saveAs('output/playwright/ignition_2019-07-02.csv');
  const [csv, grid, predictions] = await Promise.all([
    page.request.get('http://127.0.0.1:8766/api/download?date=2019-07-02').then(r => r.text()),
    page.request.get('http://127.0.0.1:8766/api/grid').then(r => r.json()),
    page.request.get('http://127.0.0.1:8766/api/predictions?date=2019-07-02').then(r => r.json()),
  ]);
  const [header, ...rows] = csv.trimEnd().split(/\r?\n/);
  assert(header === 'grid_id,ignition_date,longitude,latitude,score,observed_ignition,weather_missing,station_count',
    'CSV columns changed');
  assert(rows.length === grid.cells.length, 'CSV and grid have different row counts');
  assert(rows.every((line, i) => {
    const [id, date, , , score] = line.split(',');
    return id === grid.cells[i].id && date === predictions.date && Number(score) === predictions.scores[i];
  }), 'CSV must use the displayed date, grid order and scores');
  const badDate = await page.request.get('http://127.0.0.1:8766/api/predictions?date=2020-01-01');
  assert(badDate.status() === 400, 'Invalid API date not rejected');
  await page.locator('#date').fill('2019-05-01');
  await page.locator('#status').filter({hasText: '9,673 cells scored'}).waitFor();
  await page.waitForFunction(() => document.querySelector('#date').value === '2019-05-01' && document.querySelector('#previous').disabled);
  await page.locator('#date').fill('2019-10-31');
  await page.waitForFunction(() => document.querySelector('#date').value === '2019-10-31' && document.querySelector('#next').disabled);
  await page.locator('#date').fill('2019-07-01');
  await page.waitForFunction(() => document.querySelector('#status').textContent.includes('9,673 cells scored') && !document.querySelector('#date').disabled);
  await page.locator('#threshold').selectOption('4');
  await page.locator('#ranking-filter').selectOption('all');
  await page.getByRole('checkbox', {name: 'Alerts only', exact: true}).uncheck();
  await page.locator('#ranking-body button').first().click();
  await page.locator('#cell-detail').waitFor({state: 'visible'});
  await page.locator('.workspace').screenshot({path: 'output/playwright/map-inspector.png'});
  await page.evaluate(() => scrollTo(0, 0));
  await page.screenshot({path: 'output/playwright/desktop.png'});
  const layouts = [];
  for (const [width, height] of [[1440, 1000], [1024, 768], [390, 844]]) {
    await page.setViewportSize({width, height});
    const result = await page.evaluate(() => ({width: innerWidth, pageWidth: document.documentElement.scrollWidth,
      mapWidth: document.querySelector('#map').getBoundingClientRect().width}));
    assert(result.pageWidth <= width + 1, `Page overflows viewport at ${width}px`);
    assert(result.mapWidth > 200, 'Map too narrow');
    layouts.push(result);
    if (width === 390) {
      await page.evaluate(() => scrollTo(0, 0));
      await page.screenshot({path: 'output/playwright/mobile.png', fullPage: true});
    }
  }
  await page.setViewportSize({width: 1440, height: 1000});
  await page.evaluate(() => scrollTo(0, 0));
  const viewerPromise = page.waitForEvent('popup');
  await page.getByRole('link', {name: 'Spread replay ↗', exact: true}).click();
  const viewer = await viewerPromise;
  viewer.on('pageerror', error => errors.push(error.message));
  await viewer.emulateMedia({reducedMotion: 'reduce'});
  await viewer.reload();
  const incidents = viewer.locator('#fire-select option');
  assert(await incidents.count() > 1, 'Replay is missing incident data');
  const firstIncident = await viewer.locator('#map-heading').innerText();
  await viewer.locator('#fire-select').selectOption({index: 1});
  assert(await viewer.locator('#map-heading').innerText() !== firstIncident, 'Incident selection did not update the map');
  assert(await viewer.locator('#steps-body tr').count() > 1, 'Selected incident has no playback steps');
  await viewer.locator('#step-range').focus();
  await viewer.keyboard.press('End');
  assert(await viewer.locator('#step-range').inputValue() === await viewer.locator('#step-range').getAttribute('max'),
    'Replay did not seek to the final step');
  await viewer.getByRole('button', {name: 'Play', exact: true}).click();
  await viewer.getByRole('button', {name: 'Pause', exact: true}).click();
  await viewer.close();

  await page.locator('#spread-hours').selectOption('6');
  const spreadResponse = page.waitForResponse(response => new URL(response.url()).pathname === '/api/spread',
    {timeout: 610000});
  await page.getByRole('button', {name: 'Run FBP spread'}).click();
  const response = await spreadResponse;
  const result = await response.json();
  const sent = new URL(response.url()).searchParams;
  assert(sent.get('date') === '2019-07-01' && sent.get('hours') === '6', 'Unexpected FBP request params');
  if (response.ok()) {
    assert(result.ignition.grid_id === sent.get('grid_id'), 'FBP used a different cell');
    await page.locator('#spread-summary').waitFor({state: 'visible'});
  } else {
    assert(response.status() === 502 && result.error, 'Unexpected FBP error response');
    await page.waitForFunction(message => document.querySelector('#spread-status').textContent === message, result.error);
  }
  assert(errors.length === 0, errors.join('\n'));
  return {status: 'PASS', checks: ['80-iteration retained model', 'illustrative cutoff policy', 'date selection and boundaries', '39-input cell inspection', 'selection retained across dates',
    'threshold changes counts', 'observed and alert-only overlays', 'zoom/reset', 'recorded ignition filter',
    'full-day CSV grid and score alignment', 'invalid API date', 'three responsive layouts',
    'historical incident and playback controls', 'live FBP request and response', 'no page errors'],
    spread: {status: response.status(), error: result.error}, layouts, errors};
}
