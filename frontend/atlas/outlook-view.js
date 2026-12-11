const get = id => document.getElementById('viewer-' + id);
const days = get('days');
const overview = get('map');
const geography = get('geography');
const areaSelect = get('area');
const player = get('player');
const timeline = get('timeline');
const canvas = get('spread-map');
const ink = canvas.getContext('2d');

const cellSize = 10000;
const mapWidth = 720;
const mapHeight = 475;
const svgNamespace = 'http://www.w3.org/2000/svg';
const sourceLabels = new Map([
  ['weather', 'Uses forecast weather'],
  ['mixed', 'Forecast weather for some areas'],
  ['history', 'Uses historical patterns'],
]);
const longDate = new Intl.DateTimeFormat('en-CA', {dateStyle: 'full', timeZone: 'UTC'});
const dayName = new Intl.DateTimeFormat('en-CA', {weekday: 'short', timeZone: 'UTC'});
const shortDate = new Intl.DateTimeFormat('en-CA', {month: 'short', day: 'numeric', timeZone: 'UTC'});
const percent = new Intl.NumberFormat('en-CA', {style: 'percent', maximumFractionDigits: 4});
const hectares = new Intl.NumberFormat('en-CA', {maximumFractionDigits: 2});

let requestedDay;
let dayRequest;
let spreadRequest;
let day;
let selected;
let mapProjection;
let outline;
let marker;
let playback;
let animationFrame;

function dateValue(value) {
  const date = new Date(value + 'T00:00:00Z');
  if (!Number.isFinite(date.valueOf()) || date.toISOString().slice(0, 10) !== value) {
    throw new Error('Invalid date');
  }
  return date;
}

function notice(message, retry = false, completed = false) {
  get('status').textContent = message;
  get('status').classList.toggle('is-complete', completed);
  get('retry').hidden = !retry;
}

async function api(path, options) {
  const response = await fetch('/api/outlook-view/' + path, options);
  if (response.status === 401) location.replace('/login?next=%2Foutlook-view');
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const error = new Error(data?.message || data?.error || 'The outlook is unavailable.');
    error.status = response.status;
    throw error;
  }
  return data;
}

function svg(name, attributes) {
  const node = document.createElementNS(svgNamespace, name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value));
  return node;
}

function projection(bounds, width, height, padding, minimumSpan = 1) {
  const {west, east, south, north} = bounds;
  const centerX = (west + east) / 2;
  const centerY = (south + north) / 2;
  const scale = Math.min((width - padding * 2) / Math.max(east - west, minimumSpan),
    (height - padding * 2) / Math.max(north - south, minimumSpan));
  return {
    scale, centerX, centerY,
    x: x => width / 2 + (x - centerX) * scale,
    y: y => height / 2 - (y - centerY) * scale,
  };
}

function overviewMap(boundary, areas) {
  const polygons = boundary?.type === 'Polygon' ? [boundary.coordinates] :
    boundary?.type === 'MultiPolygon' ? boundary.coordinates : [];
  const rings = polygons.flat();
  const bounds = {west: Infinity, east: -Infinity, south: Infinity, north: -Infinity};
  for (const ring of rings) {
    if (!Array.isArray(ring) || ring.length < 4) throw new Error('Invalid study area');
    for (const [x, y] of ring) {
      if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error('Invalid study area');
      bounds.west = Math.min(bounds.west, x);
      bounds.east = Math.max(bounds.east, x);
      bounds.south = Math.min(bounds.south, y);
      bounds.north = Math.max(bounds.north, y);
    }
  }
  if (!(bounds.east > bounds.west && bounds.north > bounds.south)) throw new Error('Invalid study area');
  const view = projection(bounds, mapWidth, mapHeight, 22);
  const path = rings.map(ring =>
    'M' + ring.map(([x, y]) => view.x(x).toFixed(2) + ',' + view.y(y).toFixed(2)).join(' L') + ' Z'
  ).join(' ');
  const map = document.createDocumentFragment();
  outline = svg('path', {d: path, class: 'viewer-footprint'});
  map.append(outline);
  const size = cellSize * view.scale;
  for (const area of areas) {
    map.append(svg('rect', {
      x: (view.x(area.x) - size / 2).toFixed(2),
      y: (view.y(area.y) - size / 2).toFixed(2),
      width: size.toFixed(2), height: size.toFixed(2),
      class: 'viewer-highlight', 'data-area': area.id,
    }));
  }
  marker = svg('circle', {r: Math.max(5, size), class: 'viewer-selected'});
  map.append(marker);
  mapProjection = view;
  geography.replaceChildren(map);
}

