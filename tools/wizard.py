#!/usr/bin/env python3
"""Terminal wizard for Desktop Widget: install, update, remove and configure it.

Usage: wizard.py            (needs an interactive terminal and python3-gi)

It runs from a source checkout, an unpacked release or the installed extension.
install.sh and uninstall.sh next to it do the actual file work.
"""

import curses
import json
import locale
import os
import queue
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UUID = 'desktop-widget@samvivan'
SCHEMA = 'org.gnome.shell.extensions.desktop-widget'
ROOT = Path(__file__).resolve().parents[1]
EXT_DIR = Path.home() / '.local/share/gnome-shell/extensions' / UUID
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MIN_WIDTH, MIN_HEIGHT = 56, 16
SIDEBAR_WIDTH = 21
SIDEBAR_MIN_WIDTH = 78

# Same values as lib/widgetCatalog.js; tests/test_wizard.py compares them.
WIDGETS = {
    'clock': ('Clock', 'small'),
    'calendar': ('Calendar', 'small'),
    'agenda': ('Agenda', 'medium'),
    'weather': ('Weather', 'small'),
    'photos': ('Photos', 'medium'),
    'battery': ('Battery', 'medium'),
    'bambu': ('Bambu Lab', 'medium'),
    'media': ('Music', 'medium'),
}
SIZES = {'small': (220, 220), 'medium': (454, 220), 'large': (454, 454)}
PANEL_HEIGHT = 32
FALLBACK_MONITOR = (1920, 1080, 'Primary monitor')


# --- Layout -----------------------------------------------------------------

def work_area(monitor, gap):
    top = PANEL_HEIGHT + gap
    return gap, top, max(1, monitor[0] - 2 * gap), max(1, monitor[1] - top - gap)


def widget_rect(widget, monitor, gap):
    """Where the shell puts a widget; saved fractions win over saved pixels."""
    width, height = SIZES.get(widget.get('size'), SIZES['small'])
    width, height = widget.get('width') or width, widget.get('height') or height
    left, top, area_width, area_height = work_area(monitor, gap)
    span_x, span_y = max(0, area_width - width), max(0, area_height - height)

    if isinstance(widget.get('fx'), (int, float)) and isinstance(widget.get('fy'), (int, float)):
        return round(left + widget['fx'] * span_x), round(top + widget['fy'] * span_y), width, height

    x, y = widget.get('x', 24), widget.get('y', 80)
    return max(left, min(x, left + span_x)), max(top, min(y, top + span_y)), width, height


