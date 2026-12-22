export const HOT_TEMP_C = 60;
export const LOW_BATTERY = 20;
export const HIGH_LOAD = 85;
export const HIGH_RAM = 90;

export const PRINT_MOODS = ['printing', 'paused', 'error', 'done'];

export const MOOD_PRIORITY = [
	'error',
	'paused',
	'printing',
	'done',
	'hot',
	'overload',
	'sleepy',
	'charging',
	'full',
	'dancing',
	'rainy',
	'sunny',
	'busy',
];

export function printerMood(state) {
	switch (String(state || '').toUpperCase()) {
		case 'RUNNING':
			return 'printing';
		case 'PAUSE':
			return 'paused';
		case 'FAILED':
			return 'error';
		case 'FINISH':
			return 'done';
		default:
			return null;
	};
};

/** Mood for a weather icon name; icon names are the same in every language. */
export function weatherMood(icon) {
	const name = String(icon || '');

	if (/^weather-(showers|storm)/.test(name)) {
		return 'rainy';
	};

	return /^weather-clear(?!-night)/.test(name) ? 'sunny' : null;
};

/** At night or while the user is away the face sleeps, unless something needs attention. */
export function restingMood(mood) {
	return [...PRINT_MOODS, 'hot', 'overload'].includes(mood) ? mood : 'sleepy';
};

export const DEFAULT_THRESHOLDS = {
	hot: HOT_TEMP_C,
	battery: LOW_BATTERY,
	load: HIGH_LOAD,
	ram: HIGH_RAM,
};

export function normalizeThresholds(thresholds = {}) {
	return {
		hot: thresholds?.hot ?? HOT_TEMP_C,
		battery: thresholds?.battery ?? LOW_BATTERY,
		load: thresholds?.load ?? HIGH_LOAD,
		ram: thresholds?.ram ?? HIGH_RAM,
	};
};

export function conditionsFor({temp = null, load = null, ram = null, battery = null, charging = false, full = false}, thresholds = DEFAULT_THRESHOLDS) {
	const active = [];

	if (temp !== null && temp >= thresholds.hot) {
		active.push('hot');
	};

	if (ram !== null && ram >= thresholds.ram) {
		active.push('overload');
	};

	if (battery !== null && battery <= thresholds.battery && !charging) {
		active.push('sleepy');
	};

	if (charging && battery !== null && battery < 100) {
		active.push('charging');
	};

	if (full) {
		active.push('full');
	};

	if (load !== null && load >= thresholds.load) {
		active.push('busy');
	};

	return active;
};

export function dominantMood(active, priority = MOOD_PRIORITY) {
	for (const mood of priority) {
		if (active.includes(mood)) {
			return mood;
		};
	};

	return 'chill';
};
