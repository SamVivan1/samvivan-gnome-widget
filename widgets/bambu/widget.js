import {gettext as _} from 'resource:///org/gnome/shell/extensions/extension.js';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {
	PRINT_MOODS,
	conditionsFor,
	dominantMood,
	normalizeThresholds,
	printerMood,
	restingMood,
	weatherMood,
} from '../../lib/mood.js';
import { contrastInk, hexToRgb } from '../../lib/color.js';
import { roundedRect } from '../../lib/draw.js';

export const type = 'bambu';
export function label() { return _('Bambu Lab'); };
export const stylesheet = 'widgets/bambu/stylesheet.css';
export const defaultSize = 'medium';
export const defaultInLayout = false;

function stateLabel(state) {
	switch (state) {
		case 'IDLE': return _('Idle');
		case 'RUNNING': return _('Printing');
		case 'PAUSE': return _('Paused');
		case 'FINISH': return _('Finished');
		case 'FAILED': return _('Failed');
		case 'PREPARE': return _('Preparing');
		case 'SLICING': return _('Slicing');
		default: return null;
	};
};

const STATE_COLORS = {
	RUNNING: '#3a944a',
	PAUSE: '#c88800',
	FINISH: '#3584e4',
	FAILED: '#e62d42',
	PREPARE: '#9141ac',
	SLICING: '#2190a4',
	IDLE: null,
};

// The same hues, bright enough to read on dark glass.
const DARK_STATE_COLORS = {
	RUNNING: '#57e389',
	PAUSE: '#f8c33c',
	FINISH: '#81bbff',
	FAILED: '#ff8a86',
	PREPARE: '#dc9df0',
	SLICING: '#6fd6e6',
};

function clampProgress(value) {
	const number = Number(value);

	if (!Number.isFinite(number)) {
		return null;
	};

	return Math.max(0, Math.min(100, number));
};

function normalizeColor(color) {
	const value = String(color || '').trim();

	if (!value) {
		return '#8a8a8a';
	};

	return value.startsWith('#') ? value : `#${value}`;
};

function formatRemaining(minutes) {
	const total = Number(minutes);

	if (!Number.isFinite(total) || total <= 0) {
		return null;
	};

	const rounded = Math.round(total);
	const hours = Math.floor(rounded / 60);
	const mins = rounded % 60;

	if (hours <= 0) {
		return _('%s min left').format(mins);
	};
	if (mins === 0) {
		return _('%s h left').format(hours);
	};

	return _('%s h %s min left').format(hours, mins);
};

function temperature(value) {
	const number = Number(value);

	return Number.isFinite(number) ? `${Math.round(number)}°` : '--';
};

const ProgressRing = GObject.registerClass(
	class ProgressRing extends St.DrawingArea {
		_init(progress, color, theme) {
			super._init({style_class: 'widget-bambu-ring'});
			this.setValues(progress, color, theme);
		};

		setValues(progress, color, theme) {
			this._progress = clampProgress(progress);
			this._color = color;
			this._trackColor = theme?.dark ? [1, 1, 1, 0.16] : [0, 0, 0, 0.11];
			this.queue_repaint();
		};

		vfunc_repaint() {
			const cr = this.get_context();
			const [width, height] = this.get_surface_size();

			if (width <= 0 || height <= 0) {
				cr.$dispose();
				return;
			};

			const lineWidth = Math.max(6, Math.round(Math.min(width, height) * 0.09));
			const radius = Math.min(width, height) / 2 - lineWidth / 2 - 1;
			const centerX = width / 2;
			const centerY = height / 2;

			cr.setLineCap(1);
			cr.setLineWidth(lineWidth);
			cr.arc(centerX, centerY, radius, 0, Math.PI * 2);
			cr.setSourceRGBA(...this._trackColor);
			cr.stroke();

			if (this._progress !== null) {
				cr.arc(centerX, centerY, radius, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * (this._progress / 100));
				cr.setSourceRGBA(...hexToRgb(this._color), 1);
				cr.stroke();
			};

			cr.$dispose();
		};
	});

const HOT_COLOR = '#ff5b52';
const CRITICAL_COLOR = '#ff4d4d';
const PAUSED_COLOR = '#c88800';
const DONE_COLOR = '#3584e4';
const CRITICAL_STRESS = 3;
const DEV_MOODS = ['chill', 'hot', 'sleepy', 'charging', 'busy', 'overload', ...PRINT_MOODS];
const DEV_CYCLE_SECONDS = 3.5;

function moodLabel(mood) {
	// Built per call: gettext is only bound after module import, so a
	// module-level map would freeze every label in English.
	return {
		chill: _('Chill'),
		hot: _('Hot'),
		sleepy: _('Sleepy'),
		charging: _('Charging'),
		full: _('Full'),
		dancing: _('Dancing'),
		rainy: _('Rainy'),
		sunny: _('Sunny'),
		busy: _('Busy'),
		overload: _('Overloaded'),
		printing: _('Printing'),
		paused: _('Paused'),
		error: _('Error'),
		done: _('Finished'),
	}[mood] ?? mood;
};
const ACTIVE_TICK_MS = 66;
const AMBIENT_TICK_MS = 200;
const IDLE_TICK_MS = 250;
// Ambient moods only drift slowly (breathing, zzz, drifting notes/rain/sun
// rays). Repainting them at the full effect rate wastes compositor frames
// all day; 5 fps keeps them alive without hammering the shell.
const AMBIENT_MOODS = ['sleepy', 'done', 'paused', 'dancing', 'rainy', 'sunny'];




function readSysFile(path) {
	try {
		const [ok, bytes] = GLib.file_get_contents(path);

		if (!ok || !bytes) {
			return null;
		};

		return new TextDecoder().decode(bytes).trim();
	} catch (error) {
		return null;
	};
};

function listSysDir(path) {
	const dir = Gio.File.new_for_path(path);

	if (!dir.query_exists(null)) {
		return [];
	};

	const names = [];

	try {
		const iter = dir.enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
		let info;

		while ((info = iter.next_file(null)) !== null) {
			names.push(info.get_name());
		};
	} catch (error) {
		return [];
	};

	return names;
};

function readBattery() {
	let percentage = null;
	let charging = false;
	let full = false;

	for (const name of listSysDir('/sys/class/power_supply')) {
		const base = `/sys/class/power_supply/${name}`;

		if ((readSysFile(`${base}/type`) || '').toLowerCase() !== 'battery') {
			continue;
		};

		const capacity = Number(readSysFile(`${base}/capacity`));
		const status = (readSysFile(`${base}/status`) || '').toLowerCase();

		if (Number.isFinite(capacity)) {
			percentage = Math.max(0, Math.min(100, Math.round(capacity)));
		};

		charging = status === 'charging';
		full = status === 'full' || (charging && percentage === 100);
		break;
	};

	return {percentage, charging, full};
};

function readTemperature() {
	let best = null;

	for (const name of listSysDir('/sys/class/thermal')) {
		if (!name.startsWith('thermal_zone')) {
			continue;
		};

		const base = `/sys/class/thermal/${name}`;
		const raw = Number(readSysFile(`${base}/temp`));

		if (!Number.isFinite(raw)) {
			continue;
		};

		const celsius = raw > 1000 ? raw / 1000 : raw;

		if (celsius <= 0 || celsius > 150) {
			continue;
		};

		const preferred = /x86_pkg_temp|cpu|pkg|core|soc|acpitz|k10temp|zenpower/.test((readSysFile(`${base}/type`) || '').toLowerCase());

		if (best === null || (preferred && !best.preferred) || (preferred === best.preferred && celsius > best.temp)) {
			best = {temp: celsius, preferred};
		};
	};

	return best ? best.temp : null;
};

function readLoad() {
	const line = readSysFile('/proc/loadavg');

	if (!line) {
		return null;
	};

	const load = Number(line.split(/\s+/)[0]);
	const cores = Math.max(1, GLib.get_num_processors ? GLib.get_num_processors() : 1);

	if (!Number.isFinite(load)) {
		return null;
	};

	return Math.max(0, Math.min(100, Math.round((load / cores) * 100)));
};

