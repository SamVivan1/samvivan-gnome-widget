import {gettext as _} from 'resource:///org/gnome/shell/extensions/extension.js';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Pango from 'gi://Pango';
import Soup from 'gi://Soup';
import St from 'gi://St';

import { withAlpha } from '../../lib/color.js';

import { fetchSameOrigin } from '../../lib/http.js';
import { activeLyricIndex } from '../../lib/lyrics.js';
import { warn } from '../../logger.js';

export const type = 'media';
export function label() { return _('Music'); };
export const stylesheet = 'widgets/media/stylesheet.css';
export const defaultSize = 'medium';
export const defaultInLayout = false;

const ACTIVE_TICK_MS = 200;
const IDLE_TICK_MS = 1000;
const LYRIC_SCROLL_MS = 380;

const ART_CACHE_MAX_FILES = 100;

// Height taken by the padding, title, artist and progress bar around the cover.
const ART_CHROME_HEIGHT = 96;
const MIN_ART_SIZE = 64;
const LYRICS_MIN_WIDTH = 340;

const LineProgress = GObject.registerClass(
	class LineProgress extends St.Widget {
		_init(theme) {
			super._init({
				style_class: 'widget-media-progress',
				x_expand: true,
				layout_manager: new Clutter.BoxLayout({
					orientation: Clutter.Orientation.HORIZONTAL,
				}),
				style: `background-color: ${withAlpha(theme?.muted ?? '#888888', 0.28)};`,
			});

			this._fill = new St.Widget({
				style_class: 'widget-media-progress-fill',
				style: `background-color: ${theme?.text ?? '#ffffff'};`,
				y_expand: true,
			});

			this.add_child(this._fill);
			this._ratio = 0;
			this._lastWidth = -1;

			this.connect('notify::allocation', () => this._sync());
		};

		setRatio(ratio) {
			const value = Number.isFinite(ratio) ? Math.max(0, Math.min(1, ratio)) : 0;

			if (Math.abs(value - this._ratio) > 0.0005) {
				this._ratio = value;
				this._sync();
			};
		};

		_sync() {
			if (this.width <= 0) {
				return;
			};

			const next = Math.max(0, Math.round(this.width * this._ratio));

			if (next === this._lastWidth) {
				return;
			};

			this._lastWidth = next;
			this._fill.set_width(next);
		};
	});

