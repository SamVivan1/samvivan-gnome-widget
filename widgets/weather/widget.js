import {gettext as _} from 'resource:///org/gnome/shell/extensions/extension.js';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GWeather from 'gi://GWeather';
import Pango from 'gi://Pango';
import St from 'gi://St';

import { dailyForecast, hourlyForecast } from '../../lib/weatherLogic.js';
import { warn } from '../../logger.js';

export const type = 'weather';
export function label() { return _('Weather'); };
export const stylesheet = 'widgets/weather/stylesheet.css';
export const appIds = ['org.gnome.Weather.desktop'];
export const settingsSchema = 'org.gnome.Weather';
export const cacheTtlMs = 10 * 60 * 1000;
export const defaultSize = 'small';

// From these sizes on there is room for the hourly strip and the daily list.
const HOURLY_MIN_WIDTH = 360;
const DAILY_MIN_HEIGHT = 360;
const HOUR_WIDTH = 68;
const DAY_HEIGHT = 30;

export function style(theme) {
	return `color: ${theme.text};`;
};

export function locationNameFromSettings(settings) {
	try {
		const location = locationFromSettings(settings);

		return location?.get_city_name?.() || location?.get_name?.() || null;
	} catch {
		return null;
	};
};

export function locationFromSettings(settings) {
	if (!settings) {
		return null;
	};

	try {
		const locations = settings.get_value('locations');

		return locations.n_children() > 0
			? GWeather.Location.get_world()?.deserialize(locations.get_child_value(0).deep_unpack()) ?? null
			: null;
	} catch (error) {
		warn('weather-location-deserialize', `Could not deserialize Weather app location: ${error.message}`);
		return null;
	};
};

export function infoForLocation(location) {
	const info = GWeather.Info.new(location);

	info.set_application_id('io.github.samvivan1.DesktopWidget');
	info.set_contact_info('https://github.com/SamVivan1/samvivan-gnome-widget');
	info.set_enabled_providers(
		GWeather.Provider.METAR |
		GWeather.Provider.MET_NO |
		GWeather.Provider.OWM);
	return info;
};

export function weatherFromInfo(info, location, displayName = null) {
	const currentInfo = currentConditionsInfo(info);
	// Some stations report a temperature but no sky; the forecast knows better than "Unknown".
	const skyInfo = hasConditions(currentInfo) ? currentInfo : currentForecastInfo(info);
	const locationName = currentInfo.get_location_name();
	const apparent = formatTemperature(currentInfo.get_apparent());

	return {
		temp: formatTemperature(currentInfo.get_temp()),
		summary: hasConditions(skyInfo) ? cleanSummary(skyInfo.get_weather_summary(), locationName) : '',
		location: displayName || location.get_city_name() || locationName,
		icon: skyInfo.get_icon_name() || 'weather-clear',
		feelsLike: apparent && apparent !== '--' ? _('It feels like %s').format(apparent) : null,
		forecast: forecastEntries(info),
	};
};

function hasConditions(info) {
	return info.get_value_sky()[0] || info.get_value_conditions()[0];
};

function forecastEntries(info) {
	return (info.get_forecast_list() ?? []).map(forecast => ({
		time: (forecastUpdateTime(forecast) ?? 0) * 1000,
		temp: temperatureValue(forecast.get_temp()),
		icon: forecast.get_icon_name() || 'weather-clear',
	})).filter(entry => entry.time > 0 && entry.temp !== null);
};

function currentConditionsInfo(info) {
	return formatTemperature(info.get_temp()) !== '--' ? info : currentForecastInfo(info);
};

function forecastUpdateTime(info) {
	const [ok, updateTime] = info.get_value_update();

	return ok ? updateTime : null;
};

function currentForecastInfo(info) {
	const forecasts = info.get_forecast_list() ?? [];
	const now = Math.floor(Date.now() / 1000);
	let bestPast = null;
	let bestFuture = null;

	for (const forecast of forecasts) {
		const updateTime = forecastUpdateTime(forecast);
		const temp = formatTemperature(forecast.get_temp());

		if (updateTime === null || temp === '--') {
			continue;
		};

		if (updateTime <= now && (!bestPast || updateTime > bestPast.updateTime)) {
			bestPast = {forecast, updateTime};
		} else if (updateTime > now && (!bestFuture || updateTime < bestFuture.updateTime)) {
			bestFuture = {forecast, updateTime};
		};
	};

	return bestPast?.forecast ?? bestFuture?.forecast ?? info;
};