function readMemory() {
	const text = readSysFile('/proc/meminfo');

	if (!text) {
		return null;
	};

	let total = null;
	let available = null;
	let free = null;
	let buffers = null;
	let cached = null;

	for (const line of text.split('\n')) {
		const [key, rawValue] = line.split(':');

		if (!key || !rawValue) {
			continue;
		};

		const value = Number(rawValue.trim().split(/\s+/)[0]);

		if (!Number.isFinite(value)) {
			continue;
		};

		switch (key) {
			case 'MemTotal': total = value; break;
			case 'MemAvailable': available = value; break;
			case 'MemFree': free = value; break;
			case 'Buffers': buffers = value; break;
			case 'Cached': cached = value; break;
			default: break;
		};
	};

	if (!Number.isFinite(total) || total <= 0) {
		return null;
	};

	if (!Number.isFinite(available)) {
		if (!Number.isFinite(free)) {
			return null;
		};

		available = free + (buffers || 0) + (cached || 0);
	};

	return Math.max(0, Math.min(100, Math.round(((total - available) / total) * 100)));
};

// A dasai-mochi style face: two big eyes and a small mouth that reacts to the
// laptop's own vitals (chip temperature, battery, CPU load and RAM usage).
const MochiFace = GObject.registerClass(
	class MochiFace extends St.DrawingArea {
		_init(color, theme, animate, dev, onStatus, thresholds, printer, media, weather) {
			super._init({
				style_class: 'widget-bambu-mochi',
				x_expand: true,
				y_expand: true,
				x_align: Clutter.ActorAlign.FILL,
				y_align: Clutter.ActorAlign.FILL,
				accessible_name: _('Printer status face'),
				reactive: true,
			});

			this._color = color;
			this._theme = theme;
			this._animate = animate;
			this._dev = dev || null;
			this._onStatus = onStatus || null;
			this._thresholds = normalizeThresholds(thresholds);
			this._printer = printer || null;
			this._media = media || null;
			this._weather = weather || null;
			this._timerId = 0;
			this._idleTimerId = 0;
			this._cursorTimerId = 0;
			this._lastAdvance = 0;
			this._lastStatsRead = 0;
			this._frame = 0;
			this._visualChanged = true;
			this._idleSleeping = false;
			this._cursorLookX = 0;
			this._cursorLookY = 0;
			this._cursorTargetX = 0;
			this._cursorTargetY = 0;
			this._cursorNearby = false;
			this._notificationUntil = 0;
			this._notificationId = 0;
			this._gazeX = 0;
			this._gazeY = 0;
			this._blinkOpen = 1;
			this._temp = null;
			this._load = null;
			this._ram = null;
			this._battery = null;
			this._charging = false;
			this._batteryFull = false;
			this._mood = 'chill';
			this._active = [];
			this._nextBlink = 0;
			this._blinkUntil = 0;
			this._pokeUntil = 0;
			this._tickDelay = IDLE_TICK_MS;
			this._lookUntil = 0;
			this._smileUntil = 0;
			this._lookX = 0;
			this._lookY = 0;
			this._devIndex = -1;
			this._devSwitchAt = 0;
			this._lastPointerX = null;
			this._lastPointerY = null;
			this._lastDevStatus = null;
			this._timersRunning = false;

			this._readStats();
			this._mood = this._resolveMood(this._now());
			this._notifyStatus();

			if (animate) {
				this._scheduleBlink(this._now());
				this._lastAdvance = this._now();
				this._lastStatsRead = this._now();

				if (this._animationsOn) {
					this._scheduleTick();
					this._startIdleMonitor();
					this._startCursorTracking();
					this._startNotificationWatch();
					this._timersRunning = true;
				};
			};

			this.connect('notify::visible', () => this._syncAnimationTimers());
			this.connect('notify::mapped', () => {
				this._lastPointerX = null;
				this._lastPointerY = null;
				this._syncAnimationTimers();
			});

			this.connect('button-press-event', () => {
				this._pokeUntil = this._now() + 0.3;

				if (this._timerId) {
					GLib.source_remove(this._timerId);
					this._timerId = 0;
				};

				this.queue_repaint();
				this._scheduleTick();
				// Let the widget below start a drag in edit mode.
				return Clutter.EVENT_PROPAGATE;
			});

			this.connect('destroy', this._onDestroy.bind(this));
		};

		_now() {
			return GLib.get_monotonic_time() / 1000000;
		};

		get _animationsOn() {
			if (!this._animate) {
				return false;
			};

			try {
				return St.Settings.get().enable_animations;
			} catch (error) {
				return true;
			};
		};

		get _slowDownFactor() {
			try {
				return Math.max(0.1, St.Settings.get().slow_down_factor || 1);
			} catch (error) {
				return 1;
			};
		};

		_readStats() {
			const previous = {
				temp: this._temp,
				load: this._load,
				ram: this._ram,
				battery: this._battery,
				charging: this._charging,
				full: this._batteryFull,
			};
			const battery = readBattery();

			this._temp = readTemperature();
			this._load = readLoad();
			this._ram = readMemory();
			this._battery = battery.percentage;
			this._charging = battery.charging;
			this._batteryFull = battery.full;

			const rounded = value => value === null || value === undefined ? null : Math.round(value);

			return rounded(previous.temp) !== rounded(this._temp) ||
				previous.load !== this._load ||
				previous.ram !== this._ram ||
				previous.battery !== this._battery ||
				previous.charging !== this._charging ||
				previous.full !== this._batteryFull;
		};

		devStatus() {
			if (!this._dev) {
				return '';
			};

			const temp = this._temp === null ? '--' : `${Math.round(this._temp)}°C`;
			const battery = this._battery === null ? '--' : `${this._battery}%`;
			const load = this._load === null ? '--' : _('load %s%%').format(this._load);
			const ram = this._ram === null ? '--' : _('ram %s%%').format(this._ram);
			const combo = this._active.length
				? this._active.map(moodLabel).join('+')
				: _('Chill');

			return `${combo} · ${temp} · ${battery} · ${load} · ${ram}`;
		};

		_notifyStatus() {
			const status = this.devStatus();

			if (status === this._lastDevStatus) {
				return;
			};

			this._lastDevStatus = status;
			this._onStatus?.(status);
		};

		_conditions() {
			const active = conditionsFor({
				temp: this._temp,
				load: this._load,
				ram: this._ram,
				battery: this._battery,
				charging: this._charging,
				full: this._batteryFull,
			}, this._thresholds);
			const printMood = this._printer ? printerMood(this._printer.state) : null;

			if (printMood) {
				active.push(printMood);
			};

			// Music playing → dancing
			if (this._media?.view?.playback === 'Playing') {
				active.push('dancing');
			};

			// Weather reaction
			const sky = weatherMood(this._weather?.icon);

			if (sky) {
				active.push(sky);
			};

			return active;
		};

		_dominant(active) {
			return dominantMood(active);
		};

		_selectMood() {
			this._active = this._conditions();

			return this._dominant(this._active);
		};

		_resolveMood(now) {
			if (this._dev) {
				if (this._dev.cycle) {
					if (now >= this._devSwitchAt) {
						this._devIndex = (this._devIndex + 1) % DEV_MOODS.length;
						this._devSwitchAt = now + DEV_CYCLE_SECONDS;
					};

					this._active = [DEV_MOODS[Math.max(0, this._devIndex)]];
					return this._active[0];
				};

				if (this._dev.mood && this._dev.mood !== 'auto' && DEV_MOODS.includes(this._dev.mood)) {
					this._active = [this._dev.mood];
					return this._dev.mood;
				};
			};

			const mood = this._selectMood();
			const hour = new Date().getHours();

			if ((this._idleSleeping || hour >= 22 || hour < 6) && restingMood(mood) === 'sleepy') {
				this._active = [];
				return 'sleepy';
			};

			return mood;
		};

		_scheduleBlink(now) {
			this._nextBlink = now + 2 + Math.random() * 3.5;
		};

		_idleTick() {
			const now = this._now();

			return this._mood === 'chill' &&
				now >= this._blinkUntil &&
				now >= this._smileUntil;
		};

		_scheduleTick() {
			const now = this._now();
			const poking = now < this._pokeUntil;
			const delay = poking
				? ACTIVE_TICK_MS
				: ((this._idleTick() || this._idleSleeping)
					? IDLE_TICK_MS
					: (AMBIENT_MOODS.includes(this._mood) ? AMBIENT_TICK_MS : ACTIVE_TICK_MS));

			this._tickDelay = delay * this._slowDownFactor;

			if (!this._animationsOn) {
				return;
			};

			this._timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, Math.round(this._tickDelay), () => {
				this._timerId = 0;

				if (!this.get_parent() || !this.mapped || !this.visible) {
					this._timersRunning = false;
					return GLib.SOURCE_REMOVE;
				};

				if (!this._animationsOn) {
					this._timersRunning = false;
					return GLib.SOURCE_REMOVE;
				};

				this._advance();
				this._lastAdvance = this._now();

				if (this._visualChanged) {
					this.queue_repaint();
				};

				this._scheduleTick();
				return GLib.SOURCE_REMOVE;
			});
		};

		_syncAnimationTimers() {
			if (!this._animate) {
				return;
			};

			const running = this._animationsOn && this.visible && this.mapped && this.get_parent();

			if (running === this._timersRunning) {
				return;
			};

			this._timersRunning = running;

			if (running) {
				if (!this._timerId) {
					this._scheduleTick();
				};

				this._startIdleMonitor();
				this._startCursorTracking();
				this._startNotificationWatch();
				return;
			};

			if (this._timerId) {
				GLib.source_remove(this._timerId);
				this._timerId = 0;
			};

			if (this._cursorTimerId) {
				GLib.source_remove(this._cursorTimerId);
				this._cursorTimerId = 0;
			};
		};



		_advance() {
			const now = this._now();
			this._frame++;
			let changed = false;

			if (this._notificationUntil > 0 && now >= this._notificationUntil) {
				this._notificationUntil = 0;
				this._lookY = 0;
				changed = true;
			};

			let statsChanged = false;

			if (now - this._lastStatsRead >= 2) {
				statsChanged = this._readStats();
				this._lastStatsRead = now;
				if (statsChanged) {
					changed = true;
				};
			};

			const prevMood = this._mood;
			this._mood = this._resolveMood(now);
			if (this._mood !== prevMood) {
				changed = true;
			};

			if (statsChanged || this._mood !== prevMood) {
				this._notifyStatus();
			};

			if (this._mood === 'chill') {
				// Dasai saccades: target gaze changes every ~3s, eased
				if (!this._cursorNearby && this._notificationUntil <= now) {
					const slot = Math.floor(now / 3) % 3;
					const gtarget = slot === 0 ? -0.5 : (slot === 1 ? 0.5 : 0);
					const prevGaze = this._gazeX;
					this._gazeX += (gtarget - this._gazeX) * 0.2;
					if (Math.abs(this._gazeX - prevGaze) > 0.01) {
						changed = true;
					};
					this._lookX = this._gazeX;
				};

				// Dasai cosine blink profile: 220ms, period 3.4s, double-blink every 5th cycle
				const ph = (now * 1000) % 3400;
				let open = 1.0;
				if (ph < 220) {
					open = 0.5 - 0.5 * Math.cos(2 * Math.PI * ph / 220);
				} else if (Math.floor(now * 1000 / 3400) % 5 === 4) {
					const ph2 = ph - 300;
					if (ph2 >= 0 && ph2 < 220) {
						open = 0.5 - 0.5 * Math.cos(2 * Math.PI * ph2 / 220);
					};
				};
				if (Math.abs(open - this._blinkOpen) > 0.05) {
					changed = true;
				};
				this._blinkOpen = open;

				if (now >= this._smileUntil && Math.random() < 0.02 * (this._tickDelay / ACTIVE_TICK_MS)) {
					this._smileUntil = now + 1.2;
					changed = true;
				};
			} else {
				this._gazeX = 0;
				this._lookX = 0;
				this._blinkOpen = 1;

				if (this._blinkUntil !== 0) {
					this._blinkUntil = 0;
					changed = true;
				};

				if (!this._cursorNearby && (this._lookX !== 0 || this._lookY !== 0)) {
					this._lookX = 0;
					this._lookY = 0;
					changed = true;
				};
			};

			if (this._notificationUntil > now) {
				this._lookY = -1;
			};

			this._visualChanged = changed || (!this._idleTick() && !this._idleSleeping);
		};

		_onDestroy() {
			if (this._timerId) {
				GLib.source_remove(this._timerId);
				this._timerId = 0;
			};

			if (this._idleTimerId) {
				GLib.source_remove(this._idleTimerId);
				this._idleTimerId = 0;
			};

			if (this._cursorTimerId) {
				GLib.source_remove(this._cursorTimerId);
				this._cursorTimerId = 0;
			};

			if (this._notificationId) {
				Main.messageTray.disconnect(this._notificationId);
				this._notificationId = 0;
			};
		};

		_startIdleMonitor() {
			if (this._idleTimerId) {
				return;
			};

			this._idleTimerId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 30, () => {
				if (!this.get_parent()) {
					this._idleTimerId = 0;
					return GLib.SOURCE_REMOVE;
				};

				try {
					const bus = Gio.DBus.session;
					bus.call(
						'org.gnome.Mutter.IdleMonitor',
						'/org/gnome/Mutter/IdleMonitor/Core',
						'org.gnome.Mutter.IdleMonitor',
						'GetIdletime',
						null,
						null,
						Gio.DBusCallFlags.NONE,
						-1,
						null,
						(connection, result) => {
							try {
								const reply = connection.call_finish(result);
								const [idletime] = reply.deep_unpack();
								this._idleSleeping = idletime >= 300000;
							} catch (error) {
								// ignore
							};
						}
					);
				} catch (error) {
					// ignore
				};

				return GLib.SOURCE_CONTINUE;
			});
		};

		_startCursorTracking() {
			if (this._cursorTimerId) {
				return;
			};

			this._cursorTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 100, () => {
				if (!this.get_parent() || !this.mapped || !this.visible) {
					this._cursorTimerId = 0;
					this._timersRunning = false;
					return GLib.SOURCE_REMOVE;
				};

				if (!this._animationsOn) {
					return GLib.SOURCE_CONTINUE;
				};

				try {
					const [px, py] = global.get_pointer();

					if (px !== this._lastPointerX || py !== this._lastPointerY) {
						this._lastPointerX = px;
						this._lastPointerY = py;

						const [wx, wy] = this.get_transformed_position();
						const [ww, wh] = this.get_transformed_size();
						const cx = wx + ww / 2;
						const cy = wy + wh / 2;
						const dx = (px - cx) / (ww || 1);
						const dy = (py - cy) / (wh || 1);

						if (Math.hypot(dx, dy) >= 3) {
							if (this._cursorNearby) {
								this._cursorNearby = false;
								if (this._mood === 'chill') {
									this._lookX = this._gazeX;
									this._lookY = 0;
									this.queue_repaint();
								};
							};
						} else {
							this._cursorNearby = true;
							this._cursorTargetX = Math.max(-1, Math.min(1, dx * 2));
							this._cursorTargetY = Math.max(-1, Math.min(1, dy * 2));
						};
					};

					if (!this._cursorNearby) {
						return GLib.SOURCE_CONTINUE;
					};

					// Lerp toward the last pointer target even after the cursor stops
					// moving, but only repaint while the eased look is still changing.
					this._cursorLookX += (this._cursorTargetX - this._cursorLookX) * 0.15;
					this._cursorLookY += (this._cursorTargetY - this._cursorLookY) * 0.15;

					if (Math.abs(this._lookX - this._cursorLookX) > 0.01 ||
						Math.abs(this._lookY - this._cursorLookY) > 0.01) {
						this._lookX = this._cursorLookX;
						this._lookY = this._cursorLookY;
						this.queue_repaint();
					};
				} catch (error) {
					// ignore
				};

				return GLib.SOURCE_CONTINUE;
			});
		};

		_startNotificationWatch() {
			if (this._notificationId) {
				return;
			};

			this._notificationId = Main.messageTray.connect('queue-changed', () => {
				// Also emitted when a notification leaves the queue.
				if (Main.messageTray.queueCount === 0) {
					return;
				};

				this._notificationUntil = this._now() + 2;
				this._lookY = -1;
				this.queue_repaint();
			});
		};

		_eye(cr, cx, cy, eyeW, eyeH, mode, rgb, ink, now) {
			const w = eyeW * 2;
			const h = eyeH;
			const hw = w / 2;
			const hh = h / 2;
			const r = Math.max(2, Math.min(w, h) * 0.28);

			// Determine lidTop, tilt, lidBot based on mode + blink
			let lidTop = 0;
			let tilt = 0;
			let lidBot = 0;

			if (mode === 'closed') {
				cr.newPath();
				cr.setLineWidth(Math.max(2, h * 0.09));
				cr.setLineCap(1);
				cr.moveTo(cx - hw * 0.75, cy);
				cr.lineTo(cx + hw * 0.75, cy);
				cr.setSourceRGBA(...rgb, 1);
				cr.stroke();
				return;
			} else if (mode === 'happy') {
				lidBot = 0.45;
			} else if (mode === 'star') {
				// star eyes: draw star instead
				const sr = Math.min(w, h) * 0.45;
				cr.newPath();
				for (let i = 0; i < 5; i++) {
					const angle = (i * 4 * Math.PI) / 5 - Math.PI / 2;
					const x = cx + Math.cos(angle) * sr;
					const y = cy + Math.sin(angle) * sr;
					if (i === 0) cr.moveTo(x, y);
					else cr.lineTo(x, y);
				};
				cr.closePath();
				cr.setSourceRGBA(...rgb, 1);
				cr.fill();
				return;
			} else if (mode === 'strain') {
				lidTop = 0.35;
				lidBot = 0;
			} else if (mode === 'dizzy') {
				tilt = Math.sin(now * 6) * 3;
				lidTop = 0.1;
			};

			// Apply cosine blink profile: _blinkOpen 0..1
			if (this._blinkOpen < 1) {
				lidTop = Math.max(lidTop, 1 - this._blinkOpen);
			};

			// Rounded-rect body
			cr.newPath();
			cr.moveTo(cx - hw + r, cy - hh);
			cr.lineTo(cx + hw - r, cy - hh);
			cr.arc(cx + hw - r, cy - hh + r, r, -Math.PI / 2, 0);
			cr.lineTo(cx + hw, cy + hh - r);
			cr.arc(cx + hw - r, cy + hh - r, r, 0, Math.PI / 2);
			cr.lineTo(cx - hw + r, cy + hh);
			cr.arc(cx - hw + r, cy + hh - r, r, Math.PI / 2, Math.PI);
			cr.lineTo(cx - hw, cy - hh + r);
			cr.arc(cx - hw + r, cy - hh + r, r, Math.PI, -Math.PI / 2);
			cr.closePath();
			cr.setSourceRGBA(...rgb, 1);
			cr.fill();

			// lidTop: cut from top
			if (lidTop > 0.01) {
				const cut = Math.round(h * lidTop) + 1;
				cr.save();
				cr.rectangle(cx - hw - 1, cy - hh - 1, w + 2, cut);
				cr.clip();
				cr.setOperator(0); // CAIRO_OPERATOR_CLEAR
				cr.paint();
				cr.setOperator(2); // CAIRO_OPERATOR_OVER
				cr.restore();
			};

			// tilt: brow
			if (tilt > 0.5 || tilt < -0.5) {
				const t = Math.abs(tilt);
				const inner = tilt > 0;
				const xi = (inner ? 1 : -1) * (hw + 1) + cx;
				cr.save();
				cr.newPath();
				cr.moveTo(cx - hw - 1, cy - hh - 1);
				cr.lineTo(cx + hw + 1, cy - hh - 1);
				cr.lineTo(xi, cy - hh + t);
				cr.closePath();
				cr.setOperator(0);
				cr.fill();
				cr.setOperator(2);
				cr.restore();
			};

			// lidBot: bottom crescent (smile)
			if (lidBot > 0.01) {
				const R = Math.round(w * 0.75);
				const yb = cy + hh - Math.round(h * lidBot);
				cr.save();
				cr.arc(cx, yb + R, R, 0, Math.PI * 2);
				cr.setOperator(0);
				cr.fill();
				cr.setOperator(2);
				cr.restore();
			};

		};

		_mouth(cr, cx, cy, radius, mode, rgb) {
			cr.setLineCap(1);

			if (mode === 'open') {
				cr.newPath();
				cr.arc(cx, cy, radius * 0.8, 0, Math.PI * 2);
				cr.setSourceRGBA(...rgb, 1);
				cr.fill();
				return;
			};

			if (mode === 'smile') {
				cr.newPath();
				cr.setLineWidth(Math.max(2, radius * 0.5));
				cr.arc(cx, cy - radius * 0.3, radius, Math.PI * 0.2, Math.PI * 0.8);
				cr.setSourceRGBA(...rgb, 1);
				cr.stroke();
				return;
			};

			if (mode === 'wave') {
				cr.newPath();
				cr.setLineWidth(Math.max(2, radius * 0.45));
				cr.moveTo(cx - radius, cy);
				cr.curveTo(cx - radius * 0.4, cy - radius, cx + radius * 0.4, cy + radius, cx + radius, cy);
				cr.setSourceRGBA(...rgb, 1);
				cr.stroke();
				return;
			};

			cr.newPath();
			cr.setLineWidth(Math.max(2, radius * 0.5));
			cr.moveTo(cx - radius, cy);
			cr.lineTo(cx + radius, cy);
			cr.setSourceRGBA(...rgb, 1);
			cr.stroke();
		};

		_sweat(cr, w, h, now, rgb) {
			for (let i = 0; i < 2; i++) {
				const phase = (now * 0.7 + i * 0.5) % 1;
				const alpha = Math.sin(phase * Math.PI) * 0.85;
				const dropX = (i === 0 ? 0.18 : 0.82) * w;
				const dropY = (0.34 + phase * 0.3) * h;
				const dropR = 0.035 * h;

				cr.newPath();
				cr.arc(dropX, dropY, dropR, 0, Math.PI * 2);
				cr.setSourceRGBA(...rgb, alpha);
				cr.fill();

				cr.newPath();
				cr.moveTo(dropX - dropR * 0.7, dropY - dropR * 0.3);
				cr.lineTo(dropX, dropY - dropR * 2.1);
				cr.lineTo(dropX + dropR * 0.7, dropY - dropR * 0.3);
				cr.closePath();
				cr.setSourceRGBA(...rgb, alpha);
				cr.fill();
			};
		};

		_steam(cr, w, h, now, rgb) {
			cr.setLineCap(1);
			cr.setLineWidth(Math.max(2, 0.015 * h));

			for (let i = 0; i < 2; i++) {
				const x = (i === 0 ? 0.32 : 0.68) * w;
				const alpha = Math.max(0, 0.35 + 0.25 * Math.sin(now * 4 + i));

				cr.newPath();
				cr.moveTo(x, 0.16 * h);
				cr.curveTo(x - 0.05 * h, 0.1 * h, x + 0.05 * h, 0.06 * h, x, 0.0);
				cr.setSourceRGBA(...rgb, alpha);
				cr.stroke();
			};
		};

		_sparkle(cr, x, y, r, alpha, rgb) {
			cr.newPath();
			cr.moveTo(x, y - r);
			cr.lineTo(x + r * 0.25, y - r * 0.25);
			cr.lineTo(x + r, y);
			cr.lineTo(x + r * 0.25, y + r * 0.25);
			cr.lineTo(x, y + r);
			cr.lineTo(x - r * 0.25, y + r * 0.25);
			cr.lineTo(x - r, y);
			cr.lineTo(x - r * 0.25, y - r * 0.25);
			cr.closePath();
			cr.setSourceRGBA(...rgb, alpha);
			cr.fill();
		};

		_zzz(cr, w, h, now, rgb) {
			cr.setLineCap(1);

			for (let i = 0; i < 3; i++) {
				const phase = (now * 0.35 + i / 3) % 1;
				const alpha = Math.min(1, Math.max(0, Math.sin(phase * Math.PI) * 1.5));
				const x = (0.64 + phase * 0.18) * w;
				const y = (0.34 - phase * 0.3) * h;
				const s = (0.045 + phase * 0.035) * h;

				cr.newPath();
				cr.moveTo(x, y);
				cr.lineTo(x + s, y);
				cr.lineTo(x, y + s);
				cr.lineTo(x + s, y + s);
				cr.setLineWidth(Math.max(1.5, 0.012 * h));
				cr.setSourceRGBA(...rgb, alpha);
				cr.stroke();
			};
		};

		_dizzy(cr, w, h, now, rgb) {
			const cx = 0.5 * w;
			const cy = 0.2 * h;

			for (let i = 0; i < 3; i++) {
				const angle = now * 3 + i * (Math.PI * 2 / 3);
				const x = cx + Math.cos(angle) * 0.13 * w;
				const y = cy + Math.sin(angle) * 0.05 * h;

				this._sparkle(cr, x, y, 0.035 * h, 0.9, rgb);
			};
		};

		_loader(cr, w, h, now, rgb) {
			const cx = 0.5 * w;
			const cy = 0.17 * h;
			const radius = Math.min(0.11 * h, 0.16 * w);

			cr.setLineCap(1);
			cr.setLineWidth(Math.max(2, 0.022 * h));

			cr.newPath();
			cr.arc(cx, cy, radius, 0, Math.PI * 2);
			cr.setSourceRGBA(...rgb, 0.18);
			cr.stroke();

			const start = now * 3.2;

			cr.newPath();
			cr.arc(cx, cy, radius, start, start + Math.PI * 0.75);
			cr.setSourceRGBA(...rgb, 0.9);
			cr.stroke();
		};

		_puffs(cr, w, h, now, rgb) {
			for (let i = 0; i < 2; i++) {
				const dir = i === 0 ? -1 : 1;

				for (let j = 0; j < 2; j++) {
					const phase = (now * 0.55 + j * 0.5 + i * 0.25) % 1;
					const alpha = Math.sin(phase * Math.PI) * 0.6;
					const px = (i === 0 ? 0.14 : 0.86) * w + dir * phase * 0.08 * w;
					const py = (0.58 - phase * 0.3) * h;
					const pr = (0.03 + phase * 0.03) * h;

					for (const [dx, dy, s] of [[-0.8, 0, 0.7], [0, 0, 1], [0.8, 0, 0.7]]) {
						cr.newPath();
						cr.arc(px + dx * pr, py + dy * pr, pr * s, 0, Math.PI * 2);
						cr.setSourceRGBA(...rgb, alpha);
						cr.fill();
					};
				};
			};
		};

		_fan(cr, w, h, now, rgb) {
			const cx = 0.14 * w;
			const cy = 0.16 * h;
			const radius = Math.min(0.1 * h, 0.13 * w);

			cr.save();
			cr.translate(cx, cy);
			cr.rotate(now * 5);

			for (let i = 0; i < 3; i++) {
				cr.save();
				cr.rotate((i * 2 * Math.PI) / 3);
				cr.newPath();
				cr.moveTo(0, 0);
				cr.curveTo(radius * 0.4, -radius * 0.22, radius * 0.9, -radius * 0.26, radius, 0);
				cr.curveTo(radius * 0.9, radius * 0.26, radius * 0.4, radius * 0.22, 0, 0);
				cr.closePath();
				cr.setSourceRGBA(...rgb, 0.7);
				cr.fill();
				cr.restore();
			};

			cr.newPath();
			cr.arc(0, 0, radius * 0.16, 0, Math.PI * 2);
			cr.setSourceRGBA(...rgb, 0.95);
			cr.fill();
			cr.restore();
		};

		_ekg(cr, w, h, now, rgb) {
			const baseY = 0.92 * h;
			const amp = 0.1 * h;
			const steps = 72;
			const sample = p => {
				if (p < 0.08) {
					return Math.sin((p / 0.08) * Math.PI) * 0.35;
				};

				if (p < 0.16) {
					return 0;
				};

				if (p < 0.20) {
					return -((p - 0.16) / 0.04) * 0.25;
				};

				if (p < 0.24) {
					return -0.25 + ((p - 0.20) / 0.04) * 1.45;
				};

				if (p < 0.28) {
					return 1.2 - ((p - 0.24) / 0.04) * 1.7;
				};

				if (p < 0.34) {
					return -0.5 + ((p - 0.28) / 0.06) * 0.5;
				};

				if (p < 0.5) {
					return Math.sin(((p - 0.34) / 0.16) * Math.PI) * 0.4;
				};

				return 0;
			};

			cr.setLineCap(1);
			cr.setLineJoin(1);
			cr.setLineWidth(Math.max(1.4, 0.011 * h));
			cr.newPath();

			for (let i = 0; i <= steps; i++) {
				const x = (i / steps) * w;
				const y = baseY - sample((now * 0.5 + i / steps) % 1) * amp;

				if (i === 0) {
					cr.moveTo(x, y);
				} else {
					cr.lineTo(x, y);
				};
			};

			cr.setSourceRGBA(...rgb, 0.7);
			cr.stroke();
		};

		_alarm(cr, w, h, now, rgb) {
			const cx = 0.5 * w;
			const cy = 0.5 * h;
			const base = Math.min(w, h);

			cr.setLineCap(1);

			for (let i = 0; i < 2; i++) {
				const phase = (now * 1.1 + i * 0.5) % 1;
				const alpha = (1 - phase) * 0.45;

				cr.newPath();
				cr.arc(cx, cy, base * (0.4 + phase * 0.22), 0, Math.PI * 2);
				cr.setLineWidth(Math.max(2, 0.012 * base));
				cr.setSourceRGBA(...rgb, alpha);
				cr.stroke();
			};

			const ax = 0.85 * w;
			const ay = 0.16 * h;
			const s = Math.min(0.1 * h, 0.13 * w);
			const pulse = 0.5 + 0.5 * Math.sin(now * 6);

			cr.setSourceRGBA(...rgb, 0.55 + 0.45 * pulse);
			cr.newPath();
			roundedRect(cr, ax - s * 0.12, ay - s * 0.5, s * 0.24, s * 0.62, s * 0.12);
			cr.fill();
			cr.newPath();
			cr.arc(ax, ay + s * 0.42, s * 0.15, 0, Math.PI * 2);
			cr.fill();
		};

		_applyFaceTransforms(cr, w, h, now, active, stress, bob) {
			cr.save();
			cr.translate(0, bob);

			if (now < this._pokeUntil && this._animationsOn) {
				const pokeProgress = 1 - (this._pokeUntil - now) / 0.3;
				const squash = 1 - 0.15 * Math.sin(pokeProgress * Math.PI);
				const stretch = 1 + 0.1 * Math.sin(pokeProgress * Math.PI);

				cr.translate(0.5 * w, 0.5 * h);
				cr.scale(stretch, squash);
				cr.translate(-0.5 * w, -0.5 * h);
			};

			if (active.includes('overload') && this._animationsOn) {
				const pulse = 1 + Math.sin(now * 3.2) * 0.035;

				cr.translate(0.5 * w, 0.5 * h);
				cr.scale(pulse, pulse);
				cr.translate(-0.5 * w, -0.5 * h);
			};

			if (this._animationsOn && (stress >= 2 || active.includes('error'))) {
				const amp = Math.min(0.018, Math.max(stress - 1, 1) * 0.006) * w;

				cr.translate(Math.sin(now * 42) * amp, Math.cos(now * 37) * amp * 0.6);
			};
		};

		_drawEffects(cr, w, h, now, active, rgb, critical) {
			if (active.includes('hot')) {
				this._steam(cr, w, h, now, rgb);
			};

			if (active.includes('charging') && this._animationsOn) {
				// Lightning bolt
				const boltAlpha = 0.7 + 0.3 * Math.sin(now * 6);
				const bx = 0.5 * w;
				const by = 0.12 * h;
				const bs = 0.06 * h;

				cr.newPath();
				cr.moveTo(bx - bs * 0.3, by);
				cr.lineTo(bx + bs * 0.1, by + bs * 0.5);
				cr.lineTo(bx - bs * 0.1, by + bs * 0.5);
				cr.lineTo(bx + bs * 0.3, by + bs);
				cr.setLineWidth(Math.max(1.5, 0.012 * h));
				cr.setLineCap(1);
				cr.setSourceRGBA(...hexToRgb('#ffd700'), boltAlpha);
				cr.stroke();

				for (let i = 0; i < 3; i++) {
					const phase = (now * 0.6 + i / 3) % 1;
					const alpha = Math.sin(phase * Math.PI);
					const sx = (0.2 + i * 0.3) * w;
					const sy = (0.18 + (i % 2) * 0.12) * h;

					this._sparkle(cr, sx, sy, 0.05 * h, Math.max(0, alpha), rgb);
				};
			};

			if (active.includes('full') && this._animationsOn) {
				// Content sparkles (green, gentle)
				for (let i = 0; i < 3; i++) {
					const phase = (now * 0.4 + i / 3) % 1;
					const alpha = Math.sin(phase * Math.PI) * 0.7;
					const sx = (0.25 + i * 0.25) * w;
					const sy = (0.15 + (i % 2) * 0.1) * h;

					this._sparkle(cr, sx, sy, 0.04 * h, Math.max(0, alpha), hexToRgb('#4caf50'));
				};
			};

			if (active.includes('overload') && this._animationsOn) {
				this._loader(cr, w, h, now, rgb);
			};

			if (active.includes('hot') && this._animationsOn) {
				this._fan(cr, w, h, now, rgb);
			};

			if (active.includes('busy') && this._animationsOn) {
				this._ekg(cr, w, h, now, rgb);
			};

			if (active.includes('done') && this._animationsOn) {
				for (let i = 0; i < 4; i++) {
					const phase = (now * 0.5 + i / 4) % 1;
					const alpha = Math.sin(phase * Math.PI);
					const sx = (0.15 + (i % 2) * 0.7) * w;
					const sy = (0.16 + (i > 1 ? 0.28 : 0)) * h;

					this._sparkle(cr, sx, sy, 0.055 * h, Math.max(0, alpha), rgb);
				};
			};

			if (active.includes('dancing') && this._animationsOn) {
				// Floating music notes
				for (let i = 0; i < 3; i++) {
					const phase = (now * 0.8 + i / 3) % 1;
					const alpha = Math.sin(phase * Math.PI) * 0.8;
					const nx = (0.2 + i * 0.3) * w;
					const ny = (0.12 - phase * 0.25) * h;

					cr.newPath();
					cr.arc(nx, ny, 0.025 * h, 0, Math.PI * 2);
					cr.setSourceRGBA(...hexToRgb('#9c27b0'), Math.max(0, alpha));
					cr.fill();

					// Note stem
					cr.newPath();
					cr.setLineWidth(Math.max(1, 0.008 * h));
					cr.moveTo(nx + 0.025 * h, ny);
					cr.lineTo(nx + 0.025 * h, ny - 0.06 * h);
					cr.setSourceRGBA(...hexToRgb('#9c27b0'), Math.max(0, alpha));
					cr.stroke();
				};
			};

			if (active.includes('rainy') && this._animationsOn) {
				// Raindrops
				for (let i = 0; i < 5; i++) {
					const phase = (now * 1.2 + i * 0.2) % 1;
					const alpha = Math.sin(phase * Math.PI) * 0.6;
					const rx = (0.1 + i * 0.2) * w;
					const ry = (0.1 + phase * 0.7) * h;

					cr.newPath();
					cr.setLineWidth(Math.max(1, 0.006 * h));
					cr.moveTo(rx, ry);
					cr.lineTo(rx - 0.01 * w, ry + 0.04 * h);
					cr.setSourceRGBA(...hexToRgb('#42a5f5'), Math.max(0, alpha));
					cr.stroke();
				};

				// Umbrella
				const ux = 0.5 * w;
				const uy = 0.08 * h;
				const ur = 0.12 * h;

				cr.newPath();
				cr.arc(ux, uy + ur * 0.3, ur, Math.PI, Math.PI * 2);
				cr.setSourceRGBA(...hexToRgb('#42a5f5'), 0.8);
				cr.fill();
			};

			if (active.includes('sunny') && this._animationsOn) {
				// Sun rays
				const sx = 0.85 * w;
				const sy = 0.12 * h;
				const sr = 0.05 * h;

				cr.newPath();
				cr.arc(sx, sy, sr, 0, Math.PI * 2);
				cr.setSourceRGBA(...hexToRgb('#ffeb3b'), 0.9);
				cr.fill();

				for (let i = 0; i < 8; i++) {
					const angle = (i / 8) * Math.PI * 2 + now * 0.5;
					const inner = sr * 1.3;
					const outer = sr * 2;

					cr.newPath();
					cr.moveTo(sx + Math.cos(angle) * inner, sy + Math.sin(angle) * inner);
					cr.lineTo(sx + Math.cos(angle) * outer, sy + Math.sin(angle) * outer);
					cr.setLineWidth(Math.max(1, 0.006 * h));
					cr.setSourceRGBA(...hexToRgb('#ffeb3b'), 0.6);
					cr.stroke();
				};
			};

			if ((critical || active.includes('error')) && this._animationsOn) {
				this._alarm(cr, w, h, now, rgb);
			};
		};

		_drawOverlays(cr, w, h, now, active, rgb) {
			if (active.includes('hot') || active.includes('paused')) {
				this._sweat(cr, w, h, now, hexToRgb('#7ec8ff'));
			};

			if (active.includes('sleepy') && this._animationsOn) {
				this._zzz(cr, w, h, now, rgb);
			};

			if ((active.includes('busy') || active.includes('error')) && this._animationsOn) {
				this._dizzy(cr, w, h, now, rgb);
			};

			if (active.includes('overload') && this._animationsOn) {
				this._puffs(cr, w, h, now, rgb);
			};
		};

		_resolveEyeMode(mood) {
			if (mood === 'sleepy') return 'closed';
			if (this._blinkOpen < 0.3) return 'closed';
			if (mood === 'charging' || mood === 'full' || mood === 'dancing' || mood === 'sunny') return 'happy';
			if (mood === 'done') return 'star';
			if (mood === 'busy' || mood === 'error' || mood === 'rainy') return 'dizzy';
			if (mood === 'overload' || mood === 'paused') return 'strain';
			return 'open';
		};

		_resolveMouthMode(mood, now) {
			if (mood === 'hot') return 'open';
			if (mood === 'sleepy' || mood === 'paused') return 'wave';
			if (mood === 'charging' || mood === 'printing' || mood === 'done' || mood === 'full' || mood === 'dancing' || mood === 'sunny') return 'smile';
			if (mood === 'busy' || mood === 'overload' || mood === 'error' || mood === 'rainy') return 'open';
			return now < this._smileUntil ? 'smile' : 'flat';
		};

		vfunc_repaint() {
			const cr = this.get_context();
			const [width, height] = this.get_surface_size();

			if (width <= 0 || height <= 0) {
				cr.$dispose();
				return;
			};

			const now = this._now();
			const w = width;
			const h = height;
			const mood = this._mood;
			const active = this._active.length ? this._active : [mood];
			const stress = active.filter(item => item !== 'charging' && !PRINT_MOODS.includes(item)).length;
			const critical = stress >= CRITICAL_STRESS;
			let baseColor = this._color;

			if (active.includes('hot')) {
				baseColor = HOT_COLOR;
			};

			if (active.includes('done')) {
				baseColor = DONE_COLOR;
			};

			if (active.includes('paused')) {
				baseColor = PAUSED_COLOR;
			};

			if (critical || active.includes('error')) {
				baseColor = CRITICAL_COLOR;
			};

			const rgb = hexToRgb(baseColor);
			const catchInk = contrastInk(baseColor, this._theme?.text);
			let bob = 0;

			if (this._animationsOn) {
				// Gentle breathing bob, always present (EMO/Cozmo style)
				bob += Math.sin(now * 1.6) * 0.003 * h;
			};

			if (this._animationsOn && active.includes('sleepy')) {
				bob += Math.sin(now * 2) * 0.02 * h;
			} else if (this._animationsOn && active.includes('printing')) {
				bob += Math.sin(now * 3) * 0.008 * h;
			} else if (this._animationsOn && active.includes('dancing')) {
				bob += Math.sin(now * 4) * 0.015 * h;
			};

			this._applyFaceTransforms(cr, w, h, now, active, stress, bob);

			const eyeH = Math.min(0.42 * h, 0.32 * w);
			const eyeW = eyeH * 0.5;
			const eyeY = 0.45 * h + this._lookY * eyeH * 0.07 - (active.includes('hot') ? 0.02 * h : 0);
			const leftX = 0.32 * w + this._lookX * eyeW * 0.22;
			const rightX = 0.68 * w + this._lookX * eyeW * 0.22;
			const mouthR = Math.min(0.09 * h, 0.11 * w);
			const mouthY = 0.75 * h;

			this._drawEffects(cr, w, h, now, active, rgb, critical);

			const eyeMode = this._resolveEyeMode(mood);
			this._eye(cr, leftX, eyeY, eyeW, eyeH, eyeMode, rgb, catchInk, now);
			this._eye(cr, rightX, eyeY, eyeW, eyeH, eyeMode, rgb, catchInk, now);

			const mouthMode = this._resolveMouthMode(mood, now);
			this._mouth(cr, 0.5 * w, mouthY, mouthR, mouthMode, rgb);

			this._drawOverlays(cr, w, h, now, active, rgb);

			cr.restore();
			cr.$dispose();
		};
	});

