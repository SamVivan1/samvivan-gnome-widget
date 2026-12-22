#!/usr/bin/env python3
"""Read calendar events from Evolution Data Server and print JSON.

Usage:
    eds_events.py <start-epoch> <end-epoch> [--sources=uid1,uid2]

Output (stdout, single line JSON):
    {
      "ok": true,
      "events": [
        {"id", "summary", "start", "end", "allDay",
         "sourceUid", "sourceName", "sourceColor", "holiday"}
      ],
      "sources": [
        {"uid", "name", "color", "holiday", "enabled"}
      ]
    }

All times are unix epoch seconds. Floating events use the local time zone, and
all-day events run from local midnight to local midnight.
This runs in a separate process on purpose: importing EDS inside gnome-shell
crashes the shell when the GObject references are finalized.
"""

import json
import re
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HOLIDAY_RE = re.compile(r'holiday|libur|cuti|festiv|feriado|feri', re.IGNORECASE)
RECURRENCE_CAP = 10000

ECal = None
EDataServer = None
ICalGLib = None


def load_eds():
    """Import the EDS introspection bindings, returning an error string or None."""
    global ECal, EDataServer, ICalGLib

    try:
        import gi

        gi.require_version('EDataServer', '1.2')
        gi.require_version('ECal', '2.0')
        gi.require_version('ICalGLib', '3.0')

        from gi.repository import ECal as _ECal
        from gi.repository import EDataServer as _EDataServer
        from gi.repository import ICalGLib as _ICalGLib

        ECal = _ECal
        EDataServer = _EDataServer
        ICalGLib = _ICalGLib
        return None
    except Exception as error:
        return str(error)


def parse_args(argv):
    start = end = None
    sources = None
    list_sources = False

    for arg in argv:
        if arg.startswith('--sources='):
            raw = arg.split('=', 1)[1].strip()
            sources = {uid for uid in raw.split(',') if uid}
        elif arg == '--list-sources':
            list_sources = True
        elif start is None:
            start = int(arg)
        elif end is None:
            end = int(arg)

    if not list_sources:
        if start is None or end is None:
            raise SystemExit('usage: eds_events.py <start-epoch> <end-epoch> [--sources=...]')
    elif start is None:
        start = 0

    return start, end, sources, list_sources


def text_value(component_text):
    if component_text is None:
        return ''

    try:
        return component_text.get_value() or ''
    except Exception:
        return str(component_text)


def component_time(component_date_time):
    if component_date_time is None:
        return None

    try:
        return component_date_time.get_value()
    except Exception:
        return None


def component_tzid(component):
    try:
        return component.get_dtstart().get_tzid() or None
    except Exception:
        return None


def zone_for(tzid):
    """ZoneInfo for a TZID, or None when it holds no IANA zone name.

    Evolution prefixes the IANA name, for example
    /freeassociation.sourceforge.net/Asia/Jakarta, so try every suffix.
    """
    parts = [part for part in (tzid or '').split('/') if part]

    for index in range(len(parts)):
        try:
            return ZoneInfo('/'.join(parts[index:]))
        except Exception:
            continue

    return None


def moment_epoch(moment, tzid, client=None):
    """Unix epoch for an ICalGLib.Time.

    libecal hands back floating wall times (tzid None) even when DTSTART
    carries a TZID, and as_timet() misreads them as UTC. Interpret them in the
    declared zone, or in the local zone for dates and truly floating times.
    """
    if moment.is_date():
        return int(datetime(
            moment.get_year(), moment.get_month(), moment.get_day()).timestamp())

    if moment.is_utc():
        return moment.as_timet()

    tzid = moment.get_tzid() or tzid
    zone = zone_for(tzid)

    if zone is None and tzid and client is not None:
        # Custom names such as "SE Asia Standard Time" are defined by the
        # calendar itself.
        try:
            _ok, ical_zone = client.get_timezone_sync(tzid, None)

            if ical_zone is not None:
                return moment.as_timet_with_zone(ical_zone)
        except Exception:
            pass

    return int(datetime(
        moment.get_year(), moment.get_month(), moment.get_day(),
        moment.get_hour(), moment.get_minute(), moment.get_second(),
        tzinfo=zone).timestamp())


def recurrence_epoch(component, client=None):
    """Original start of the instance this component replaces, or None."""
    try:
        when = component.get_recurid().get_datetime()
        return moment_epoch(when.get_value(), when.get_tzid(), client)
    except Exception:
        return None


def is_cancelled(component):
    try:
        return component.get_status() == ICalGLib.PropertyStatus.CANCELLED
    except Exception:
        return False


