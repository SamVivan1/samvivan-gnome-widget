const HOUR_MS = 60 * 60 * 1000;

/** Forecasts `stepHours` apart, starting with the first one after `now`. */
export function hourlyForecast(entries, now, {count = 6, stepHours = 3} = {}) {
	const picked = [];

	for (const entry of [...entries].sort((a, b) => a.time - b.time)) {
		const earliest = picked.length > 0 ? picked.at(-1).time + stepHours * HOUR_MS : now + 1;

		if (picked.length < count && entry.time >= earliest) {
			picked.push(entry);
		};
	};

	return picked;
};

/** Low, high and midday icon for each of the days after today. */
export function dailyForecast(entries, now, {count = 5} = {}) {
	const date = new Date(now);
	const days = [];

	for (let offset = 1; offset <= count; offset++) {
		const start = new Date(date.getFullYear(), date.getMonth(), date.getDate() + offset).getTime();
		const end = new Date(date.getFullYear(), date.getMonth(), date.getDate() + offset + 1).getTime();
		const ofDay = entries.filter(entry => entry.time >= start && entry.time < end);

		if (ofDay.length === 0) {
			continue;
		};

		const noon = start + 12 * HOUR_MS;
		const midday = ofDay.reduce((best, entry) =>
			Math.abs(entry.time - noon) < Math.abs(best.time - noon) ? entry : best);

		days.push({
			time: start,
			low: Math.min(...ofDay.map(entry => entry.temp)),
			high: Math.max(...ofDay.map(entry => entry.temp)),
			icon: midday.icon,
		});
	};

	return days;
};