export function style(theme) {
	return `color: ${theme.text};`;
};

function addCenteredHint(body, createLabel, theme, text) {
	body.add_child(new St.Widget({y_expand: true}));
	const hint = createLabel(text, 'widget-bambu-hint', `color: ${theme.muted};`);
	hint.x_align = Clutter.ActorAlign.CENTER;
	hint.clutter_text.set_line_wrap(true);
	body.add_child(hint);
	body.add_child(new St.Widget({y_expand: true}));
};

function buildOfflineScene({body, createLabel, theme, animate, color, caption, dev, thresholds, printer, media, weather}) {
	let statusLabel = null;
	let captionLabel = null;
	const face = new MochiFace(color, theme, animate, dev, text => {
		if (statusLabel) {
			statusLabel.text = text;
		};
	}, thresholds, printer, media, weather);

	body.add_child(face);

	if (caption) {
		captionLabel = createLabel(caption, 'widget-bambu-mochi-caption', `color: ${theme.muted};`);
		captionLabel.x_align = Clutter.ActorAlign.CENTER;
		captionLabel.clutter_text.set_line_wrap(true);
		body.add_child(captionLabel);
	};

	if (dev) {
		statusLabel = createLabel('', 'widget-bambu-dev-status', `color: ${theme.muted};`);
		statusLabel.x_align = Clutter.ActorAlign.CENTER;
		statusLabel.clutter_text.set_line_wrap(true);
		body.add_child(statusLabel);
		statusLabel.text = face.devStatus();
	};

	return {face, captionLabel};
};