def occurrences(component, start_epoch, end_epoch, client=None, replaced=()):
    """Yield (start, end, all_day) tuples within [start_epoch, end_epoch].

    ``replaced`` holds original start times that another component overrides.
    """
    dtstart = component_time(component.get_dtstart())

    if dtstart is None:
        return []

    tzid = component_tzid(component)
    start_ts = moment_epoch(dtstart, tzid, client)
    dtend = component_time(component.get_dtend())
    end_ts = moment_epoch(dtend, tzid, client) if dtend is not None else start_ts
    all_day = dtstart.is_date()

    if end_ts <= start_ts:
        end_ts = start_ts + (86400 if all_day else 3600)

    duration = end_ts - start_ts
    days = max(1, round(duration / 86400))

    def end_of(ts):
        # Days last 23-25 hours around DST changes, so step by date.
        if all_day:
            return int((datetime.fromtimestamp(ts) + timedelta(days=days)).timestamp())

        return ts + duration

    rules = list(component.get_rrules() or [])
    results = []

    def expand_rule(rule):
        try:
            iterator = ICalGLib.RecurIterator.new(rule, dtstart)
        except Exception:
            return

        seen = 0

        while seen < RECURRENCE_CAP:
            occurrence = iterator.next()

            if occurrence is None or occurrence.is_null_time():
                break

            ts = moment_epoch(occurrence, tzid, client)
            seen += 1

            if ts >= end_epoch:
                break

            if end_of(ts) > start_epoch:
                yield ts

    def entry_moment(entry):
        moment = component_time(entry)

        if moment is not None:
            return moment

        # RDATEs arrive as periods; EXDATEs as datetimes.
        get_start = getattr(entry, 'get_start', None)

        if callable(get_start):
            try:
                return get_start()
            except Exception:
                return None

        return None

    # Deleted and moved-away instances never render, even when the RRULE
    # still generates them.
    excluded = set(replaced)

    for entry in component.get_exdates() or []:
        moment = entry_moment(entry)

        if moment is not None:
            excluded.add(moment_epoch(moment, tzid, client))

    for rule in component.get_exrules() or []:
        excluded.update(expand_rule(rule))

    # RDATEs add standalone occurrences on top of the base instance.
    extra = []

    for entry in component.get_rdates() or []:
        moment = entry_moment(entry)

        if moment is None:
            continue

        ts = moment_epoch(moment, tzid, client)

        if ts < end_epoch and end_of(ts) > start_epoch and ts not in excluded:
            extra.append((ts, end_of(ts), all_day))

    if not rules:
        if start_ts < end_epoch and end_ts > start_epoch and start_ts not in excluded:
            results.append((start_ts, end_ts, all_day))

        return results + extra

    for rule in rules:
        for ts in expand_rule(rule):
            if ts not in excluded:
                results.append((ts, end_of(ts), all_day))

    return results + extra


def expand_components(components, start_epoch, end_epoch, client=None):
    """Yield (component, start, end, all_day), honouring moved instances.

    A moved or cancelled instance of a repeating event is a separate component
    with the same UID and a RECURRENCE-ID; the series must skip that slot.
    """
    overrides = {id(component): recurrence_epoch(component, client)
                 for component in components}
    replaced = {}

    for component in components:
        original = overrides[id(component)]

        if original is not None:
            replaced.setdefault(component.get_uid(), set()).add(original)

    for component in components:
        if is_cancelled(component):
            continue

        skip = replaced.get(component.get_uid(), ()) if overrides[id(component)] is None else ()

        for occurrence in occurrences(component, start_epoch, end_epoch, client, skip):
            yield (component, *occurrence)


def source_color(source):
    try:
        extension = source.get_extension(EDataServer.SOURCE_EXTENSION_CALENDAR)
    except Exception:
        return ''

    for getter in ('get_color',):
        try:
            value = getattr(extension, getter)()
        except Exception:
            continue

        if value:
            return value

    return ''


def is_holiday(name):
    return bool(name and HOLIDAY_RE.search(name))


def build_payload(start_epoch, end_epoch, only_sources, list_sources=False):
    registry = EDataServer.SourceRegistry.new_sync(None)
    events = []
    sources_meta = []

    for source in registry.list_sources(EDataServer.SOURCE_EXTENSION_CALENDAR):
        uid = source.get_uid()
        name = source.get_display_name() or uid

        if not source.get_enabled():
            continue

        if only_sources is not None and uid not in only_sources:
            continue

        try:
            selected = source.get_extension(EDataServer.SOURCE_EXTENSION_CALENDAR).get_selected()
        except Exception:
            selected = True

        # When the caller is not filtering, respect the calendar's own
        # "selected" flag. When filtering, take exactly what was requested.
        if only_sources is None and selected is False:
            continue

        color = source_color(source)
        holiday = is_holiday(name)

        sources_meta.append({
            'uid': uid,
            'name': name,
            'color': color,
            'holiday': holiday,
            'enabled': True,
        })

        if list_sources:
            continue

        try:
            client = ECal.Client.connect_sync(
                source, ECal.ClientSourceType.EVENTS, 5, None)
            ok, components = client.get_object_list_as_comps_sync('#t', None)
        except Exception:
            continue

        if not ok or not components:
            continue

        for component, occ_start, occ_end, all_day in expand_components(
                components, start_epoch, end_epoch, client):
            summary = text_value(component.get_summary())
            events.append({
                'id': f'{uid}:{component.get_uid()}:{occ_start}',
                'summary': summary or ('All day' if all_day else 'Untitled'),
                'start': occ_start,
                'end': occ_end,
                'allDay': all_day,
                'sourceUid': uid,
                'sourceName': name,
                'sourceColor': color,
                'holiday': holiday,
            })

    events.sort(key=lambda event: (event['start'], event['end'], event['summary']))

    return {'ok': True, 'events': events, 'sources': sources_meta}


def main():
    try:
        start_epoch, end_epoch, only_sources, list_sources = parse_args(sys.argv[1:])
    except (ValueError, SystemExit) as error:
        print(json.dumps({
            'ok': False,
            'error': f'invalid arguments: {error}',
            'events': [],
            'sources': [],
        }))
        return

    error = load_eds()

    if error is not None:
        print(json.dumps({
            'ok': False,
            'error': f'Evolution Data Server introspection unavailable: {error}',
            'events': [],
            'sources': [],
        }))
        return

    try:
        payload = build_payload(start_epoch, end_epoch, only_sources, list_sources)
    except Exception as error:
        payload = {'ok': False, 'error': str(error), 'events': [], 'sources': []}

    print(json.dumps(payload))


if __name__ == '__main__':
    sys.exit(main())
