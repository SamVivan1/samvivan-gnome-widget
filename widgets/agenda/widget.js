import {gettext as _} from 'resource:///org/gnome/shell/extensions/extension.js';
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';

import {
	addDays,
	buildDayPlan,
	fitEntries,
	formatCountdown,
	formatTime,
	formatTimeRange,
	isPastEvent,
	nextUp,
	sameDay,
	startOfDay,
} from '../../lib/agendaLogic.js';

export const type = 'agenda';
export function label() { return _('Agenda'); };
export const stylesheet = 'widgets/agenda/stylesheet.css';
export const appIds = ['org.gnome.Calendar.desktop'];
export const defaultSize = 'medium';

const USABLE_PADDING = 30;
const HEADER_HEIGHT = 30;
const UPCOMING_DAYS = 2;
const FILL_EXTRA_DAYS = 11;
// Narrower than this, rows show only the start time to leave room for titles.
const TIME_RANGE_MIN_WIDTH = 340;

function formatHeader(date) {
	return date.toLocaleDateString(undefined, {
		weekday: 'long',
		day: 'numeric',
		month: 'long',
	});
};

function formatDay(date) {
	return date.toLocaleDateString(undefined, {
		weekday: 'short',
		day: 'numeric',
		month: 'short',
	});
};

// The allocated width lags behind while the widget is being resized.
function measureWidth(widget, sizeForWidget) {
	const [width] = sizeForWidget(widget);

	return Math.max(50, width - 28);
};

function formatDayShort(date) {
	return date.toLocaleDateString(undefined, {weekday: 'short'});
};

function eventTimeText(event, day, compact) {
	if (event.allDay) {
		return _('All day');
	};

	if (!sameDay(event.startDate, day)) {
		// Continues from an earlier day: point at when it ends so the
		// arrow is never a mystery.
		return sameDay(event.endDate, day)
			? `→ ${formatTime(event.endDate)}`
			: `→ ${formatDayShort(event.endDate)}`;
	};

	if (!sameDay(event.endDate, day) && event.end > event.start + 60000) {
		return `${formatTime(event.startDate)} →`;
	};

	if (!compact && event.end > event.start + 60000) {
		return formatTimeRange(event.startDate, event.endDate);
	};

	return formatTime(event.startDate);
};

function dayHeaderText(entry) {
	const date = formatDay(entry.date);

	if (entry.kind === 'today') {
		return `${_('Today')} • ${date}`;
	};

	if (entry.isTomorrow) {
		return `${_('Tomorrow')} • ${date}`;
	};

	return date;
};

function eventRow(event, day, createLabel, theme, now, compact) {
	const row = new St.BoxLayout({
		style_class: 'widget-agenda-row',
		x_expand: true,
	});
	const timeClass = [
		'widget-agenda-time',
		event.allDay ? 'widget-agenda-allday' : '',
		compact ? 'widget-agenda-time-compact' : '',
	].filter(Boolean).join(' ');
	const time = createLabel(eventTimeText(event, day, compact), timeClass, `color: ${theme.muted};`);
	const dot = new St.Widget({
		style_class: 'widget-agenda-dot',
		style: `background-color: ${event.sourceColor || theme.accent};`,
	});

	dot.set_size(7, 7);

	time.x_expand = false;
	time.x_align = Clutter.ActorAlign.START;

	const titleStyle = event.holiday
		? `color: ${theme.accent}; font-weight: 700;`
		: `color: ${theme.text};`;
	const title = createLabel(event.summary, 'widget-agenda-title', titleStyle);

	title.clutter_text.set_line_wrap(false);

	row.add_child(time);
	row.add_child(dot);
	row.add_child(title);

	if (isPastEvent(event, now)) {
		row.opacity = 120;
	};

	return row;
};

function renderEntry(entry, createLabel, theme, now, compact) {
	if (entry.kind === 'event') {
		return eventRow(entry.event, entry.day, createLabel, theme, now, compact);
	};

	if (entry.kind === 'day' || entry.kind === 'today') {
		return createLabel(dayHeaderText(entry), 'widget-agenda-day', `color: ${theme.muted}; font-weight: 700;`);
	};

	if (entry.kind === 'empty') {
		return createLabel(_('No events today'), 'widget-agenda-message', `color: ${theme.muted};`);
	};

	if (entry.kind === 'more') {
		return createLabel(_('+%s more').format(entry.count), 'widget-agenda-more', `color: ${theme.muted};`);
	};

	return createLabel(entry.text, 'widget-agenda-section', `color: ${theme.muted}; font-weight: 700; letter-spacing: 1px;`);
};

function formatMessage(calendar) {
	if (!calendar) {
		return _('Calendar module unavailable');
	};

	if (calendar.status === 'unavailable') {
		return _('Calendar data unavailable — install python3-gi and Evolution Data Server');
	};

	if (calendar.status === 'error') {
		return calendar.error || _('Could not read calendar data');
	};

	return _('Loading calendar…');
};

export function style(theme) {
	return `color: ${theme.text}; padding: 12px 14px;`;
};