function buildRing(progress, color, theme, size, createLabel) {
	const wrap = new St.Widget({
		style_class: 'widget-bambu-ring-wrap',
		style: `width: ${size}px; height: ${size}px;`,
		y_align: Clutter.ActorAlign.CENTER,
	});
	const ring = new ProgressRing(progress, color, theme);

	ring.set_size(size, size);
	wrap.add_child(ring);

	const overlay = new St.BoxLayout({
		orientation: Clutter.Orientation.VERTICAL,
		style_class: 'widget-bambu-ring-overlay',
	});

	overlay.set_size(size, size);
	overlay.set_position(0, 0);
	overlay.add_child(new St.Widget({y_expand: true}));

	const percentText = progress === null ? '--' : `${Math.round(progress)}%`;
	const percent = createLabel(percentText, 'widget-bambu-ring-value', `font-size: ${Math.round(size * 0.3)}px; color: ${theme.text};`);

	percent.x_align = Clutter.ActorAlign.CENTER;
	percent.clutter_text.set_line_wrap(false);
	overlay.add_child(percent);
	overlay.add_child(new St.Widget({y_expand: true}));
	wrap.add_child(overlay);

	return wrap;
};

function buildMetaRow(createLabel, theme, iconName, text) {
	const row = new St.BoxLayout({
		style_class: 'widget-bambu-meta-row',
		x_align: Clutter.ActorAlign.START,
	});
	const icon = new St.Icon({
		icon_name: iconName,
		style_class: 'widget-bambu-meta-icon',
		style: `color: ${theme.muted};`,
		y_align: Clutter.ActorAlign.CENTER,
	});
	const label = createLabel(text, 'widget-bambu-meta-text', `color: ${theme.muted};`);

	label.x_expand = false;
	label.clutter_text.set_line_wrap(false);
	row.add_child(icon);
	row.add_child(label);

	return row;
};

