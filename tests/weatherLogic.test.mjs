import assert from 'node:assert/strict';
import test from 'node:test';

import {dailyForecast, hourlyForecast} from '../lib/weatherLogic.js';

const HOUR = 60 * 60 * 1000;
const NOW = new Date(2026, 11, 23, 15, 30).getTime();
const NEXT_HOUR = new Date(2026, 11, 23, 16).getTime();
const hourly = Array.from({length: 56}, (_unused, index) => ({
	time: NEXT_HOUR + index * HOUR,
	temp: index,
	icon: `icon-${new Date(NEXT_HOUR + index * HOUR).getHours()}`,
}));

test('hourlyForecast skips the past and steps through the coming hours', () => {
	const past = {time: NOW - HOUR, temp: 99, icon: 'past'};
	const picked = hourlyForecast([...hourly, past], NOW, {count: 3});

	assert.deepEqual(picked.map(entry => entry.time), [NEXT_HOUR, NEXT_HOUR + 3 * HOUR, NEXT_HOUR + 6 * HOUR]);
});

test('hourlyForecast copes with sparse and empty forecasts', () => {
	const sparse = [{time: NOW + 6 * HOUR, temp: 1, icon: 'a'}, {time: NOW + 12 * HOUR, temp: 2, icon: 'b'}];

	assert.deepEqual(hourlyForecast(sparse, NOW), sparse);
	assert.deepEqual(hourlyForecast([], NOW), []);
});

test('dailyForecast starts tomorrow with the range and midday icon of each day', () => {
	const days = dailyForecast(hourly, NOW);

	assert.equal(days.length, 2);
	assert.deepEqual(days[0], {time: new Date(2026, 11, 24).getTime(), low: 8, high: 31, icon: 'icon-12'});
	assert.deepEqual(dailyForecast([], NOW), []);
});