const LyricView = GObject.registerClass(
	class LyricView extends St.Widget {
		_init(theme) {
			super._init({
				style_class: 'widget-media-lyrics',
				clip_to_allocation: true,
				layout_manager: new Clutter.BinLayout(),
				x_expand: true,
				y_expand: true,
			});

			this._inner = new St.BoxLayout({
				orientation: Clutter.Orientation.VERTICAL,
				style_class: 'widget-media-lyric-inner',
				x_expand: true,
				x_align: Clutter.ActorAlign.FILL,
				y_align: Clutter.ActorAlign.START,
			});

			this.add_child(this._inner);

			this._lineColor = theme?.muted ?? 'rgba(255, 255, 255, 0.5)';
			this._lineActiveColor = theme?.text ?? '#ffffff';
			this._labels = [];
			this._offsets = null;
			this._active = -1;
			this._signature = null;
			this._mode = 'empty';
			this._animate = true;

			this.connect('notify::allocation', () => this._reflow());
			this._inner.connect('notify::allocation', () => this._reflow());
		};

		setAnimate(animate) {
			this._animate = animate !== false;
		};

		_reset() {
			this._inner.remove_all_transitions();
			this._inner.translation_y = 0;
			this._inner.destroy_all_children();
			this._labels = [];
			this._offsets = null;
			this._active = -1;
		};

		_label(text, styleClass, color) {
			const label = new St.Label({
				text,
				style_class: styleClass,
				x_expand: true,
				x_align: Clutter.ActorAlign.FILL,
				style: `color: ${color ?? this._lineColor};`,
			});

			label.clutter_text.line_wrap = true;
			label.clutter_text.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
			label.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;

			return label;
		};

		setMessage(text) {
			if (this._mode === 'message' && this._message === text) {
				return;
			};

			this._reset();
			this._mode = 'message';
			this._message = text;
			this._inner.y_align = Clutter.ActorAlign.CENTER;

			if (text) {
				this._inner.add_child(this._label(text, 'widget-media-lyric-message', this._lineColor));
			};
		};

		setPlain(text) {
			if (this._mode === 'plain' && this._plain === text) {
				return;
			};

			this._reset();
			this._mode = 'plain';
			this._plain = text;
			this._inner.y_align = Clutter.ActorAlign.START;

			if (text) {
				this._inner.add_child(this._label(text, 'widget-media-lyric-plain', this._lineColor));
			};
		};

		setSynced(lines, signature) {
			if (this._mode === 'synced' && this._signature === signature) {
				return;
			};

			this._reset();
			this._mode = 'synced';
			this._signature = signature;
			this._inner.y_align = Clutter.ActorAlign.START;

			for (const line of lines) {
				this._inner.add_child(this._label(line?.text ?? '', 'widget-media-lyric-line', this._lineColor));
			};

			this._labels = this._inner.get_children();
		};

		setActive(index) {
			if (this._mode !== 'synced' || index === this._active) {
				return;
			};

			if (index < 0) {
				this._active = -1;
				this._inner.translation_y = 0;

				this._labels.forEach(label => {
					label.opacity = 110;
					label.style = `color: ${this._lineColor};`;
					label.remove_style_class_name('widget-media-lyric-line-active');
				});

				return;
			};

			this._active = index;
			this._apply(index, true);
		};

		_ensureOffsets() {
			if (this._offsets) {
				return;
			};

			const last = this._labels[this._labels.length - 1];
			const lastBox = last ? last.get_allocation_box() : null;
			const allocated = lastBox && lastBox.y2 - lastBox.y1 > 0;

			if (allocated) {
				this._offsets = this._labels.map(label => label.get_allocation_box().y1);
				return;
			};

			const width = this._inner.width > 0 ? this._inner.width : (this.width > 0 ? this.width : 300);
			let acc = 0;

			this._offsets = this._labels.map(label => {
				const offset = acc;

				acc += label.get_preferred_height(width)[1];
				return offset;
			});
		};

		_apply(index, animate) {
			const viewHeight = this.height;

			if (viewHeight <= 0 || this._labels.length === 0) {
				return;
			};

			this._offsets = null;
			this._ensureOffsets();

			const label = this._labels[index];
			const box = label ? label.get_allocation_box() : null;
			const height = box && box.y2 - box.y1 > 0
				? box.y2 - box.y1
				: (label?.get_preferred_height(this._inner.width || this.width || 300)[1] ?? 0);
			const start = this._offsets[index] ?? 0;
			const target = Math.round(viewHeight / 2 - (start + height / 2));

			this._inner.remove_all_transitions();

			if (animate && this._animate) {
				this._inner.ease({
					translation_y: target,
					duration: LYRIC_SCROLL_MS,
					mode: Clutter.AnimationMode.EASE_OUT_CUBIC,
				});
			} else {
				this._inner.translation_y = target;
			};

			this._labels.forEach((label, i) => {
				const isActive = i === index;

				label.opacity = isActive ? 255 : 110;
			label.style = `color: ${isActive ? this._lineActiveColor : this._lineColor};`;

				if (isActive) {
					label.add_style_class_name('widget-media-lyric-line-active');
				} else {
					label.remove_style_class_name('widget-media-lyric-line-active');
				};
			});
		};

		_reflow() {
			if (this._mode === 'synced' && this._active >= 0) {
				this._apply(this._active, false);
			};
		};

		vfunc_get_preferred_height(forWidth) {
			return [0, 0];
		};
	});

