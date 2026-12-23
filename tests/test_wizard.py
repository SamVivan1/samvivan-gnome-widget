"""Run with: python3 -m unittest tests/test_wizard.py"""
import json
import re
import sys
import threading
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'tools'))

import wizard  # noqa: E402

MONITOR = (1920, 1080, 'Test')


class LayoutTest(unittest.TestCase):
    def assert_apart(self, widgets, monitor=MONITOR, gap=14):
        rects = [wizard.widget_rect(widget, monitor, gap) for widget in widgets]
        for i, rect in enumerate(rects):
            self.assertGreaterEqual(rect[0], gap)
            self.assertLessEqual(rect[0] + rect[2], monitor[0] - gap)
            for other in rects[i + 1:]:
                self.assertFalse(wizard.overlaps(rect, other), (rect, other))

    def test_adding_every_widget_leaves_no_overlap(self):
        widgets = wizard.default_layout(MONITOR, 14, 20)
        for kind in ('bambu', 'media'):
            taken = [wizard.widget_rect(widget, MONITOR, 14) for widget in widgets]
            widgets.append(wizard.new_widget(kind, 'medium', wizard.free_spot((454, 220), taken, MONITOR, 14)))
        self.assert_apart(widgets)
        self.assertEqual(len({widget['id'] for widget in widgets}), 8)

    def test_tidy_ignores_hidden_widgets(self):
        widgets = [wizard.new_widget(kind, 'medium', (30, 90)) for kind in wizard.WIDGETS]
        widgets[2]['hidden'] = True
        wizard.tidy(widgets, MONITOR, 14)
        self.assert_apart([widget for widget in widgets if not widget['hidden']])
        self.assertEqual((widgets[2]['x'], widgets[2]['y']), (30, 90))

    def test_full_screen_still_gives_a_visible_place(self):
        self.assertEqual(wizard.free_spot((454, 454), [(0, 0, 800, 600)], (800, 600, ''), 14), (14, 46))

    def test_resizing_keeps_the_place_and_drops_old_fractions(self):
        widget = {**wizard.new_widget('clock', 'small', (0, 0)), 'fx': 1, 'fy': 0}
        wizard.set_size(widget, 'large', MONITOR, 14)
        self.assertEqual((widget['x'], widget['y'], widget['width'], widget['height']), (1686, 46, 454, 454))
        self.assertNotIn('fx', widget)

    def test_parse_layout(self):
        self.assertIsNone(wizard.parse_layout(''))
        self.assertIsNone(wizard.parse_layout('[]'))
        self.assertEqual(wizard.parse_layout('{"widgets":[]}'), [])
        kept = wizard.parse_layout(json.dumps({'widgets': [{'id': 'a', 'type': 'clock'}, {'id': 'b', 'type': 'x'}, 3]}))
        self.assertEqual([widget['id'] for widget in kept], ['a'])


class CatalogTest(unittest.TestCase):
    """The wizard repeats values of the extension, so they must stay equal."""

    def test_widgets_match_the_catalog(self):
        source = (REPO / 'lib/widgetCatalog.js').read_text(encoding='utf-8')
        sizes = dict(re.findall(r"^\t(\w+): '(small|medium|large)',$", source, re.M))
        labels = dict(re.findall(r"^\t\t(\w+): _\('([^']+)'\),$", source, re.M))
        dimensions = {name: (int(w), int(h)) for name, w, h in
                      re.findall(r'^\t(\w+): \[(\d+), (\d+)\],$', source, re.M)}
        self.assertEqual({kind: item[1] for kind, item in wizard.WIDGETS.items()}, sizes)
        self.assertEqual({kind: item[0] for kind, item in wizard.WIDGETS.items()}, labels)
        self.assertEqual(wizard.SIZES, dimensions)

    def test_every_setting_fits_the_schema(self):
        schema = ET.parse(REPO / f'schemas/{wizard.SCHEMA}.gschema.xml')
        keys = {key.get('name'): key for key in schema.iter('key')}

        def default(name):
            text = keys[name].findtext('default')
            return {'b': lambda: text == 'true', 'i': lambda: int(text)}.get(
                keys[name].get('type'), lambda: text.strip("'"))()

        shown = {'layout-json', 'monitor-index', 'immich-album-id', 'calendar-sources'}  # rows built by the App
        for rows in wizard.setting_rows(default).values():
            for row in (row for row in rows if row.key):
                key = keys[row.key]
                shown.add(row.key)
                kinds = {'toggle': 'b', 'int': 'i'}
                self.assertEqual(kinds.get(row.kind, 's'), key.get('type'), row.key)
                limits = key.find('range')
                if limits is not None:
                    self.assertGreaterEqual(row.low * row.scale, int(limits.get('min')), row.key)
                    self.assertLessEqual(row.high * row.scale, int(limits.get('max')), row.key)
                if row.options:
                    self.assertIn(default(row.key), dict(row.options), row.key)
                    choices = {choice.get('value') for choice in key.iter('choice')}
                    self.assertTrue(not choices or set(dict(row.options)) == choices, row.key)
        self.assertEqual(shown, set(keys))


class TextTest(unittest.TestCase):
    def test_clip_counts_cells_and_drops_control_characters(self):
        self.assertEqual(wizard.clip('a\x1b[31mb\n', 20), 'a[31mb ')
        self.assertEqual(wizard.clip('日本語', 5), '日本…')
        self.assertEqual(wizard.clip('abc', 3), 'abc')

    def test_validation(self):
        for good in ('', 'photos.example.com', 'http://10.0.0.2:2283/'):
            self.assertEqual(wizard.url_error(good), '', good)
        for bad in ('http://', 'a b', 'https://host:port'):
            self.assertTrue(wizard.url_error(bad), bad)
        self.assertEqual(wizard.color_error('#3584e4'), '')
        self.assertTrue(wizard.color_error('blue'))


class Server(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        self.seen.append((self.server.server_port, self.path, self.headers.get('x-api-key')))
        target = getattr(self.server, 'redirect', None)
        if target:
            self.send_response(302)
            self.send_header('Location', target)
            self.end_headers()
            return
        if self.path == '/health':
            allowed = self.headers.get('Authorization') == 'Bearer good'
            self.send_response(200 if allowed else 401)
            self.end_headers()
            self.wfile.write(b'{"connected": true}')
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'[{"id": "1", "albumName": "Trip", "assetCount": 3}, {"albumName": "no id"}]')

    def log_message(self, *args):
        pass


class NetworkTest(unittest.TestCase):
    def serve(self):
        server = HTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f'http://127.0.0.1:{server.server_port}'

    def test_albums_and_bridge(self):
        _server, url = self.serve()
        self.assertEqual(wizard.load_albums(url + '/', 'key'), [('1', 'Trip (3)')])
        self.assertEqual(wizard.check_bridge(url, 'good'), 'Bridge reachable, printer connected')
        with self.assertRaisesRegex(ValueError, '401'):
            wizard.check_bridge(url, 'wrong')

    def test_the_key_is_never_sent_to_another_origin(self):
        other, other_url = self.serve()
        server, url = self.serve()
        server.redirect = f'{other_url}/steal'
        with self.assertRaises(urllib.error.URLError):
            wizard.load_albums(url, 'secret')
        self.assertNotIn(other.server_port, [port for port, _path, _key in Server.seen])


if __name__ == '__main__':
    unittest.main()