function stopPlayback() {
  cancelAnimationFrame(animationFrame);
  animationFrame = undefined;
  get('play').textContent = 'Play';
}

function clearSpread() {
  spreadRequest?.abort();
  spreadRequest = undefined;
  stopPlayback();
  playback = undefined;
  get('spread').hidden = true;
  get('simulate').disabled = false;
  get('spread-status').textContent = '';
}

function selectArea(area) {
  if (selected?.id === area.id) return;
  clearSpread();
  selected = area;
  areaSelect.querySelector('[data-map-choice]')?.remove();
  if (area.rank == null) {
    const option = new Option('Area selected on map', area.id);
    option.dataset.mapChoice = '';
    areaSelect.add(option);
  }
  areaSelect.value = area.id;
  marker.setAttribute('cx', String(mapProjection.x(area.x)));
  marker.setAttribute('cy', String(mapProjection.y(area.y)));
  get('area-rank').textContent = area.rank == null ? 'This area is outside the highlighted set.' :
    'Highlight ' + area.rank + ' of ' + day.areas.length + ' · ' + area.region.replace('46 N', '46° N');
  get('estimate').hidden = area.rank == null;
  if (area.rank != null) {
    get('probability').textContent = area.probability > 0 && area.probability < 0.000001
      ? '< 0.0001%' : percent.format(area.probability);
  }
}

function showDay(date, data) {
  if (data.date !== date || !Array.isArray(data.areas) || !sourceLabels.has(data.source) ||
      typeof data.outsideSeason !== 'boolean') throw new Error('Invalid outlook data');
  if (!data.areas.length) {
    notice('No outlook highlights are available for this day.');
    return;
  }
  const areas = data.areas.map((area, i) => {
    if (typeof area.id !== 'string' || typeof area.region !== 'string' ||
        ![area.x, area.y, area.probability].every(Number.isFinite) ||
        area.probability < 0 || area.probability > 1) throw new Error('Invalid study-area cell');
    return {...area, rank: i + 1};
  });
  overviewMap(data.boundary, areas);
  day = {date, areas, lookup: new Map(areas.map(area => [area.id, area]))};
  areaSelect.replaceChildren(...areas.map(area => new Option(area.rank + ' · ' +
    area.region.replace('46 N', '46° N'), area.id)));
  get('date').textContent = longDate.format(dateValue(date));
  get('source').textContent = sourceLabels.get(data.source);
  get('season').hidden = !data.outsideSeason;
  get('day').hidden = false;
  selectArea(areas[0]);
  notice(longDate.format(dateValue(date)) + '. The highest-ranked area is selected.', false, true);
}

async function chooseDay(date) {
  requestedDay = date;
  day = undefined;
  selected = undefined;
  dayRequest?.abort();
  const request = new AbortController();
  dayRequest = request;
  clearSpread();
  get('day').hidden = true;
  for (const button of days.children) {
    button.setAttribute('aria-pressed', String(button.dataset.date === date));
  }
  notice('Loading the selected day…');
  try {
    const data = await api('day?' + new URLSearchParams({date}), {signal: request.signal});
    if (!request.signal.aborted) showDay(date, data);
  } catch (error) {
    if (request.signal.aborted) return;
    if (error.status === 400) {
      requestedDay = undefined;
      get('date-section').hidden = true;
      notice('The available dates may have changed. Reload the list to choose a day.', true);
      return;
    }
    notice('The outlook for this day is unavailable.', true);
  }
}