const MediaView = GObject.registerClass(
	class MediaView extends St.BoxLayout {
		_init({createLabel, theme, settings, media, animate}) {
			super._init({
				orientation: Clutter.Orientation.VERTICAL,
				style_class: 'widget-media',
				x_expand: true,
				y_expand: true,
			});

			this._createLabel = createLabel;
			this._theme = theme;
			this._settings = settings;
			this._media = media;
			this._animate = animate !== false;
			this._timerId = 0;
			this._artKey = null;
			this._artSeq = 0;
			this._artSession = null;
			this._playing = false;
			this._lastTitle = null;
			this._lastArtist = null;

			const main = new St.BoxLayout({
				orientation: Clutter.Orientation.HORIZONTAL,
				style_class: 'widget-media-main',
				x_expand: true,
				y_expand: true,
			});

			this._left = new St.BoxLayout({
				orientation: Clutter.Orientation.VERTICAL,
				style_class: 'widget-media-left',
				y_align: Clutter.ActorAlign.CENTER,
			});

			this._artWrap = new St.Bin({
				style_class: 'widget-media-art',
				x_align: Clutter.ActorAlign.CENTER,
				y_align: Clutter.ActorAlign.CENTER,
				accessible_name: _('Album artwork'),
			});
			this._artIcon = new St.Icon({
				icon_name: 'audio-x-generic-symbolic',
				style_class: 'widget-media-art-icon',
			});
			this._artWrap.set_child(this._artIcon);
			this._artPlaceholderStyle = `background-color: ${withAlpha(theme?.muted ?? '#888888', 0.15)}; border: 1px solid ${withAlpha(theme?.muted ?? '#888888', 0.25)};`;
			this._artWrap.style = this._artPlaceholderStyle;
			this._artIcon.style = `color: ${withAlpha(theme?.muted ?? '#888888', 0.6)};`;
			this._left.add_child(this._artWrap);

			this._title = createLabel('', 'widget-media-title', `color: ${theme.text};`);
			this._artist = createLabel('', 'widget-media-artist', `color: ${theme.muted};`);
			this._title.x_align = Clutter.ActorAlign.CENTER;
			this._artist.x_align = Clutter.ActorAlign.CENTER;
			this._title.clutter_text.set_line_wrap(false);
			this._artist.clutter_text.set_line_wrap(false);

			this._left.add_child(this._title);
			this._left.add_child(this._artist);

			this._progress = new LineProgress(theme);
			this._left.add_child(this._progress);

			this._lyricView = new LyricView(theme);
			this._lyricView.setAnimate(this._animate);

			main.add_child(this._left);
			main.add_child(this._lyricView);
			this.add_child(main);

			this._scheduleTick();

			this.connect('destroy', () => {
				if (this._timerId) {
					GLib.source_remove(this._timerId);
					this._timerId = 0;
				};

				// Invalidate in-flight cover-art downloads so their callbacks
				// never touch this actor after finalization.
				this._artSeq++;
			});
		};

		/** Fits the cover to the widget; narrow widgets show only the cover column. */
		fit([width, height]) {
			const lyrics = width >= LYRICS_MIN_WIDTH;
			const room = lyrics ? width * 0.42 : width - 46;
			const art = Math.round(Math.max(MIN_ART_SIZE, Math.min(height - ART_CHROME_HEIGHT, room)));

			this._artWrap.set_size(art, art);
			this._artIcon.icon_size = Math.round(art * 0.39);
			this._left.set_width(art + 8);
			this._left.x_expand = !lyrics;
			this._left.x_align = lyrics ? Clutter.ActorAlign.START : Clutter.ActorAlign.CENTER;
			this._lyricView.visible = lyrics;
		};

		_showLyrics() {
			try {
				return this._settings?.get_boolean('media-show-lyrics') !== false;
			} catch {
				return true;
			};
		};

		_offsetSeconds() {
			try {
				return (this._settings?.get_int('media-lyrics-offset-ms') ?? 0) / 1000;
			} catch {
				return 0;
			};
		};

		_scheduleTick() {
			const delay = (this._playing && this._animate) ? ACTIVE_TICK_MS : IDLE_TICK_MS;

			this._timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delay, () => {
				this._timerId = 0;

				if (!this.get_parent()) {
					return GLib.SOURCE_REMOVE;
				};

				try {
					this.update();
					this._scheduleTick();
				} catch (error) {
					warn('media-tick', `Media update failed: ${error.message}`);
					this._scheduleTick();
				};

				return GLib.SOURCE_REMOVE;
			});
		};

		_setPlaying(playing) {
			if (playing === this._playing) {
				return;
			};

			this._playing = playing;

			if (this._timerId) {
				GLib.source_remove(this._timerId);
				this._timerId = 0;
				this._scheduleTick();
			};
		};

		_setTexts(title, artist) {
			if (title !== this._lastTitle) {
				this._lastTitle = title;
				this._title.text = title;
			};

			if (artist !== this._lastArtist) {
				this._lastArtist = artist;
				this._artist.text = artist;
			};
		};

		update() {
			const view = this._media?.view;

			if (!view) {
				this._setPlaying(false);
				this._setTexts(_('Music'), _('No media player detected'));
				this._lyricView.setMessage(_('No media player detected'));
				if (this._progress.visible) {
					this._progress.hide();
				};
				return;
			};

			this._setPlaying(view.playback === 'Playing');

			this._setTexts(
				view.title || (view.available ? _('Unknown track') : _('Nothing playing')),
				view.artist || _('Unknown artist'));
			this._updateArt(view.artUrl);

			if (!this._progress.visible) {
				this._progress.show();
			};

			if (view.lengthUs > 0) {
				this._progress.setRatio(view.positionUs / view.lengthUs);
			} else {
				this._progress.setRatio(0);
			};

			this._updateLyrics(view);
		};

		_updateLyrics(view) {
			if (!this._showLyrics()) {
				this._lyricView.setMessage('');
				return;
			};

			const lyrics = view.lyrics ?? {};

			if (!view.available) {
				this._lyricView.setMessage(_('No media player detected'));
				return;
			};

			if (!view.title) {
				this._lyricView.setMessage(_('Nothing playing'));
				return;
			};

			if (lyrics.status === 'loading') {
				this._lyricView.setMessage('…');
				return;
			};

			if (lyrics.status === 'instrumental') {
				this._lyricView.setMessage(_('♪ Instrumental'));
				return;
			};

			const lines = lyrics.synced ?? [];

			if (lines.length > 0) {
				const signature = `${view.title}|${view.artist}|${lines.length}`;

				this._lyricView.setSynced(lines, signature);

				const position = view.positionUs / 1000000 + this._offsetSeconds();
				const index = activeLyricIndex(lines, Math.max(0, position));

				this._lyricView.setActive(index);
				return;
			};

			const plain = String(lyrics.plainText ?? '').trim();

			if (plain) {
				const preview = plain.split('\n').map(line => line.trim()).filter(Boolean).slice(0, 12).join('\n');
				this._lyricView.setPlain(preview);
				return;
			};

			this._lyricView.setMessage(_('No lyrics found'));
		};

		_updateArt(artUrl) {
			const key = artUrl || '';

			if (key === this._artKey) {
				return;
			};

			this._artKey = key;

			if (!key) {
				this._clearArt();
				return;
			};

			if (key.startsWith('file://')) {
				this._setArt(GLib.filename_from_uri(key)[0]);
				return;
			};

			if (key.startsWith('/')) {
				this._setArt(key);
				return;
			};

			if (key.startsWith('http://') || key.startsWith('https://')) {
				this._loadRemoteArt(key);
				return;
			};

			this._clearArt();
		};

		_setArt(path) {
			if (!GLib.file_test(path, GLib.FileTest.EXISTS)) {
				this._clearArt();
				return;
			};

			const uri = GLib.filename_to_uri(path, null);

			this._artIcon.visible = false;
			this._artWrap.style = `${this._artPlaceholderStyle} background-image: url(${JSON.stringify(uri)});`;
		};

		_clearArt() {
			this._artIcon.visible = true;
			this._artWrap.style = this._artPlaceholderStyle ?? '';
		};

		_artCachePath(uri) {
			const dir = GLib.build_filenamev([GLib.get_user_cache_dir(), 'desktop-widget', 'art']);
			const name = GLib.compute_checksum_for_string(GLib.ChecksumType.SHA256, uri, -1);

			return GLib.build_filenamev([dir, name]);
		};

		_loadRemoteArt(uri) {
			const seq = ++this._artSeq;
			const path = this._artCachePath(uri);

			if (GLib.file_test(path, GLib.FileTest.EXISTS)) {
				this._setArt(path);
				return;
			};

			this._artSession = this._artSession ?? new Soup.Session({timeout: 20});

			fetchSameOrigin(this._artSession, 'GET', uri, {maxBytes: 5 * 1024 * 1024}).then(({bytes, status, contentType}) => {
				if (seq !== this._artSeq) {
					return;
				};

				if (status !== Soup.Status.OK || !contentType.startsWith('image/')) {
					return;
				};

				try {
					GLib.mkdir_with_parents(GLib.path_get_dirname(path), 0o755);

					if (!GLib.file_set_contents(path, bytes.get_data())) {
						return;
					};

					this._pruneArtCache(path);
					this._setArt(path);
				} catch (error) {
					warn('media-art-cache', `Could not cache cover art: ${error.message}`);
				};
			}).catch(() => {
				// unreachable art, oversize body, or blocked redirect: keep current art
			});
		};

		_pruneArtCache(keepPath) {
			try {
				const dir = Gio.File.new_for_path(GLib.path_get_dirname(keepPath));
				const enumerator = dir.enumerate_children('standard::name,standard::type,time::modified', Gio.FileQueryInfoFlags.NONE, null);
				const entries = [];
				let info;

				while ((info = enumerator.next_file(null)) !== null) {
					if (info.get_file_type() !== Gio.FileType.REGULAR) {
						continue;
					};

					entries.push({
						path: dir.get_child(info.get_name()).get_path(),
						modified: info.get_attribute_uint64('time::modified'),
					});
				};

				enumerator.close(null);

				entries.sort((a, b) => a.modified - b.modified);

				for (const entry of entries.slice(0, Math.max(0, entries.length - ART_CACHE_MAX_FILES))) {
					if (entry.path !== keepPath) {
						Gio.File.new_for_path(entry.path).delete(null);
					};
				};
			} catch (error) {
				warn('media-art-cache', `Could not prune cover art cache: ${error.message}`);
			};
		};
	});

function buildView(params) {
	const view = new MediaView(params);

	// Lyrics are measured on update, which needs the styles of an actor on the stage.
	params.body.add_child(view);
	view.fit(params.sizeForWidget(params.widget));
	view.update();

	return view;
};

export function render(params) {
	params.body._mediaView = buildView(params);
};

export function reconcile(params) {
	if (params.body._mediaView) {
		params.body._mediaView.fit(params.sizeForWidget(params.widget));
		params.body._mediaView.update();
		return;
	};

	params.body.destroy_all_children();
	render(params);
};
