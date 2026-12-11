import assert from 'node:assert/strict';
import test from 'node:test';
import {spreadAreaAt} from '../atlas/spread-playback.mjs';

test('area is unavailable when the bridge returns no hourly totals', () => {
  assert.equal(spreadAreaAt([], 30), null);
});

test('area playback starts at the ignition cell and interpolates between hourly totals', () => {
  const byHour = [2, 6];
  assert.equal(spreadAreaAt(byHour, 0), 0.81);
  assert.equal(spreadAreaAt(byHour, 60), 2);
  assert.equal(spreadAreaAt(byHour, 90), 4);
  assert.equal(spreadAreaAt(byHour, 120), 6);
});