async function loadOutlook() {
  notice('Loading the seven-day outlook…');
  try {
    const {rows} = await api('dates');
    if (!Array.isArray(rows) || !rows.length) throw new Error('No outlook dates');
    days.replaceChildren(...rows.map(({date}) => {
      const value = dateValue(date);
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.date = date;
      button.setAttribute('aria-label', longDate.format(value));
      const name = document.createElement('span');
      name.textContent = dayName.format(value);
      const label = document.createElement('span');
      label.textContent = shortDate.format(value);
      button.append(name, label);
      button.addEventListener('click', () => chooseDay(date));
      return button;
    }));
    get('date-section').hidden = false;
    chooseDay(rows[0].date);
  } catch {
    notice('The seven-day outlook is unavailable.', true);
  }
}

function chooseOnMap(event) {
  const highlighted = day.lookup.get(event.target.dataset.area);
  if (highlighted) {
    selectArea(highlighted);
    return;
  }
  const transform = overview.getScreenCTM();
  if (!transform) return;
  const point = new DOMPoint(event.clientX, event.clientY).matrixTransform(transform.inverse());
  if (!outline.isPointInFill(point)) return;
  const {centerX, centerY, scale} = mapProjection;
  const west = Math.floor((centerX + (point.x - mapWidth / 2) / scale) / cellSize) * cellSize;
  const south = Math.floor((centerY - (point.y - mapHeight / 2) / scale) / cellSize) * cellSize;
  const x = west + cellSize / 2;
  const y = south + cellSize / 2;
  if (!outline.isPointInFill(new DOMPoint(mapProjection.x(x), mapProjection.y(y)))) return;
  const id = 'ofr10km_' + west + '_' + south;
  selectArea(day.lookup.get(id) || {id, x, y});
}

function preparePlayback(result) {
  const {west, north, pixel_m: pixel, rows, cols, minutes} = result.fine_cells ?? {};
  const {x: originX, y: originY, hours} = result.start ?? {};
  const finalMinute = hours * 60;
  if (![west, north, pixel, originX, originY].every(Number.isFinite) || pixel <= 0 || hours !== 6 ||
      !Array.isArray(rows) || !Array.isArray(cols) || !Array.isArray(minutes) || !rows.length ||
      rows.length !== cols.length || rows.length !== minutes.length) throw new Error('Invalid spread footprint');

  const bounds = {west: originX, east: originX, north: originY, south: originY};
  const cells = rows.map((row, i) => {
    const column = cols[i];
    const minute = minutes[i];
    if (!Number.isInteger(row) || row < 0 || !Number.isInteger(column) || column < 0 ||
        !Number.isFinite(minute) || minute < 0 || minute > finalMinute) throw new Error('Invalid spread cell');
    const x = west + column * pixel;
    const y = north - row * pixel;
    bounds.west = Math.min(bounds.west, x);
    bounds.east = Math.max(bounds.east, x + pixel);
    bounds.south = Math.min(bounds.south, y - pixel);
    bounds.north = Math.max(bounds.north, y);
    return {x, y, minute};
  });
  cells.sort((a, b) => a.minute - b.minute);
  const view = projection(bounds, canvas.width, canvas.height, 29, 1000);
  return {cells, index: 0, minute: -1, originX, originY, view, pixel, finalMinute};
}

