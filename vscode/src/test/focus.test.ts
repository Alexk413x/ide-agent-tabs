import assert from 'node:assert/strict';
import { test } from 'node:test';
import { FocusTracker } from '../focus';

test('a window that never had focus reports 0', () => {
  assert.equal(new FocusTracker(() => 5).at, 0);
});

test('a window that starts focused reports the start time', () => {
  const tracker = new FocusTracker(() => 1700000000000);
  tracker.update(true);
  assert.equal(tracker.at, 1700000000000);
});

test('each gain of focus moves the time and a loss of focus keeps it', () => {
  let now = 100;
  const tracker = new FocusTracker(() => now);
  tracker.update(false);
  assert.equal(tracker.at, 0);
  tracker.update(true);
  assert.equal(tracker.at, 100);
  now = 200;
  tracker.update(false);
  assert.equal(tracker.at, 100);
  now = 300;
  tracker.update(true);
  assert.equal(tracker.at, 300);
});