function buildAmsRow(createLabel, theme, filament) {
	const slots = filament?.ams ?? [];

	if (slots.length === 0) {
		return null;
	};

	const row = new St.BoxLayout({
		style_class: 'widget-bambu-ams',
		x_align: Clutter.ActorAlign.START,
	});

	for (const slot of slots) {
		const dot = new St.Widget({
			style_class: slot.active ? 'widget-bambu-ams-dot widget-bambu-ams-dot-active' : 'widget-bambu-ams-dot',
			style: `background-color: ${normalizeColor(slot.color)};`,
			y_align: Clutter.ActorAlign.CENTER,
		});

		dot.set_size(slot.active ? 18 : 14, slot.active ? 18 : 14);
		row.add_child(dot);
	};

	const active = slots.find(slot => slot.active) ?? slots[0];
	const text = active?.type ? _('AMS · %s').format(active.type) : _('AMS');
	const label = createLabel(text, 'widget-bambu-ams-text', `color: ${theme.muted};`);

	label.x_expand = false;
	label.clutter_text.set_line_wrap(false);
	row.add_child(label);

	return row;
};

// Narrower widgets show the ring with a two-line summary instead of the details.
const JOB_DETAILS_MIN_WIDTH = 340;

function buildJobView({body, widget, createLabel, theme, sizeForWidget, status}) {
	const [width, height] = sizeForWidget(widget);
	const job = status.job ?? {};
	const temps = status.temperatures ?? {};
	const printer = status.printer ?? {};
	const progress = clampProgress(job.progress);
	const state = String(job.state || 'IDLE').toUpperCase();
	const color = (theme.dark ? DARK_STATE_COLORS : STATE_COLORS)[state] ?? theme.accent;
	const fileName = job.file || job.subtask || _('No active print');
	const remaining = formatRemaining(job.remaining_min);

	if (width < JOB_DETAILS_MIN_WIDTH) {
		const size = Math.round(Math.max(80, Math.min(height - 92, width - 60)));
		const summary = [stateLabel(state) || state, remaining].filter(Boolean).join(' · ');
		const ring = buildRing(progress, color, theme, size, createLabel);

		ring.x_align = Clutter.ActorAlign.CENTER;
		body.add_child(new St.Widget({y_expand: true}));
		body.add_child(ring);

		for (const [text, styleClass, labelColor] of [
			[fileName, 'widget-bambu-name', theme.text],
			[summary, 'widget-bambu-meta-text', theme.muted],
		]) {
			const line = createLabel(text, styleClass, `color: ${labelColor};`);

			line.x_align = Clutter.ActorAlign.CENTER;
			line.clutter_text.set_line_wrap(false);
			body.add_child(line);
		};

		body.add_child(new St.Widget({y_expand: true}));
		return;
	};

	const ringSize = Math.round(Math.min(Math.max(96, height - 96), Math.max(96, width * 0.44)));

	const mainRow = new St.BoxLayout({
		style_class: 'widget-bambu-main',
		x_expand: true,
		y_expand: true,
	});

	mainRow.add_child(buildRing(progress, color, theme, ringSize, createLabel));

	const info = new St.BoxLayout({
		orientation: Clutter.Orientation.VERTICAL,
		style_class: 'widget-bambu-info',
		x_expand: true,
		y_expand: true,
	});
	const header = new St.BoxLayout({
		style_class: 'widget-bambu-header',
		x_expand: true,
	});

	const name = createLabel(printer.name || printer.model || _('Bambu Lab'), 'widget-bambu-name', `color: ${theme.muted};`);

	name.clutter_text.set_line_wrap(false);
	header.add_child(name);

	const badge = createLabel(stateLabel(state) || state, 'widget-bambu-badge', `color: ${color ?? theme.muted};`);

	badge.x_expand = false;
	badge.clutter_text.set_line_wrap(false);
	header.add_child(badge);
	info.add_child(header);

	const file = createLabel(fileName, 'widget-bambu-file', `color: ${theme.text};`);

	file.clutter_text.set_line_wrap(false);
	info.add_child(file);

	if (remaining) {
		info.add_child(buildMetaRow(createLabel, theme, 'alarm-symbolic', remaining));
	};

	if (Number.isFinite(job.layer) && Number.isFinite(job.total_layers)) {
		info.add_child(buildMetaRow(createLabel, theme, 'view-grid-symbolic', _('Layer %s / %s').format(job.layer, job.total_layers)));
	};

	info.add_child(new St.Widget({y_expand: true}));
	info.add_child(buildMetaRow(createLabel, theme, 'emblem-system-symbolic', _('Nozzle %s · Bed %s').format(temperature(temps.nozzle), temperature(temps.bed))));

	const amsRow = buildAmsRow(createLabel, theme, status.filament);

	if (amsRow) {
		info.add_child(amsRow);
	};

	mainRow.add_child(info);
	body.add_child(mainRow);
};