export function render({body, widget, theme, createLabel, calendar, sizeForWidget}) {
	const [widgetWidth, height] = sizeForWidget(widget);
	const compact = widgetWidth < TIME_RANGE_MIN_WIDTH;
	const usable = height - USABLE_PADDING - HEADER_HEIGHT;
	const now = new Date();
	const today = startOfDay(now);
	const header = new St.BoxLayout({
		style_class: 'widget-agenda-header',
		x_expand: true,
	});

	const headerLabel = createLabel(formatHeader(now), 'widget-agenda-title-date', `color: ${theme.text};`);

	headerLabel.clutter_text.set_line_wrap(false);
	header.add_child(headerLabel);
	body.add_child(header);

	if (!calendar || (calendar.status !== 'ready' && !calendar.available)) {
		body.add_child(new St.Widget({y_expand: true}));
		body.add_child(createLabel(formatMessage(calendar), 'widget-agenda-message', `color: ${theme.muted};`));
		body.add_child(new St.Widget({y_expand: true}));
		return;
	};

	const events = calendar.eventsBetween(today.getTime(), addDays(today, UPCOMING_DAYS + 1).getTime());

	if (events.length === 0) {
		body.add_child(new St.Widget({y_expand: true}));
		body.add_child(createLabel(_('No upcoming events'), 'widget-agenda-message', `color: ${theme.muted};`));
		body.add_child(new St.Widget({y_expand: true}));
		return;
	};

	const entries = buildDayPlan(calendar, today, UPCOMING_DAYS, {extraDays: FILL_EXTRA_DAYS});
	const upcoming = nextUp(entries.filter(entry => entry.kind === 'event').map(entry => entry.event), now);
	let nextCost = 0;

	if (upcoming) {
		const text = upcoming.kind === 'ongoing'
			? _('Happening now: %s until %s').format(upcoming.event.summary, formatTime(upcoming.event.endDate))
			: _('Next up: %s in %s').format(upcoming.event.summary, formatCountdown(upcoming.event.start - now.getTime()));
		const nextLabel = createLabel(text, 'widget-agenda-nextup', `color: ${theme.text}; font-weight: 800;`);

		nextLabel.clutter_text.set_line_wrap(false);
		body.add_child(nextLabel);
		nextCost = nextLabel.get_preferred_height(measureWidth(widget, sizeForWidget))[1];
	};
	const list = new St.BoxLayout({
		orientation: Clutter.Orientation.VERTICAL,
		style_class: 'widget-agenda-list',
		x_expand: true,
	});
	const width = measureWidth(widget, sizeForWidget);

	// Attach the list before measuring so every actor has a theme node from
	// the stage; measuring detached actors spams shell warnings and returns
	// guesses instead of real styled heights.
	body.add_child(new St.Widget({y_expand: true}));
	body.add_child(list);

	// Measure every entry actor and fit exactly what the box holds instead
	// of guessing from font sizes; guesses drift with locale, theme, and
	// text-scaling and end up clipping real content.
	const measured = entries.map(entry => {
		const actor = renderEntry(entry, createLabel, theme, now, compact);

		list.add_child(actor);
		const height = actor.get_preferred_height(width)[1];

		list.remove_child(actor);
		return {entry, height, actor};
	});
	const probe = createLabel(_('+%s more').format(0), 'widget-agenda-more', `color: ${theme.muted};`);

	list.add_child(probe);
	const moreCost = probe.get_preferred_height(width)[1];

	list.remove_child(probe);
	probe.destroy();

	let moreActor = null;

	const fillList = fit => {
		if (moreActor) {
			moreActor.destroy();
			moreActor = null;
		};

		// Detach, never destroy: entry actors are reused across refits.
		list.remove_all_children();

		for (const item of measured.slice(0, fit.shown.length)) {
			list.add_child(item.actor);
		};

		if (fit.hiddenEvents > 0 && fit.moreFits) {
			moreActor = createLabel(
				_('+%s more').format(fit.hiddenEvents),
				'widget-agenda-more',
				`color: ${theme.muted};`);
			list.add_child(moreActor);
		};
	};

	let fit = fitEntries(
		measured.map(item => item.entry),
		Math.max(0, usable - nextCost),
		moreCost,
		(_entry, index) => measured[index].height);

	fillList(fit);
	body.add_child(new St.Widget({y_expand: true}));

	// Preferred heights measured above predate stylesheets and layout, so
	// they over-count. Re-check on a timer until two consecutive snapshots
	// of the allocated rows agree, then fit once against that ground truth.
	// Timers (not allocation signals) drive this because style application
	// and layout race each other differently on every machine.
	let rounds = 0;
	let lastSnapshot = '';
	let timerId = 0;
	let dead = false;

	const stopTimer = () => {
		dead = true;

		if (timerId) {
			GLib.source_remove(timerId);
			timerId = 0;
		};
	};

	body.connect('destroy', stopTimer);
	list.connect('destroy', stopTimer);

	const snapshot = () => list.get_children().map(kid => {
		const box = kid.get_allocation_box();

		return Math.max(0, Math.round(box.y2 - box.y1));
	}).join(',');

	timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 300, () => {
		rounds += 1;

		try {
			if (dead || body.is_finalized?.() || list.is_finalized?.()) {
				timerId = 0;
				return GLib.SOURCE_REMOVE;
			};

			const current = snapshot();
			const stable = current.length > 0 && current === lastSnapshot;

			lastSnapshot = current;

			if (!stable || rounds >= 12) {
				if (rounds >= 12) {
					timerId = 0;
					return GLib.SOURCE_REMOVE;
				};

				return GLib.SOURCE_CONTINUE;
			};

			const allocated = current.split(',').map(Number);
			const refit = fitEntries(
				measured.map(item => item.entry),
				Math.max(0, usable - nextCost),
				moreCost,
				(entry, index) => index < allocated.length && allocated[index] > 0
					? allocated[index]
					: measured[index].height);

			if (refit.shown.length !== fit.shown.length) {
				fit = refit;
				fillList(refit);
				lastSnapshot = '';

				return GLib.SOURCE_CONTINUE;
			};
		} catch {
			timerId = 0;
			return GLib.SOURCE_REMOVE;
		};

		timerId = 0;
		return GLib.SOURCE_REMOVE;
	});
};
