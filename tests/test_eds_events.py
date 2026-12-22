"""Run with the system Python: python3 -m unittest tests/test_eds_events.py"""
import os
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

import eds_events as eds  # noqa: E402

LOAD_ERROR = eds.load_eds()
START = 1767200000  # 2025-12-31
END = 1769900000  # 2026-01-31


def component(*lines):
    return eds.ECal.Component.new_from_string(
        '\r\n'.join(['BEGIN:VEVENT', 'UID:x', *lines, 'SUMMARY:s', 'END:VEVENT', '']))


def starts(*components, start=START, end=END):
    return sorted(datetime.fromtimestamp(row[1]).strftime('%m-%d %H:%M')
                  for row in eds.expand_components(list(components), start, end))


@unittest.skipIf(LOAD_ERROR and not os.environ.get('CI'), f'EDS bindings missing: {LOAD_ERROR}')
class EdsEventsTest(unittest.TestCase):
    def setUp(self):
        self.set_zone('Asia/Jakarta')

    def set_zone(self, zone):
        os.environ['TZ'] = zone
        time.tzset()

    def test_every_time_zone_form_gives_the_same_local_time(self):
        for line in ('DTSTART;TZID=Asia/Jakarta:20260105T090000',
                     'DTSTART;TZID=/freeassociation.sourceforge.net/Asia/Jakarta:20260105T090000',
                     'DTSTART;TZID=/freeassociation.sourceforge.net/Tzfile/Asia/Jakarta:20260105T090000',
                     'DTSTART:20260105T090000',
                     'DTSTART:20260105T020000Z'):
            self.assertEqual(starts(component(line)), ['01-05 09:00'], line)

    def test_foreign_zone_is_converted(self):
        self.assertEqual(
            starts(component('DTSTART;TZID=America/Argentina/Buenos_Aires:20260105T090000')),
            ['01-05 19:00'])

    def test_all_day_is_one_local_day_in_any_zone(self):
        for zone in ('Asia/Jakarta', 'America/New_York', 'UTC'):
            self.set_zone(zone)
            row = eds.occurrences(component('DTSTART;VALUE=DATE:20260105'), START, END)[0]
            self.assertEqual([datetime.fromtimestamp(ts).isoformat() for ts in row[:2]],
                             ['2026-01-05T00:00:00', '2026-01-06T00:00:00'], zone)

    def test_all_day_series_stays_on_midnight_across_dst(self):
        self.set_zone('America/New_York')
        rows = eds.occurrences(
            component('DTSTART;VALUE=DATE:20260307', 'RRULE:FREQ=DAILY;COUNT=3'),
            1772000000, 1775000000)
        self.assertEqual(len(rows), 3)
        for row in rows:
            for ts in row[:2]:
                self.assertEqual(datetime.fromtimestamp(ts).hour, 0)

    def test_moved_and_cancelled_instances_replace_the_original(self):
        zone = 'TZID=Asia/Jakarta'
        series = component(f'DTSTART;{zone}:20260105T090000', 'RRULE:FREQ=DAILY;COUNT=4')
        moved = component(f'DTSTART;{zone}:20260106T150000', f'RECURRENCE-ID;{zone}:20260106T090000')
        cancelled = component(f'DTSTART;{zone}:20260107T090000',
                              f'RECURRENCE-ID;{zone}:20260107T090000', 'STATUS:CANCELLED')
        self.assertEqual(starts(series, moved, cancelled),
                         ['01-05 09:00', '01-06 15:00', '01-08 09:00'])

    def test_exdate_is_skipped(self):
        self.assertEqual(
            starts(component('DTSTART;TZID=Asia/Jakarta:20260105T090000',
                             'RRULE:FREQ=DAILY;COUNT=3', 'EXDATE;TZID=Asia/Jakarta:20260106T090000')),
            ['01-05 09:00', '01-07 09:00'])


if __name__ == '__main__':
    unittest.main()