function faceCaption(bambu, custom) {
	if (bambu?.status?.connected !== true) {
		return custom;
	};

	const job = bambu.status.job ?? {};
	const state = String(job.state || 'IDLE').toUpperCase();
	const printLabel = stateLabel(state) || _('Printing');
	const progress = clampProgress(job.progress);

	return progress === null ? printLabel : _('%s · %s%%').format(printLabel, Math.round(progress));
};

function sceneKind(bambu, settings) {
	const fun = settings?.get_boolean('bambu-offline-fun') ?? false;
	const always = settings?.get_boolean('bambu-offline-always') ?? false;
	const faceOnline = settings?.get_boolean('bambu-face-online') ?? false;

	if (!bambu) {
		return 'hint';
	};

	if (always && fun) {
		return 'face';
	};

	if (bambu.state === 'error') {
		return fun ? 'face' : 'hint';
	};

	if (bambu.state === 'unavailable' || bambu.state === 'idle') {
		return 'hint';
	};

	if (!bambu.status) {
		return 'hint';
	};

	if (bambu.status.connected !== true) {
		return fun ? 'face' : 'hint';
	};

	return (fun && faceOnline) ? 'face' : 'job';
};

function hintText(bambu) {
	if (!bambu) {
		return _('Bambu Lab is unavailable');
	};

	if (bambu.state === 'unavailable') {
		return _('Configure the Bambu bridge endpoint and token in Settings');
	};

	if (bambu.state === 'error') {
		return bambu.error || _('Bambu bridge unreachable');
	};

	if (bambu.state === 'idle') {
		return bambu.error || _('Connecting to the Bambu bridge…');
	};

	if (!bambu.status) {
		return _('Waiting for the Bambu bridge…');
	};

	return _('Printer offline');
};