function temperatureValue(temperature) {
	const match = String(temperature ?? '').match(/-?\d+(?:[.,]\d+)?/);

	return match ? Number(match[0].replace(',', '.')) : null;
};

function formatTemperature(temperature) {
	const value = temperatureValue(temperature);

	return value === null ? '--' : `${Math.round(value)}°`;
};

function cleanSummary(summary, locationName) {
	if (!summary) {
		return _('Weather unavailable');
	};

	if (locationName && summary.startsWith(`${locationName}: `)) {
		return summary.slice(locationName.length + 2);
	};

	const separator = summary.indexOf(': ');

	return separator >= 0 ? summary.slice(separator + 2) : summary;
};

function fullColorWeatherIcon(iconName) {
	const baseName = String(iconName || 'weather-clear')
		.replace(/-symbolic$/, '')
		.replace(/-(small|large)$/, '');
	const candidates = [
		`${baseName}-large.svg`,
		`${baseName}-small.svg`,
		`${baseName}.svg`,
	];

	for (const candidate of candidates) {
		const path = GLib.build_filenamev(['/usr/share/icons/hicolor/scalable/status', candidate]);
		const file = Gio.File.new_for_path(path);

		if (file.query_exists(null)) {
			return Gio.FileIcon.new(file);
		};
	};

	return null;
};

function weatherIcon(iconName, styleClass = 'widget-weather-icon') {
	const gicon = fullColorWeatherIcon(iconName);

	return new St.Icon({
		style_class: styleClass,
		style: 'icon-shadow: 0 2px 4px rgba(0, 0, 0, 0.42);',
		x_align: Clutter.ActorAlign.START,
		y_align: Clutter.ActorAlign.CENTER,
		...(gicon ? {gicon} : {icon_name: iconName}),
	});
};

function hourlyStrip(hours, createLabel, theme) {
	const strip = new St.BoxLayout({style_class: 'widget-weather-hours', x_expand: true});

	strip.layout_manager.homogeneous = true;

	for (const hour of hours) {
		const column = new St.BoxLayout({
			orientation: Clutter.Orientation.VERTICAL,
			style_class: 'widget-weather-hour',
			x_expand: true,
		});
		const time = new Date(hour.time).toLocaleTimeString(undefined, {hour: 'numeric'});
		const parts = [
			createLabel(time, 'widget-weather-hour-time', `color: ${theme.muted};`),
			weatherIcon(hour.icon),
			createLabel(formatTemperature(hour.temp), 'widget-weather-hour-temp', `color: ${theme.text};`),
		];

		for (const part of parts) {
			part.x_align = Clutter.ActorAlign.CENTER;
			column.add_child(part);
		};

		strip.add_child(column);
	};

	return strip;
};

function dailyList(days, createLabel, theme) {
	const list = new St.BoxLayout({
		orientation: Clutter.Orientation.VERTICAL,
		style_class: 'widget-weather-days',
		x_expand: true,
	});

	for (const day of days) {
		const row = new St.BoxLayout({style_class: 'widget-weather-day', x_expand: true});
		const name = createLabel(
			new Date(day.time).toLocaleDateString(undefined, {weekday: 'short'}),
			'widget-weather-day-name',
			`color: ${theme.text};`);
		const low = createLabel(formatTemperature(day.low), 'widget-weather-day-temp', `color: ${theme.muted};`);
		const high = createLabel(formatTemperature(day.high), 'widget-weather-day-temp', `color: ${theme.text};`);

		for (const label of [name, low, high]) {
			label.y_align = Clutter.ActorAlign.CENTER;
		};

		low.x_expand = false;
		high.x_expand = false;
		row.set_height(DAY_HEIGHT);
		row.add_child(name);
		row.add_child(weatherIcon(day.icon));
		row.add_child(low);
		row.add_child(high);
		list.add_child(row);
	};

	return list;
};