function drawFrame(value) {
  const minute = Math.max(0, Math.min(Math.round(value), playback.finalMinute));
  const {view, cells, pixel} = playback;
  const size = pixel * view.scale;
  if (playback.minute < 0 || minute < playback.minute) {
    ink.clearRect(0, 0, canvas.width, canvas.height);
    playback.index = 0;
  }
  while (playback.index < cells.length && cells[playback.index].minute <= minute) {
    const cell = cells[playback.index++];
    ink.fillStyle = '#8455ad';
    ink.fillRect(view.x(cell.x), view.y(cell.y), size, size);
  }
  ink.beginPath();
  ink.arc(view.x(playback.originX), view.y(playback.originY), 5, 0, Math.PI * 2);
  ink.fillStyle = '#ad4b37';
  ink.fill();
  ink.strokeStyle = '#fff';
  ink.lineWidth = 1.4;
  ink.stroke();
  playback.minute = minute;
  const elapsed = Math.floor(minute / 60) + ' h ' + String(minute % 60).padStart(2, '0') + ' min';
  timeline.value = String(minute);
  timeline.setAttribute('aria-valuetext', elapsed);
  get('clock').textContent = elapsed;
}

function showSpread(data, date, area) {
  if (data.date !== date || data.gridId !== area.id || typeof data.available !== 'boolean') {
    throw new Error('Invalid spread result');
  }
  if (!data.available) {
    get('spread-status').textContent = data.message || 'Spread simulation is unavailable for this area.';
    return;
  }
  if (typeof data.spread !== 'boolean' || !Number.isFinite(data.areaHa) || data.areaHa <= 0) {
    throw new Error('Invalid spread summary');
  }
  playback = preparePlayback(data);
  player.hidden = !data.spread;
  timeline.max = String(playback.finalMinute);
  const context = area.rank != null ? ' · Highlight ' + area.rank : ' · Area selected on map';
  get('scenario-date').textContent = longDate.format(dateValue(date)) + context;
  get('outcome').textContent = (data.spread
    ? 'This scenario assumes a fire starts in the selected area. '
    : 'The simulated fire stayed in its starting cell. ') +
    'Simulated area after six hours: ' + hectares.format(data.areaHa) + ' ha.';
  get('moisture').textContent = typeof data.moistureSource === 'string' && data.moistureSource
    ? 'Fuel moisture: ' + data.moistureSource : '';
  get('spread-status').textContent = '';
  get('spread').hidden = false;
  drawFrame(data.spread ? 0 : playback.finalMinute);
  if (document.activeElement === document.body || document.activeElement === get('simulate')) {
    get('spread-title').focus();
  }
}

async function simulateSpread() {
  const {date} = day;
  const area = selected;
  clearSpread();
  const request = new AbortController();
  spreadRequest = request;
  get('simulate').disabled = true;
  get('spread-status').textContent = 'Running the six-hour simulation…';
  try {
    const data = await api('spread', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({date, gridId: area.id}),
      signal: request.signal,
    });
    if (!request.signal.aborted) showSpread(data, date, area);
  } catch (error) {
    if (!request.signal.aborted) get('spread-status').textContent = error.message || 'Spread simulation is unavailable.';
  } finally {
    if (!request.signal.aborted) get('simulate').disabled = false;
  }
}

function togglePlayback() {
  if (animationFrame) {
    stopPlayback();
    return;
  }
  const startMinute = playback.minute === playback.finalMinute ? 0 : playback.minute;
  const timeStart = performance.now();
  get('play').textContent = 'Pause';
  function advance(now) {
    const minute = startMinute + (now - timeStart) * playback.finalMinute / 9000;
    drawFrame(minute);
    if (playback.minute < playback.finalMinute) animationFrame = requestAnimationFrame(advance);
    else stopPlayback();
  }
  animationFrame = requestAnimationFrame(advance);
}

overview.addEventListener('click', chooseOnMap);
areaSelect.addEventListener('change', () => {
  const area = day.lookup.get(areaSelect.value);
  if (area) selectArea(area);
});
get('retry').addEventListener('click', () => requestedDay ? chooseDay(requestedDay) : loadOutlook());
get('simulate').addEventListener('click', simulateSpread);
get('play').addEventListener('click', togglePlayback);
timeline.addEventListener('input', () => {
  stopPlayback();
  drawFrame(Number(timeline.value));
});
loadOutlook();