function faceToken(settings, animate) {
	return JSON.stringify({
		color: settings.get_string('bambu-offline-color'),
		caption: settings.get_string('bambu-offline-caption'),
		dev: settings.get_boolean('dev-mode'),
		mood: settings.get_string('bambu-dev-mood'),
		cycle: settings.get_boolean('bambu-dev-cycle'),
		hot: settings.get_int('bambu-hot-temp'),
		battery: settings.get_int('bambu-low-battery'),
		load: settings.get_int('bambu-high-load'),
		ram: settings.get_int('bambu-high-ram'),
		fun: settings.get_boolean('bambu-offline-fun'),
		always: settings.get_boolean('bambu-offline-always'),
		faceOnline: settings.get_boolean('bambu-face-online'),
		animate: animate !== false,
	});
};

function buildFaceScene(params, printer) {
	const {body, createLabel, theme, bambu, settings, animate, media, weather} = params;

	const {face, captionLabel} = buildOfflineScene({
		body,
		createLabel,
		theme,
		animate: animate !== false,
		color: settings.get_string('bambu-offline-color') || theme.accent,
		caption: faceCaption(bambu, settings.get_string('bambu-offline-caption').trim()),
		dev: (settings?.get_boolean('dev-mode') ?? false)
			? {
				mood: settings.get_string('bambu-dev-mood') || 'auto',
				cycle: settings.get_boolean('bambu-dev-cycle'),
			}
			: null,
		thresholds: {
			hot: settings.get_int('bambu-hot-temp'),
			battery: settings.get_int('bambu-low-battery'),
			load: settings.get_int('bambu-high-load'),
			ram: settings.get_int('bambu-high-ram'),
		},
		printer,
		media,
		weather,
	});

	body._bambuScene = 'face';
	body._bambuFace = face;
	body._bambuCaption = captionLabel;
	body._bambuToken = faceToken(settings, animate);
};