function renderEmpty({body, createLabel, theme, weatherLocation}) {
	const icon = new St.Icon({
		icon_name: 'weather-few-clouds-symbolic',
		style_class: 'widget-weather-empty-icon',
		style: `color: ${theme.muted};`,
		x_align: Clutter.ActorAlign.START,
	});

	body.add_child(icon);
	body.add_child(new St.Widget({y_expand: true}));
	body.add_child(createLabel(
		weatherLocation || _('Weather'),
		'widget-weather-summary',
		`color: ${theme.text};`));

	const hint = createLabel(
		weatherLocation ? _('Weather unavailable') : _('Open Weather to set a location'),
		'widget-weather-feels-like',
		`color: ${theme.muted};`);

	// An ellipsizing label keeps to one line; this one has to wrap in the small size.
	hint.clutter_text.set_ellipsize(Pango.EllipsizeMode.NONE);
	body.add_child(hint);
};

export function render({body, widget, createLabel, theme, weather, weatherLocation, sizeForWidget}) {
	if (!weather) {
		renderEmpty({body, createLabel, theme, weatherLocation});
		return;
	};

	const [width, height] = sizeForWidget(widget);
	const now = Date.now();
	const hours = width >= HOURLY_MIN_WIDTH
		? hourlyForecast(weather.forecast, now, {count: Math.floor((width - 30) / HOUR_WIDTH)})
		: [];
	const days = height >= DAILY_MIN_HEIGHT ? dailyForecast(weather.forecast, now) : [];
	const wide = hours.length > 0;

	const locationRow = new St.BoxLayout({
		style_class: 'widget-weather-location-row',
		x_align: Clutter.ActorAlign.START,
	});
	const locationLabel = createLabel(
		weather.location,
		'widget-weather-location-name',
		`color: ${theme.muted};`);

	locationLabel.x_expand = false;
	locationLabel.clutter_text.set_line_wrap(false);
	locationRow.add_child(locationLabel);
	locationRow.add_child(new St.Icon({
		icon_name: 'find-location-symbolic',
		style_class: 'widget-weather-location-icon',
		style: `color: ${theme.muted};`,
		y_align: Clutter.ActorAlign.CENTER,
	}));

	const current = new St.BoxLayout({
		orientation: Clutter.Orientation.VERTICAL,
		x_expand: true,
	});

	current.add_child(locationRow);
	current.add_child(createLabel(
		weather.temp,
		wide ? 'widget-weather-temp widget-weather-temp-wide' : 'widget-weather-temp',
		`color: ${theme.text};`));

	const align = wide ? Clutter.ActorAlign.END : Clutter.ActorAlign.START;
	const conditions = new St.BoxLayout({
		orientation: Clutter.Orientation.VERTICAL,
		style_class: 'widget-weather-conditions',
		x_align: align,
	});
	const icon = weatherIcon(weather.icon);

	icon.accessible_name = _('Current weather conditions');
	icon.x_align = align;
	conditions.add_child(icon);

	if (weather.summary) {
		const summary = createLabel(weather.summary, 'widget-weather-summary', `color: ${theme.text};`);

		summary.clutter_text.set_line_wrap(false);
		summary.x_align = align;
		conditions.add_child(summary);
	};

	if (weather.feelsLike) {
		const feelsLike = createLabel(weather.feelsLike, 'widget-weather-feels-like', `color: ${theme.muted};`);

		feelsLike.x_align = align;
		conditions.add_child(feelsLike);
	};

	if (wide) {
		const top = new St.BoxLayout({x_expand: true});

		top.add_child(current);
		top.add_child(conditions);
		body.add_child(top);
		body.add_child(new St.Widget({y_expand: true}));
		body.add_child(hourlyStrip(hours, createLabel, theme));
	} else {
		body.add_child(current);
		body.add_child(new St.Widget({y_expand: true}));
		body.add_child(conditions);
	};

	if (days.length > 0) {
		body.add_child(new St.Widget({y_expand: true}));
		body.add_child(dailyList(days, createLabel, theme));
	};
};