def overlaps(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def free_spot(size, taken, monitor, gap):
    """First free place from the top right, or the top left corner when it is full."""
    left, top, area_width, area_height = work_area(monitor, gap)
    step = SIZES['small'][0] + gap

    for y in range(top, top + area_height - size[1] + 1, step):
        for x in range(left + area_width - size[0], left - 1, -step):
            if not any(overlaps((x, y, *size), rect) for rect in taken):
                return x, y

    return left, top


def default_layout(monitor, gap, grid):
    """The layout the shell shows while none is saved (cloneDefaultWidgets)."""
    def snap(value):
        return max(0, round(value / grid) * grid)

    small, medium = SIZES['small'][0], SIZES['medium'][0]
    right = snap(max(gap, monitor[0] - medium - gap))
    middle = snap(max(gap, right - small - gap))
    left = snap(max(gap, middle - small - gap))
    top = PANEL_HEIGHT + gap
    bottom = snap(top + small + gap)
    spots = {
        'clock': (middle, bottom), 'calendar': (middle, top), 'agenda': (gap, top),
        'weather': (left, top), 'photos': (right, top), 'battery': (right, bottom),
    }
    return [new_widget(kind, WIDGETS[kind][1], spot, f'{kind}-default') for kind, spot in spots.items()]


def new_widget(kind, size, spot, widget_id=None):
    width, height = SIZES[size]
    return {'id': widget_id or f'{kind}-{time.time_ns()}', 'type': kind, 'size': size,
            'width': width, 'height': height, 'x': spot[0], 'y': spot[1], 'hidden': False, 'data': {}}


def place(widget, spot):
    widget['x'], widget['y'] = spot
    widget.pop('fx', None)
    widget.pop('fy', None)


def set_size(widget, size, monitor, gap):
    x, y, _width, _height = widget_rect(widget, monitor, gap)
    widget['size'] = size
    widget['width'], widget['height'] = SIZES[size]
    place(widget, (x, y))


def tidy(widgets, monitor, gap):
    taken = []

    for widget in widgets:
        if widget.get('hidden'):
            continue
        size = widget_rect(widget, monitor, gap)[2:]
        spot = free_spot(size, taken, monitor, gap)
        place(widget, spot)
        taken.append((*spot, *size))


def parse_layout(text):
    """The saved widgets, or None when the shell would use its defaults."""
    try:
        widgets = json.loads(text)['widgets']
    except (ValueError, KeyError, TypeError):
        return None

    if not isinstance(widgets, list):
        return None

    return [item for item in widgets
            if isinstance(item, dict) and item.get('id') and item.get('type') in WIDGETS]


# --- Text -------------------------------------------------------------------

def char_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in 'WF' else 1


def text_width(text):
    return sum(map(char_width, text))


def clip(text, width):
    """Fit text into terminal cells; control characters from servers are dropped."""
    text = ''.join(' ' if char in '\n\t' else char for char in str(text)
                   if char in '\n\t' or unicodedata.category(char)[0] != 'C')

    if text_width(text) <= width:
        return text

    kept, used = '', 0
    for char in text:
        used += char_width(char)
        if used > width - 1:
            break
        kept += char
    return kept + '…' if width > 0 else ''


# --- Network ----------------------------------------------------------------

def base_url(raw):
    url = raw.strip().rstrip('/')
    return url if not url or re.match(r'https?://', url, re.I) else f'https://{url}'


def origin(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)


class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """The API key and the token are sent along, so never leave the user's server."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if origin(newurl) != origin(req.full_url):
            raise urllib.error.URLError('the server redirects to another site')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_json(url, headers):
    request = urllib.request.Request(
        url, headers={'User-Agent': 'desktop-widget', 'Accept': 'application/json', **headers})
    with urllib.request.build_opener(SameOriginRedirect).open(request, timeout=12) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError('the response is too large')
    return json.loads(body)


def check_bridge(url, token):
    try:
        payload = fetch_json(f'{base_url(url)}/health', {'Authorization': f'Bearer {token}'})
    except urllib.error.HTTPError as error:
        reasons = {401: 'the token does not match API_TOKEN', 502: 'the tunnel is up but the bridge is not running'}
        raise ValueError(f'HTTP {error.code} — {reasons.get(error.code, "unexpected reply")}') from None
    if not isinstance(payload, dict):
        raise ValueError('this is not a Bambu bridge')
    return 'Bridge reachable, printer ' + ('connected' if payload.get('connected') is True else 'not connected')


def load_albums(url, key):
    try:
        albums = fetch_json(f'{base_url(url)}/api/albums', {'x-api-key': key})
    except urllib.error.HTTPError as error:
        reason = 'the API key was refused' if error.code in (401, 403) else 'unexpected reply'
        raise ValueError(f'HTTP {error.code} — {reason}') from None
    if not isinstance(albums, list):
        raise ValueError('this is not an Immich server')
    return [(album['id'], f"{album.get('albumName') or 'Untitled'} ({album.get('assetCount', 0)})")
            for album in albums if isinstance(album, dict) and album.get('id')]


# --- System -----------------------------------------------------------------

def output_of(*command, timeout=20):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, check=False).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ''


def read_metadata(folder):
    try:
        return json.loads((folder / 'metadata.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def load_calendars():
    helper = next((path for path in (EXT_DIR / 'tools/eds_events.py', ROOT / 'tools/eds_events.py')
                   if path.exists()), None)
    try:
        payload = json.loads(output_of(sys.executable, str(helper), '--list-sources') or '{}')
    except ValueError:
        payload = {}
    if payload.get('ok') is not True:
        raise ValueError(payload.get('error') or 'could not read the calendars')
    return [(item['uid'], item.get('name') or item['uid'], bool(item.get('holiday')))
            for item in payload.get('sources', []) if item.get('uid')]


def package_hint(apt, dnf, pacman):
    for tool, packages in (('apt', apt), ('dnf', dnf), ('pacman', pacman)):
        if shutil.which(tool):
            verb = '-S' if tool == 'pacman' else 'install'
            return f'sudo {tool} {verb} {packages}'
    return f'install {apt}'


def system_checks():
    """(state, title, detail) rows; state is ok, warn or bad."""
    rows = []
    supported = read_metadata(ROOT).get('shell-version', [])
    found = re.search(r'\d+', output_of('gnome-shell', '--version'))

    if not found:
        rows.append(('bad', 'GNOME Shell', 'not found — the widgets only run on GNOME'))
    elif found[0] in supported:
        rows.append(('ok', 'GNOME Shell', f'version {found[0]}'))
    else:
        rows.append(('bad', 'GNOME Shell', f"version {found[0]} — supported: {', '.join(supported)}"))

    session = os.environ.get('XDG_SESSION_TYPE') or 'unknown'
    rows.append(('ok', 'Session', session + (' — log out and in after installing' if session == 'wayland' else '')))

    for tool, hint, need in (
        ('gnome-extensions', package_hint('gnome-shell', 'gnome-shell', 'gnome-shell'), 'warn'),
        ('glib-compile-schemas', package_hint('libglib2.0-bin', 'glib2-devel', 'glib2-devel'), 'bad'),
        ('curl', package_hint('curl', 'curl', 'curl'), 'warn'),
        ('unzip', package_hint('unzip', 'unzip', 'unzip'), 'warn'),
    ):
        path = shutil.which(tool)
        rows.append(('ok', tool, path) if path else (need, tool, hint))

    try:
        rows.append(('ok', 'Calendar support', f'{len(load_calendars())} calendars found'))
    except ValueError:
        rows.append(('warn', 'Calendar support', package_hint(
            'python3-gi gir1.2-ecal-2.0 gir1.2-edataserver-1.2 gir1.2-ical-3.0',
            'python3-gobject evolution-data-server', 'python-gobject evolution-data-server')))

    return rows


class Desktop:
    """Everything the wizard reads from or writes to the GNOME session."""

    def __init__(self):
        # Imported here so the pure helpers above can be tested without PyGObject.
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        self.shell = None
        if Gio.SettingsSchemaSource.get_default().lookup('org.gnome.shell', True):
            self.shell = Gio.Settings.new('org.gnome.shell')
        self.monitors = self._read_monitors()
        self.reload()

    def reload(self):
        self.installed = read_metadata(EXT_DIR)
        self.settings = self.schema = None
        folder = EXT_DIR / 'schemas'
        if self.installed and (folder / 'gschemas.compiled').exists():
            source = self.Gio.SettingsSchemaSource.new_from_directory(
                str(folder), self.Gio.SettingsSchemaSource.get_default(), False)
            self.schema = source.lookup(SCHEMA, False)
            if self.schema:
                self.settings = self.Gio.Settings.new_full(self.schema, None, None)
        self.loaded = self._loaded_by_shell()

    def poll(self):
        """Deliver changes made elsewhere, for example in the GNOME preferences."""
        context = self.GLib.MainContext.default()
        while context.iteration(False):
            pass

    def has(self, key):
        return self.schema is not None and self.schema.has_key(key)

    def get(self, key):
        return self.settings.get_value(key).unpack()

    def set(self, key, value):
        variant = self.GLib.Variant(self.settings.get_value(key).get_type_string(), value)
        if not self.schema.get_key(key).range_check(variant) or not self.settings.set_value(key, variant):
            return False
        self.Gio.Settings.sync()
        return True

    def reset(self, key):
        self.settings.reset(key)
        self.Gio.Settings.sync()

    @property
    def enabled(self):
        return bool(self.shell) and UUID in self.shell.get_strv('enabled-extensions') \
            and UUID not in self.shell.get_strv('disabled-extensions')

    def set_enabled(self, on):
        """Works before the shell knows the extension, unlike gnome-extensions enable."""
        for key, wanted in (('enabled-extensions', on), ('disabled-extensions', not on)):
            uuids = [uuid for uuid in self.shell.get_strv(key) if uuid != UUID]
            self.shell.set_strv(key, [*uuids, UUID] if wanted else uuids)
        self.Gio.Settings.sync()

    def _call(self, name, path, interface, method, args=None):
        try:
            bus = self.Gio.bus_get_sync(self.Gio.BusType.SESSION, None)
            return bus.call_sync(name, path, interface, method, args, None,
                                 self.Gio.DBusCallFlags.NO_AUTO_START, 1500, None).unpack()
        except self.GLib.Error:
            return None

    def _loaded_by_shell(self):
        """The version the running shell has loaded, or None."""
        reply = self._call('org.gnome.Shell', '/org/gnome/Shell', 'org.gnome.Shell.Extensions',
                           'GetExtensionInfo', self.GLib.Variant('(s)', (UUID,)))
        info = reply[0] if reply else {}
        return info.get('version-name') if info.get('state') == 1 else None

    def _read_monitors(self):
        """(width, height, name) in shell order, with the primary one also returned first."""
        reply = self._call('org.gnome.Mutter.DisplayConfig', '/org/gnome/Mutter/DisplayConfig',
                           'org.gnome.Mutter.DisplayConfig', 'GetCurrentState')
        if not reply:
            return FALLBACK_MONITOR, []

        _serial, outputs, logical, properties = reply
        modes = {output[0][0]: mode for output in outputs for mode in output[1] if mode[6].get('is-current')}
        found, primary = [], FALLBACK_MONITOR
        for _x, _y, scale, transform, is_primary, specs, _props in logical:
            mode = modes.get(specs[0][0]) if specs else None
            if not mode:
                continue
            factor = scale if properties.get('layout-mode', 1) == 1 else 1
            width, height = round(mode[1] / factor), round(mode[2] / factor)
            if transform % 2:
                width, height = height, width
            found.append((width, height, specs[0][0]))
            if is_primary:
                primary = found[-1]
        return primary, found


# --- Rows -------------------------------------------------------------------

class Row:
    """One line of a page. kind: head, note, toggle, int, choice, text, secret or button."""

    def __init__(self, kind, label, key=None, text='', **extra):
        self.kind, self.label, self.key, self.help = kind, label, key, text
        self.options = extra.get('options', ())
        self.low, self.high, self.step = extra.get('span', (0, 0, 1))
        self.unit = extra.get('unit', '')
        self.scale = extra.get('scale', 1)
        self.locked = extra.get('locked', False)
        self.state = extra.get('state', '')
        self.value = extra.get('value')
        self.change = extra.get('change')
        self.check = extra.get('check')
        self.last_size = extra.get('last_size')
        self.widget_id = extra.get('widget_id')

    @property
    def selectable(self):
        return self.kind not in ('head', 'note')


def color_error(text):
    return '' if re.fullmatch(r'(#[0-9a-fA-F]{6})?', text) else 'Use a hex colour such as #3584e4, or leave it empty'


def url_error(text):
    if not text:
        return ''
    if re.fullmatch(r'https?:/*', text, re.I):
        return 'This is not a valid address'
    try:
        parts = urllib.parse.urlsplit(base_url(text))
        parts.port  # noqa: B018 - raises on an invalid port
    except ValueError:
        return 'This is not a valid address'
    return '' if parts.hostname and ' ' not in text else 'This is not a valid address'


def http_hint(url, secret):
    return f'Unencrypted http:// — anyone on the network path can read your {secret}. Prefer https://' \
        if url.lower().startswith('http://') else ''


def setting_rows(get):
    """Rows bound to a settings key, by page. get(key) returns the current value."""
    offline, face = get('bambu-offline-fun'), get('bambu-offline-fun') or get('bambu-offline-always')
    immich = get('photos-source') != 'local'
    dev = get('dev-mode')

    return {
        'general': [
            Row('head', 'Placement'),
            Row('toggle', 'Snap to grid', 'snap-to-grid', 'Snap widgets to the grid while you drag them.'),
            Row('int', 'Grid size', 'grid-size', 'Distance between the grid lines.',
                span=(1, 200, 1), unit='px', locked=not get('snap-to-grid')),
            Row('int', 'Widget gap', 'widget-gap', 'Space between widgets and the screen edges.',
                span=(0, 200, 1), unit='px'),
            Row('head', 'Behaviour'),
            Row('int', 'Opacity', 'widget-opacity', 'How solid the widgets look.', span=(10, 100, 5), unit='%'),
            Row('toggle', 'Edit mode', 'edit-mode', 'Show the handles to move, resize and remove widgets.'),
            Row('toggle', 'Hide all widgets', 'hide-all', 'Hide every widget and keep the layout.'),
            Row('toggle', 'Panel icon', 'show-panel-icon', 'Show the Desktop Widget button in the top panel.'),
        ],
        'photos': [
            Row('head', 'Display'),
            Row('choice', 'Photo source', 'photos-source',
                'Local photos come from Pictures and Downloads. With both, Immich is used first.',
                options=(('mixed', 'Immich + local'), ('immich', 'Immich only'), ('local', 'Local only'))),
            Row('int', 'Change every', 'photo-interval', 'How long one photo stays.',
                span=(1, 1440, 5), unit='min', scale=60),
            Row('head', 'Immich'),
            Row('text', 'Server URL', 'immich-server-url',
                http_hint(get('immich-server-url'), 'API key') or 'Address of your Immich server.',
                check=url_error, locked=not immich),
            Row('secret', 'API key', 'immich-api-key',
                'Create one in Immich under Account Settings → API Keys.', locked=not immich),
            Row('choice', 'Show', 'immich-scope', 'Which photos the widget picks from.', locked=not immich,
                options=(('all', 'All photos'), ('favorites', 'Favorites only'), ('album', 'One album'))),
            Row('choice', 'Image quality', 'immich-size', 'Larger images look sharper and load slower.',
                locked=not immich,
                options=(('thumbnail', 'Thumbnail'), ('preview', 'Preview'), ('fullsize', 'Full size'))),
        ],
        'music': [
            Row('head', 'Lyrics'),
            Row('toggle', 'Show lyrics', 'media-show-lyrics',
                'Follow the song line by line. Title, artist, album and length are sent to lrclib.net.'),
            Row('int', 'Lyrics offset', 'media-lyrics-offset-ms',
                'Shift the timing when the lyrics run ahead of or behind the audio.',
                span=(-5000, 5000, 100), unit='ms', locked=not get('media-show-lyrics')),
        ],
        'bambu': [
            Row('head', 'Bridge'),
            Row('text', 'Bridge URL', 'bambu-endpoint-url',
                http_hint(get('bambu-endpoint-url'), 'token')
                or 'Address of your Bambu bridge, see homelab/bambu-bridge in the repository.',
                check=url_error),
            Row('secret', 'Token', 'bambu-token', 'The API_TOKEN set on the bridge.'),
            Row('int', 'Refresh every', 'bambu-refresh', 'How often the widget asks the bridge.',
                span=(3, 300, 1), unit='s'),
            Row('toggle', 'Print notifications', 'bambu-notify',
                'Tell me when the printer connects, and when a print starts, pauses, finishes or fails.'),
            Row('head', 'Animated face'),
            Row('toggle', 'Face when offline', 'bambu-offline-fun',
                'Show a face that reacts to temperature, battery and load while the printer is off.'),
            Row('toggle', 'Always show it', 'bambu-offline-always',
                'Show the face even when the printer is online or the bridge is unreachable.', locked=not offline),
            Row('toggle', 'Face while printing', 'bambu-face-online',
                'Replace the job details with the face so it can react to the print.', locked=not offline),
            Row('text', 'Face colour', 'bambu-offline-color',
                'Hex colour such as #3584e4. Empty follows the system accent colour.',
                check=color_error, locked=not face),
            Row('text', 'Caption', 'bambu-offline-caption', 'Text under the face. Empty hides it.', locked=not face),
            Row('head', 'When the face reacts'),
            Row('int', 'Hot above', 'bambu-hot-temp', 'CPU temperature.', span=(30, 110, 1), unit='°C', locked=not face),
            Row('int', 'Sleepy below', 'bambu-low-battery', 'Battery level.', span=(0, 100, 5), unit='%', locked=not face),
            Row('int', 'Busy above', 'bambu-high-load', 'CPU load.', span=(0, 100, 5), unit='%', locked=not face),
            Row('int', 'Memory above', 'bambu-high-ram', 'Memory use.', span=(0, 100, 5), unit='%', locked=not face),
        ],
        'developer': [
            Row('toggle', 'Developer mode', 'dev-mode', 'Controls to try the Bambu face without a printer.'),
            Row('toggle', 'Cycle all moods', 'bambu-dev-cycle', 'Rotate through every mood.', locked=not dev),
            Row('choice', 'Force mood', 'bambu-dev-mood', 'Show one mood all the time.',
                locked=not dev or get('bambu-dev-cycle'),
                options=tuple((mood, mood.capitalize()) for mood in (
                    'auto', 'chill', 'hot', 'sleepy', 'charging', 'busy', 'overload',
                    'printing', 'paused', 'error', 'done'))),
        ],
    }


PAGES = (
    ('home', '◆', 'Home', 'Install, update and status'),
    ('widgets', '▦', 'Widgets', 'Pick what is on your desktop'),
    ('general', '≡', 'General', 'Placement, opacity and panel'),
    ('photos', '▣', 'Photos', 'Local folders or your Immich server'),
    ('calendar', '▤', 'Calendar', 'Calendars for Calendar and Agenda'),
    ('music', '♪', 'Music', 'Synced lyrics'),
    ('bambu', '◎', 'Bambu Lab', '3D printer monitor'),
    ('check', '✓', 'System check', 'What the widgets need'),
    ('developer', '◇', 'Developer', 'Testing controls'),
)
# A page is part of the guided setup when one of these widgets is on the desktop.
GUIDED = {'widgets': None, 'general': None, 'photos': ('photos',), 'calendar': ('calendar', 'agenda'),
          'music': ('media',), 'bambu': ('bambu',)}

PALETTE = {  # name: (256-colour foreground, 8-colour foreground)
    'accent': (39, curses.COLOR_CYAN), 'dim': (244, -1), 'ok': (71, curses.COLOR_GREEN),
    'warn': (178, curses.COLOR_YELLOW), 'bad': (167, curses.COLOR_RED),
    't0': (44, curses.COLOR_CYAN), 't1': (38, curses.COLOR_CYAN), 't2': (32, curses.COLOR_BLUE),
    't3': (62, curses.COLOR_BLUE), 't4': (98, curses.COLOR_MAGENTA), 't5': (134, curses.COLOR_MAGENTA),
}
SPINNER = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
MARKS = {'ok': '✓', 'warn': '!', 'bad': '✗', 'info': '·'}


# --- Interface --------------------------------------------------------------

class App:
    def __init__(self, screen, desktop):
        self.screen, self.desktop = screen, desktop
        self.page, self.selected, self.scroll = 0, 0, 0
        self.in_sidebar = False
        self.guided = not desktop.installed
        self.changed_files = False
        self.results = queue.Queue()
        self.tasks = {}  # name: ('busy' | 'ok' | 'bad', value)
        self.job = None
        self.message = ('', 'dim')
        self.running = True
        self.areas = []  # (y, x0, x1, action) for the mouse
        self.attrs = {}
        self._setup_terminal()

    def _setup_terminal(self):
        curses.curs_set(0)
        self.screen.keypad(True)
        curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED
                         | curses.BUTTON4_PRESSED | getattr(curses, 'BUTTON5_PRESSED', 0))
        curses.mouseinterval(0)
        self.attrs = {name: 0 for name in PALETTE}
        self.attrs['dim'] = curses.A_DIM
        self.attrs['select'] = self.attrs['chip'] = curses.A_REVERSE
        if curses.has_colors():
            curses.use_default_colors()
            rich = curses.COLORS >= 256
            for number, (name, colours) in enumerate(PALETTE.items(), 1):
                curses.init_pair(number, colours[0] if rich else colours[1], -1)
                self.attrs[name] = curses.color_pair(number)
            if rich:
                curses.init_pair(30, 255, 24)
                curses.init_pair(31, 231, 32)
                self.attrs['select'] = curses.color_pair(30)
                self.attrs['chip'] = curses.color_pair(31) | curses.A_BOLD
            else:
                self.attrs['dim'] = curses.A_DIM

    # Drawing helpers

    def put(self, y, x, text, attr=0, width=None):
        height, columns = self.screen.getmaxyx()
        room = columns - x - 1
        if 0 <= y < height and room > 0:
            self.screen.addstr(y, x, clip(text, min(room, width) if width is not None else room), attr)

    def box(self, y, x, height, width, attr=None):
        attr = self.attrs['dim'] if attr is None else attr
        self.put(y, x, '╭' + '─' * (width - 2) + '╮', attr)
        for line in range(y + 1, y + height - 1):
            self.put(line, x, '│', attr)
            self.put(line, x + width - 1, '│', attr)
        self.put(y + height - 1, x, '╰' + '─' * (width - 2) + '╯', attr)

    # Data

    @property
    def page_id(self):
        return PAGES[self.page][0]

    def get(self, key):
        return self.desktop.get(key)

    def geometry(self):
        """(monitor, gap) of the monitor that shows the widgets."""
        primary, monitors = self.desktop.monitors
        index = self.get('monitor-index')
        monitor = monitors[index] if 0 <= index < len(monitors) else primary
        return monitor, self.get('widget-gap')

    def widgets(self):
        saved = parse_layout(self.get('layout-json'))
        return default_layout(*self.geometry(), self.get('grid-size')) if saved is None else saved

    def save_widgets(self, widgets):
        self.desktop.set('layout-json', json.dumps({'widgets': widgets}, separators=(',', ':')))

    def visible_types(self):
        return {widget['type'] for widget in self.widgets() if not widget.get('hidden')}

    def guided_pages(self):
        shown = self.visible_types() if self.desktop.settings else set(WIDGETS)
        return [page for page, needs in GUIDED.items() if needs is None or shown & set(needs)]

    def locked(self, index):
        return PAGES[index][0] not in ('home', 'check') and not self.desktop.settings

    # Background work

    def start_task(self, name, function, *args):
        if self.tasks.get(name, ('',))[0] == 'busy':
            return
        self.tasks[name] = ('busy', None)

        def work():
            try:
                self.results.put((name, 'ok', function(*args)))
            except Exception as error:  # noqa: BLE001 - shown to the user
                reason = getattr(error, 'reason', None) or error
                self.results.put((name, 'bad', str(reason) or type(error).__name__))

        threading.Thread(target=work, daemon=True).start()

    def collect_results(self):
        while True:
            try:
                name, state, value = self.results.get_nowait()
            except queue.Empty:
                return
            if name == 'job-line':
                self.job['lines'].append(value)
            elif name == 'job-done':
                self.finish_job(value)
            else:
                self.tasks[name] = (state, value)

    def start_job(self, title, command, folder, then):
        self.job = {'title': title, 'lines': [], 'code': None, 'then': then}

        def work():
            code = 1
            try:
                with subprocess.Popen(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, errors='replace',
                                      start_new_session=True) as process:
                    for line in process.stdout:
                        self.results.put(('job-line', '', line.rstrip()))
                code = process.returncode
            except OSError as error:
                self.results.put(('job-line', '', str(error)))
            self.results.put(('job-done', '', code))

        threading.Thread(target=work, daemon=True).start()

    def finish_job(self, code):
        self.job['code'] = code
        self.desktop.reload()
        if code == 0:
            self.changed_files = True
            self.job['then']()

    def install(self, download=False):
        def then():
            if self.desktop.shell and not download:
                self.desktop.set_enabled(True)
            self.tasks.pop('checks', None)

        folder = Path.home() if download else ROOT
        self.start_job('Downloading the latest release' if download else 'Installing Desktop Widget',
                       ['bash', str(ROOT / 'install.sh'), '--force'], folder, then)

    def uninstall(self, purge):
        text = 'The extension files will be removed.' + (
            ' Your layout, API key, token and cached photos are erased too. This cannot be undone.'
            if purge else ' Your settings are kept for a later install.')
        if self.confirm('Remove Desktop Widget?', text, 'Remove'):
            script = next((path for path in (ROOT / 'uninstall.sh', EXT_DIR / 'uninstall.sh') if path.exists()), None)
            if not script:
                self.message = ('uninstall.sh is missing from this copy', 'bad')
                return
            self.guided = True
            self.start_job('Removing Desktop Widget', ['bash', str(script), *(['--purge'] if purge else [])],
                           Path.home(), lambda: None)

    # Pages

    def rows(self):
        rows = getattr(self, f'page_{self.page_id}', self.page_settings)()
        if self.guided and self.desktop.settings and self.page_id in GUIDED:
            order = self.guided_pages()
            after = order[order.index(self.page_id) + 1:] if self.page_id in order else []
            target = after[0] if after else 'home'
            title = next(page[2] for page in PAGES if page[0] == target)
            rows += [Row('note', ''), Row('button', f'Continue to {title} →' if after else 'Finish setup ✓',
                                          text='Every change is already saved.',
                                          change=lambda: self.continue_to(target), state='primary')]
        return rows

    def continue_to(self, target):
        if target == 'home':
            self.guided = False
        self.open_page(next(i for i, page in enumerate(PAGES) if page[0] == target))
        self.in_sidebar = False

    def page_settings(self):
        rows = [row for row in setting_rows(self.get)[self.page_id] if not row.key or self.desktop.has(row.key)]

        if self.page_id == 'general' and len(self.desktop.monitors[1]) > 1:
            options = [(-1, 'Primary')] + [
                (i, f'{name} {width}×{height}') for i, (width, height, name) in enumerate(self.desktop.monitors[1])]
            rows.insert(1, Row('choice', 'Monitor', 'monitor-index', 'The screen that shows the widgets.',
                               options=options))
        if self.page_id == 'photos':
            self.add_immich_rows(rows)
        if self.page_id == 'bambu':
            ready = bool(self.get('bambu-endpoint-url').strip() and self.get('bambu-token').strip())
            rows.insert(3, Row('button', 'Test connection', state=self.task_state('bridge'), locked=not ready,
                               text=self.task_text('bridge', 'Ask the bridge if it can see the printer.'),
                               change=lambda: self.start_task('bridge', check_bridge, self.get('bambu-endpoint-url'),
                                                              self.get('bambu-token').strip())))
        return rows

    def add_immich_rows(self, rows):
        ready = bool(self.get('photos-source') != 'local' and self.get('immich-server-url').strip()
                     and self.get('immich-api-key').strip())
        state, albums = self.tasks.get('albums', ('', None))
        if state == 'ok' and self.get('immich-scope') == 'album':
            options = [('', 'Choose an album'), *albums]
            if self.get('immich-album-id') not in dict(options):
                options.append((self.get('immich-album-id'), 'Unknown album'))
            position = next(i for i, row in enumerate(rows) if row.key == 'immich-scope') + 1
            rows.insert(position, Row('choice', 'Album', 'immich-album-id', 'The album to show.',
                                      options=options, locked=not ready))
        text = f'Connected, {len(albums)} albums found.' if state == 'ok' else self.task_text(
            'albums', 'Check the address and key, and load your albums.')
        rows.append(Row('button', 'Test connection', state=self.task_state('albums'), locked=not ready, text=text,
                        change=lambda: self.start_task('albums', load_albums, self.get('immich-server-url'),
                                                       self.get('immich-api-key').strip())))

    def task_state(self, name):
        return self.tasks.get(name, ('',))[0]

    def task_text(self, name, idle):
        state, value = self.tasks.get(name, ('', None))
        return {'': idle, 'busy': 'Connecting…', 'ok': str(value), 'bad': f'Failed: {value}'}[state]

    def page_home(self):
        installed, here = self.desktop.installed, read_metadata(ROOT)
        rows = []
        if not installed:
            rows += [Row('note', line) for line in (
                'Clock, calendar, agenda, weather, photos, battery,', 'music with synced lyrics and a 3D printer monitor,',
                'right on your GNOME desktop.', '', 'This wizard installs them, then helps you set up', 'the ones you want.', '')]
            problems = [item for item in self.tasks.get('checks', ('', []))[1] or [] if item[0] == 'bad']
            rows += [Row('note', f'{title}: {detail}', state='bad') for _state, title, detail in problems]
            rows.append(Row('button', f"Install version {here.get('version-name', '?')}", state='primary',
                            text='Installs for your user only, no sudo needed.', change=self.install))
            return rows

        version = installed.get('version-name', '?')
        fresh = self.changed_files or self.desktop.loaded != version
        if not self.desktop.enabled:
            status = ('warn', 'Turned off')
        elif fresh:
            status = ('warn', 'Ready — log out and back in to load it')
        else:
            status = ('ok', 'Running')
        rows += [Row('head', 'Status'), Row('note', f'Version {version}', state='ok'),
                 Row('note', status[1], state=status[0])]
        if self.desktop.shell and self.desktop.shell.get_boolean('disable-user-extensions'):
            rows.append(Row('note', 'GNOME has all extensions switched off in the Extensions app', state='bad'))
        if self.desktop.shell:
            rows.append(Row('toggle', 'Extension enabled', text='Turn all widgets on or off in GNOME.',
                            value=self.desktop.enabled, change=self.desktop.set_enabled))
        rows.append(Row('head', 'Manage'))
        if ROOT == EXT_DIR.resolve():
            rows.append(Row('button', 'Download the latest release', text='Gets it from GitHub and keeps your settings.',
                            change=lambda: self.install(download=True)))
        else:
            rows.append(Row('button', f"Install this copy ({here.get('version-name', '?')})",
                            text=f'Replaces the installed files with {ROOT}. Settings are kept.', change=self.install))
        rows += [Row('button', 'Remove, keep settings', text='Uninstall and keep your layout and accounts.',
                     change=lambda: self.uninstall(False)),
                 Row('button', 'Remove everything', text='Uninstall and erase settings, keys and cache.',
                     state='danger', change=lambda: self.uninstall(True))]
        return rows

    def page_widgets(self):
        rows = []
        for kind, (title, default) in WIDGETS.items():
            found = [widget for widget in self.widgets() if widget['type'] == kind]
            for widget in found:
                last = widget.get('size', 'small')
                size = (widget.get('width'), widget.get('height'))
                custom = size not in (SIZES.get(last), (None, None))
                rows.append(self.widget_row(title, 'off' if widget.get('hidden') else last, widget['id'], kind, last,
                                            f'{size[0]:.0f}×{size[1]:.0f}' if custom and None not in size else ''))
            if not found:
                rows.append(self.widget_row(title, 'off', None, kind, default))
        rows += [Row('note', ''), Row('button', 'Tidy up', text='Line up all widgets from the top right without overlaps.',
                                      change=self.tidy_widgets),
                 Row('button', 'Reset layout', text='Back to the default widgets and positions.', change=self.reset_layout)]
        return rows

    def widget_row(self, title, size, widget_id, kind, last_size, custom=''):
        return Row('choice', title, value=size, state=custom, last_size=last_size, widget_id=widget_id,
                   text='←/→ picks the size, Space turns it on or off. Drag it in GNOME to move it.',
                   options=(('off', 'Off'), ('small', 'Small'), ('medium', 'Medium'), ('large', 'Large')),
                   change=lambda choice: self.change_widget(widget_id, kind, choice))

    def change_widget(self, widget_id, kind, choice):
        widgets, (monitor, gap) = self.widgets(), self.geometry()
        widget = next((item for item in widgets if item['id'] == widget_id), None)
        taken = [widget_rect(item, monitor, gap) for item in widgets if item is not widget and not item.get('hidden')]
        if widget is None:
            if choice != 'off':
                widgets.append(new_widget(kind, choice, free_spot(SIZES[choice], taken, monitor, gap)))
        elif choice == 'off':
            widget['hidden'] = True
        else:
            if choice != widget.get('size'):
                set_size(widget, choice, monitor, gap)
            widget['hidden'] = False
            rect = widget_rect(widget, monitor, gap)
            if any(overlaps(rect, other) for other in taken):
                place(widget, free_spot(rect[2:], taken, monitor, gap))
        self.save_widgets(widgets)

    def tidy_widgets(self):
        widgets = self.widgets()
        tidy(widgets, *self.geometry())
        self.save_widgets(widgets)

    def reset_layout(self):
        if self.confirm('Reset the layout?', 'Every widget position, size and extra widget is replaced by the defaults.',
                        'Reset'):
            self.desktop.reset('layout-json')

    def page_calendar(self):
        state, value = self.tasks.get('calendars', ('', None))
        if not state:
            self.start_task('calendars', load_calendars)
        if state == 'bad':
            return [Row('note', 'Calendars are not available', state='bad'), Row('note', value),
                    Row('button', 'Try again', text='See System check for the packages to install.',
                        change=lambda: self.start_task('calendars', load_calendars))]
        if state != 'ok':
            return [Row('note', 'Loading calendars…')]
        if not value:
            return [Row('note', 'No calendars found. Add one in GNOME Calendar or Evolution.', state='warn')]

        stored = self.get('calendar-sources')
        chosen = {uid for uid, _name, _holiday in value if not stored or uid in stored}

        def change(uid, on):
            active = [item[0] for item in value if (on if item[0] == uid else item[0] in chosen)]
            self.desktop.set('calendar-sources', [] if len(active) == len(value) else active)

        return [Row('head', 'Shown calendars')] + [
            Row('toggle', name, value=uid in chosen, change=lambda on, uid=uid: change(uid, on),
                text=('Public holidays. ' if holiday else '') + 'Turning every calendar off shows all of them.')
            for uid, name, holiday in value]

    def page_check(self):
        state, value = self.tasks.get('checks', ('', None))
        rows = [Row('note', 'Checking…')] if state != 'ok' else [
            Row('note', f'{title:<21}{detail}', state=mark) for mark, title, detail in value]
        return rows + [Row('note', ''), Row('button', 'Check again', text='Run after installing a missing package.',
                                            change=lambda: self.start_task('checks', system_checks))]

    # Row values

    def value_of(self, row):
        return self.get(row.key) if row.key else row.value

    def apply(self, row, value):
        if row.change:
            row.change(value)
        elif not self.desktop.set(row.key, value):
            self.message = (f'{row.label} could not be saved', 'bad')
            return
        # A result belongs to the address and key it was made with.
        if row.key in ('immich-server-url', 'immich-api-key'):
            self.tasks.pop('albums', None)
        if row.key in ('bambu-endpoint-url', 'bambu-token'):
            self.tasks.pop('bridge', None)

    def nudge(self, row, direction):
        value = self.value_of(row)
        if row.kind == 'toggle':
            self.apply(row, direction > 0)
        elif row.kind == 'int':
            number = max(row.low, min(row.high, round(value / row.scale) + direction * row.step))
            self.apply(row, number * row.scale)
        elif row.kind == 'choice':
            values = [option[0] for option in row.options]
            index = values.index(value) if value in values else 0
            self.apply(row, values[(index + direction) % len(values)])

    def activate(self, row, space=False):
        if row.kind == 'button':
            row.change()
        elif row.kind == 'toggle':
            self.apply(row, not self.value_of(row))
        elif row.kind == 'choice' and space and self.page_id == 'widgets':
            self.apply(row, 'off' if row.value != 'off' else row.last_size)
        elif row.kind == 'choice':
            self.nudge(row, 1)
        elif row.kind == 'int':
            self.edit_number(row)
        else:
            text = self.prompt(row.label, self.get(row.key), row.help, row.kind == 'secret', row.check)
            if text is not None:
                self.apply(row, text if row.key == 'bambu-offline-caption' else text.strip())

    def edit_number(self, row):
        def check(text):
            valid = re.fullmatch(r'-?\d{1,6}', text) and row.low <= int(text) <= row.high
            return '' if valid else f'Enter a number from {row.low} to {row.high}'

        text = self.prompt(row.label, str(round(self.value_of(row) / row.scale)),
                           f'{row.low} to {row.high} {row.unit}', False, check)
        if text is not None:
            self.apply(row, int(text) * row.scale)

    # Dialogs

    def dialog(self, title, text, height):
        """Draw a centred window and return its (y, x, inner width)."""
        rows, columns = self.screen.getmaxyx()
        width = min(64, columns - 4)
        lines = textwrap.wrap(text, width - 6) or ['']
        total = min(rows, len(lines) + height)
        y, x = max(0, (rows - total) // 2), (columns - width) // 2
        for line in range(y, y + total):
            self.put(line, x, ' ' * width)
        self.box(y, x, total, width, self.attrs['accent'])
        self.put(y, x + 2, f' {title} ', self.attrs['accent'] | curses.A_BOLD, width - 4)
        for number, line in enumerate(lines):
            self.put(y + 2 + number, x + 3, line)
        return y + 2 + len(lines), x + 3, width - 6

    def read_key(self):
        try:
            return self.screen.get_wch()
        except curses.error:
            return None

    def confirm(self, title, text, action):
        yes = False
        while True:
            self.draw()
            y, x, _width = self.dialog(title, text, 5)
            self.put(y + 1, x, '  Cancel  ', self.attrs['chip'] if not yes else self.attrs['dim'])
            self.put(y + 1, x + 12, f'  {action}  ', self.attrs['chip'] if yes else self.attrs['dim'])
            self.screen.refresh()
            key = self.read_key()
            if key in (curses.KEY_LEFT, curses.KEY_RIGHT, '\t', 'h', 'l'):
                yes = not yes
            elif key in ('\n', '\r', curses.KEY_ENTER):
                return yes
            elif key in ('\x1b', 'q', 'n'):
                return False

    def prompt(self, title, text, hint, secret, check):
        """Edit one line of text; None when cancelled."""
        cursor, revealed, error = len(text), not secret, ''
        while True:
            self.draw()
            y, x, width = self.dialog(title, hint, 8)
            shown = text if revealed else '•' * len(text)
            start = 0
            while text_width(shown[start:cursor]) > width - 3:
                start += 1
            self.put(y + 1, x, ' ' * width, self.attrs['select'])
            self.put(y + 1, x + 1, shown[start:], self.attrs['select'], width - 2)
            self.put(y + 3, x, error or 'Enter save   Esc cancel   Ctrl+U clear' + ('   Tab show' if secret else ''),
                     self.attrs['bad' if error else 'dim'], width)
            curses.curs_set(1)
            self.screen.move(min(y + 1, self.screen.getmaxyx()[0] - 1), x + 1 + text_width(shown[start:cursor]))
            self.screen.refresh()
            key = self.read_key()
            curses.curs_set(0)
            if key is None:
                continue
            error = ''
            if key in ('\n', '\r', curses.KEY_ENTER):
                error = check(text.strip()) if check else ''
                if not error:
                    return text
            elif key == '\x1b':
                return None
            elif key == '\t' and secret:
                revealed = not revealed
            elif key == '\x15':
                text, cursor = '', 0
            elif key in (curses.KEY_BACKSPACE, '\x7f', '\b'):
                text, cursor = text[:max(0, cursor - 1)] + text[cursor:], max(0, cursor - 1)
            elif key == curses.KEY_DC:
                text = text[:cursor] + text[cursor + 1:]
            elif key == curses.KEY_LEFT:
                cursor = max(0, cursor - 1)
            elif key == curses.KEY_RIGHT:
                cursor = min(len(text), cursor + 1)
            elif key in (curses.KEY_HOME, '\x01'):
                cursor = 0
            elif key in (curses.KEY_END, '\x05'):
                cursor = len(text)
            elif isinstance(key, str) and key.isprintable():
                text, cursor = text[:cursor] + key + text[cursor:], cursor + 1

    # Drawing

    def draw(self):
        self.screen.erase()
        self.areas = []
        height, width = self.screen.getmaxyx()
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            self.put(0, 0, f'Make the window at least {MIN_WIDTH}×{MIN_HEIGHT}')
            return
        if self.job:
            self.draw_header(width)
            self.draw_job(height, width)
            return

        rows = self.rows()
        choices = [i for i, row in enumerate(rows) if row.selectable]
        if choices and self.selected not in choices:
            self.selected = min(choices, key=lambda i: abs(i - self.selected))
        wide = width >= SIDEBAR_MIN_WIDTH
        self.draw_header(width)
        left = SIDEBAR_WIDTH + 3 if wide else 2
        if wide:
            self.draw_sidebar(height)
        self.draw_content(rows, left, width, height)
        self.draw_footer(rows, height, width)

    def draw_header(self, width):
        x = 2
        for number, char in enumerate('◆ Desktop Widget'):
            self.put(0, x, char, self.attrs[f't{min(5, number // 3)}'] | curses.A_BOLD)
            x += 1
        installed = self.desktop.installed.get('version-name')
        status = f'● {installed}' if installed else '○ not installed'
        self.put(0, width - len(status) - 2, status,
                 self.attrs['ok' if installed and self.desktop.enabled else 'warn' if installed else 'dim'])
        self.put(1, 0, '─' * (width - 1), self.attrs['dim'])

    def draw_sidebar(self, height):
        guided = self.guided_pages() if self.guided and self.desktop.settings else []
        for index, (page, icon, title, _text) in enumerate(PAGES):
            y = 3 + index
            current = index == self.page
            attr = curses.A_BOLD if current else 0
            if self.locked(index) or (guided and page not in guided and page != 'home'):
                attr = self.attrs['dim']
            if current:
                attr = self.attrs['chip'] if self.in_sidebar else self.attrs['accent'] | curses.A_BOLD
            if guided and page in guided and index < self.page:
                icon = '✓'
            self.put(y, 1, f' {icon}  {title}'.ljust(SIDEBAR_WIDTH - 1), attr)
            self.areas.append((y, 1, SIDEBAR_WIDTH, lambda index=index: self.open_page(index)))
        for y in range(2, height - 4):
            self.put(y, SIDEBAR_WIDTH, '│', self.attrs['dim'])

    def draw_content(self, rows, left, width, height):
        _page, _icon, title, text = PAGES[self.page]
        guided = self.guided_pages() if self.guided and self.desktop.settings else []
        if self.page_id in guided:
            text = f'Step {guided.index(self.page_id) + 1} of {len(guided)} · {text}'
        self.put(2, left, title, curses.A_BOLD)
        self.put(2, left + len(title) + 2, text, self.attrs['dim'])
        top, bottom = 4, height - 4
        room = bottom - top

        if self.page_id == 'widgets':
            canvas = min(width - left - 41, 46)
            if canvas >= 24:
                self.draw_preview(top, width - canvas - 2, canvas, room)
                width -= canvas + 3
            elif room > len(rows) + 6:
                self.draw_preview(top + len(rows) + 1, left, min(46, width - left - 2), room - len(rows) - 1)

        if self.selected < self.scroll + 1:
            self.scroll = max(0, self.selected - 1)
        elif self.selected >= self.scroll + room:
            self.scroll = self.selected - room + 1
        self.scroll = max(0, min(self.scroll, len(rows) - room))

        for index in range(self.scroll, min(len(rows), self.scroll + room)):
            y = top + index - self.scroll
            self.draw_row(rows[index], y, left, width - left - 2, index == self.selected and not self.in_sidebar)
            if rows[index].selectable:
                self.areas.append((y, left, width - 2, lambda index=index: self.click_row(index)))
        if self.scroll > 0:
            self.put(top - 1, width - 3, '▲', self.attrs['dim'])
        if self.scroll + room < len(rows):
            self.put(bottom, width - 3, '▼', self.attrs['dim'])

    def draw_row(self, row, y, x, width, selected):
        if row.kind == 'head':
            self.put(y, x, row.label.upper(), self.attrs['accent'] | curses.A_BOLD, width)
            return
        if row.kind == 'note':
            if row.state:
                self.put(y, x, MARKS[row.state], self.attrs[row.state] | curses.A_BOLD)
            self.put(y, x + (2 if row.state else 0), row.label, 0, width - 2)
            return

        base = self.attrs['select'] if selected else self.attrs['dim'] if row.locked else 0
        if selected:
            self.put(y, x, ' ' * width, base)
        self.put(y, x, '▌' if selected else ' ', base)

        if row.kind == 'button':
            mark = {'busy': SPINNER[int(time.time() * 10) % len(SPINNER)], 'ok': '✓', 'bad': '✗'}.get(row.state, '›')
            colour = {'primary': 'accent', 'danger': 'bad', 'ok': 'ok', 'bad': 'bad'}.get(row.state)
            attr = base if selected or row.locked or not colour else self.attrs[colour]
            self.put(y, x + 2, f'{mark} {row.label}', attr | (curses.A_BOLD if not row.locked else 0), width - 3)
            return

        value, attr = self.describe(row, max(8, width // 2 - 2))
        self.put(y, x + 2, row.label, base, width - text_width(value) - 5)
        self.put(y, x + width - text_width(value) - 1, value, base if selected or row.locked else attr)

    def describe(self, row, room):
        value = self.value_of(row)
        if row.kind == 'toggle':
            return ('on  ━━●', self.attrs['ok']) if value else ('off ●━━', self.attrs['dim'])
        if row.kind == 'int':
            number = round(value / row.scale)
            text = f'{number} {row.unit}'
            if room >= 24:
                filled = round((max(row.low, min(row.high, number)) - row.low) / (row.high - row.low) * 11)
                text = '━' * filled + '●' + '─' * (11 - filled) + text.rjust(9)
            return text, self.attrs['accent']
        if row.kind == 'choice':
            label = dict(row.options).get(value, value)
            text = clip(f'{label} {row.state}'.strip(), room - 4)
            return f'‹ {text} ›', self.attrs['dim' if value == 'off' else 'accent']
        if not value:
            return 'not set', self.attrs['dim']
        return ('••••••••' if row.kind == 'secret' else clip(value, room)), self.attrs['accent']

    def draw_preview(self, y, x, width, room):
        """A small map of the desktop with the visible widgets."""
        monitor, gap = self.geometry()
        height = min(room, max(5, round((width - 2) * monitor[1] / monitor[0] / 2) + 2))
        if height < 5:
            return
        self.box(y, x, height, width)
        self.put(y, x + 2, f' {monitor[0]}×{monitor[1]} ', self.attrs['dim'])
        selected = self.rows()[self.selected] if not self.in_sidebar else None
        for widget in self.widgets():
            if widget.get('hidden'):
                continue
            left, top, w, h = widget_rect(widget, monitor, gap)
            x0 = x + 1 + max(0, min(width - 5, round(left / monitor[0] * (width - 2))))
            y0 = y + 1 + max(0, min(height - 3, round(top / monitor[1] * (height - 2))))
            x1 = min(x + width - 1, max(x0 + 3, x + 1 + round((left + w) / monitor[0] * (width - 2)) - 1))
            y1 = min(y + height - 1, max(y0 + 1, y + 1 + round((top + h) / monitor[1] * (height - 2))))
            active = selected is not None and selected.widget_id == widget['id']
            attr = self.attrs['chip'] if active else self.attrs[f"t{list(WIDGETS).index(widget['type']) % 6}"] | curses.A_REVERSE
            for line in range(y0, y1):
                self.put(line, x0, ' ' * (x1 - x0), attr)
            self.put((y0 + y1 - 1) // 2, x0, clip(WIDGETS[widget['type']][0], x1 - x0).center(x1 - x0), attr)

    def draw_footer(self, rows, height, width):
        self.put(height - 4, 0, '─' * (width - 1), self.attrs['dim'])
        text, attr = self.message
        if not text and not self.in_sidebar and self.selected < len(rows):
            text, attr = rows[self.selected].help, 'dim'
            attr = rows[self.selected].state if rows[self.selected].state in ('ok', 'bad') else attr
        for number, line in enumerate(textwrap.wrap(clip(text, 400), width - 4)[:2]):
            self.put(height - 3 + number, 2, line, self.attrs[attr])
        if self.in_sidebar:
            hints = '↑↓ page   Enter open   Q quit'
        else:
            hints = '↑↓ move   ←→ change   Enter select   R default   Tab menu   PgUp/PgDn page   Q quit'
        if width < len(hints) + 4:
            hints = '↑↓ move  ←→ change  Enter  R default  PgDn page  Q'
        self.put(height - 1, 2, hints, self.attrs['dim'])

    def draw_job(self, height, width):
        job = self.job
        if job['code'] is None:
            self.put(3, 3, f"{SPINNER[int(time.time() * 10) % len(SPINNER)]} {job['title']}…",
                     self.attrs['accent'] | curses.A_BOLD)
        elif job['code'] == 0:
            self.put(3, 3, '✓ Done', self.attrs['ok'] | curses.A_BOLD)
        else:
            self.put(3, 3, f"✗ {job['title']} failed", self.attrs['bad'] | curses.A_BOLD)
        self.box(5, 2, height - 8, width - 4)
        lines = [part for line in job['lines'] for part in textwrap.wrap(clip(line, 1000), width - 9) or ['']]
        for number, line in enumerate(lines[-(height - 10):]):
            self.put(6 + number, 4, line, self.attrs['dim'])
        if job['code'] is not None:
            self.put(height - 2, 3, ' Press Enter to continue ', self.attrs['chip'])
            self.areas.append((height - 2, 0, width, self.close_job))

    # Input

    def close_job(self):
        succeeded, self.job = self.job['code'] == 0, None
        self.selected = self.scroll = 0
        if self.guided and succeeded and self.desktop.settings:
            self.continue_to('widgets')

    def open_page(self, index):
        index %= len(PAGES)
        self.message = ('Install Desktop Widget first', 'warn') if self.locked(index) else ('', 'dim')
        if not self.locked(index):
            self.page, self.selected, self.scroll = index, 0, 0

    def turn_page(self, direction):
        index = self.page + direction
        while self.locked(index % len(PAGES)):
            index += direction
        self.open_page(index)

    def click_row(self, index):
        again, self.in_sidebar = self.selected == index and not self.in_sidebar, False
        self.selected = index
        row = self.rows()[index]
        if not row.locked and (again or row.kind in ('button', 'toggle')):
            self.activate(row)

    def handle(self, key):
        if self.job:
            if self.job['code'] is not None and key in ('\n', '\r', ' ', '\x1b', 'q', curses.KEY_ENTER):
                self.close_job()
            elif key == curses.KEY_MOUSE:
                self.click()
            return

        self.message = ('', 'dim')
        rows = self.rows()
        row = rows[self.selected] if self.selected < len(rows) and rows[self.selected].selectable else None

        if key in ('q', 'Q'):
            self.running = False
        elif key == curses.KEY_MOUSE:
            self.click()
        elif key in (curses.KEY_NPAGE, curses.KEY_PPAGE):
            self.turn_page(1 if key == curses.KEY_NPAGE else -1)
        elif key in ('\t', curses.KEY_BTAB) or (key == '\x1b' and not self.in_sidebar):
            self.in_sidebar = not self.in_sidebar and self.screen.getmaxyx()[1] >= SIDEBAR_MIN_WIDTH
        elif self.in_sidebar:
            if key in (curses.KEY_UP, 'k', curses.KEY_DOWN, 'j'):
                self.turn_page(-1 if key in (curses.KEY_UP, 'k') else 1)
            elif key in ('\n', '\r', ' ', curses.KEY_ENTER, curses.KEY_RIGHT, 'l'):
                self.in_sidebar = False
        elif key in (curses.KEY_UP, 'k', curses.KEY_DOWN, 'j'):
            self.move(rows, -1 if key in (curses.KEY_UP, 'k') else 1)
        elif row is None:
            return
        elif row.locked:
            self.message = ('Not available with the current settings', 'warn')
        elif key in (curses.KEY_LEFT, 'h', curses.KEY_RIGHT, 'l'):
            self.nudge(row, -1 if key in (curses.KEY_LEFT, 'h') else 1)
        elif key in ('\n', '\r', ' ', curses.KEY_ENTER):
            self.activate(row, space=key == ' ')
        elif key in ('r', 'R') and row.key:
            self.desktop.reset(row.key)
            self.message = (f'{row.label} is back to its default', 'ok')

    def move(self, rows, direction):
        choices = [i for i, row in enumerate(rows) if row.selectable]
        if choices:
            position = choices.index(self.selected) if self.selected in choices else 0
            self.selected = choices[(position + direction) % len(choices)]

    def click(self):
        try:
            _id, x, y, _z, button = curses.getmouse()
        except curses.error:
            return
        if button & (curses.BUTTON4_PRESSED | getattr(curses, 'BUTTON5_PRESSED', 0)):
            if not self.job:
                self.move(self.rows(), -1 if button & curses.BUTTON4_PRESSED else 1)
            return
        for area_y, x0, x1, action in reversed(self.areas):
            if y == area_y and x0 <= x < x1:
                action()
                return

    def run(self):
        self.start_task('checks', system_checks)
        while self.running:
            self.desktop.poll()
            self.collect_results()
            self.draw()
            self.screen.refresh()
            if self.page_id == 'check' and not self.tasks.get('checks'):
                self.start_task('checks', system_checks)
            busy = self.job or any(state == 'busy' for state, _value in self.tasks.values())
            self.screen.timeout(100 if busy else 1000)
            key = self.read_key()
            if key is not None and key != curses.KEY_RESIZE:
                self.handle(key)


def main():
    locale.setlocale(locale.LC_ALL, '')
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print('The wizard needs an interactive terminal.', file=sys.stderr)
        return 1
    if 'utf' not in locale.getpreferredencoding().lower():
        print('The wizard needs a UTF-8 terminal, for example: LC_ALL=C.UTF-8', file=sys.stderr)
        return 1
    try:
        desktop = Desktop()
    except ImportError:
        print('The wizard needs PyGObject: ' + package_hint('python3-gi', 'python3-gobject', 'python-gobject'),
              file=sys.stderr)
        return 1

    curses.set_escdelay(25)
    app = None

    def start(screen):
        nonlocal app
        app = App(screen, desktop)
        app.run()

    try:
        curses.wrapper(start)
    except KeyboardInterrupt:
        pass

    if app and app.changed_files and desktop.installed:
        print('Desktop Widget is installed. Log out and back in to load it.')
        print(f'Open this wizard again with: python3 {EXT_DIR}/tools/wizard.py')
    return 0


if __name__ == '__main__':
    sys.exit(main())