export function render(params) {
	const {body, widget, createLabel, theme, sizeForWidget, bambu, settings} = params;
	const kind = sceneKind(bambu, settings);

	if (kind === 'hint') {
		addCenteredHint(body, createLabel, theme, hintText(bambu));
		body._bambuScene = 'hint';
		body._bambuFace = null;
		body._bambuCaption = null;
		body._bambuToken = null;
		return;
	};

	const printer = widget._bambuFaceRef ??= {state: null};

	printer.state = bambu?.status?.connected === true ? (bambu?.status?.job?.state ?? null) : null;

	if (kind === 'face') {
		buildFaceScene(params, printer);
		return;
	};

	buildJobView({body, widget, createLabel, theme, sizeForWidget, status: bambu.status});
	body._bambuScene = 'job';
	body._bambuFace = null;
	body._bambuCaption = null;
	body._bambuToken = null;
};

export function reconcile(params) {
	const {body, bambu, settings, widget, animate, media, weather} = params;
	const keepFace = sceneKind(bambu, settings) === 'face' &&
		body._bambuScene === 'face' &&
		body._bambuFace &&
		body._bambuToken === faceToken(settings, animate);

	if (keepFace) {
		const printer = widget._bambuFaceRef ??= {state: null};

		printer.state = bambu?.status?.connected === true ? (bambu?.status?.job?.state ?? null) : null;

		if (body._bambuFace) {
			body._bambuFace._media = media || body._bambuFace._media;
			body._bambuFace._weather = weather || body._bambuFace._weather;
			body._bambuFace._syncAnimationTimers();
		};

		if (body._bambuCaption) {
			body._bambuCaption.text = faceCaption(
				bambu,
				settings.get_string('bambu-offline-caption').trim()
			);
		};

		return;
	};

	body.destroy_all_children();
	render(params);
};
