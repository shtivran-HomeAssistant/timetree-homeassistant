"""Expansion of recurring TimeTree events into single occurrences.

TimeTree stores repetitions as iCalendar lines in the event's ``recurrences``
list, e.g. ``["RRULE:FREQ=YEARLY", "EXDATE:20250101T000000Z"]``.
This module has no Home Assistant imports so it can be tested on its own.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
import logging
import re
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

_LOGGER = logging.getLogger(__name__)

_WARNED: set[str] = set()

_UNTIL_RE = re.compile(r"UNTIL=([0-9]{8}(?:T[0-9]{6}Z?)?)", re.IGNORECASE)


@dataclass
class Occurrence:
    """One concrete occurrence of a (possibly recurring) event."""

    start: date | datetime
    end: date | datetime
    recurrence_id: str | None


def _parse_ical_value(value: str, tz: ZoneInfo) -> date | datetime:
    """Parse an iCal DATE or DATE-TIME value.

    Returns a date for DATE values and a naive wall-clock datetime in ``tz``
    for DATE-TIME values (UTC values are converted to ``tz``).
    """
    value = value.strip()
    if "T" not in value:
        return datetime.strptime(value, "%Y%m%d").date()
    if value.endswith("Z"):
        utc = datetime.strptime(value[:-1], "%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo("UTC"))
        return utc.astimezone(tz).replace(tzinfo=None)
    return datetime.strptime(value, "%Y%m%dT%H%M%S")


def _parse_value_list(line: str, tz: ZoneInfo) -> list[date | datetime]:
    """Parse the values of an EXDATE/RDATE line (``NAME;PARAMS:v1,v2``)."""
    _, _, values = line.partition(":")
    params = line.partition(":")[0].upper()
    if "TZID=" in params:
        try:
            tz = ZoneInfo(params.split("TZID=", 1)[1].split(";", 1)[0])
        except Exception:  # noqa: BLE001 - unknown tz, keep event tz
            pass
    result = []
    for value in values.split(","):
        if not value.strip():
            continue
        try:
            result.append(_parse_ical_value(value, tz))
        except ValueError:
            _LOGGER.debug("Ignoring unparsable recurrence value %r", value)
    return result


def _normalize_rrule(rule: str, tz: ZoneInfo, all_day: bool) -> str:
    """Rewrite UNTIL so it matches the naive DTSTART used for expansion.

    dateutil refuses UNTIL values whose timezone-awareness differs from DTSTART.
    """

    def repl(match: re.Match) -> str:
        parsed = _parse_ical_value(match.group(1), tz)
        if all_day:
            day = parsed if not isinstance(parsed, datetime) else parsed.date()
            return f"UNTIL={day:%Y%m%d}"
        if not isinstance(parsed, datetime):
            # Date-only UNTIL on a timed event: include the whole last day
            parsed = datetime.combine(parsed, time(23, 59, 59))
        return f"UNTIL={parsed:%Y%m%dT%H%M%S}"

    return _UNTIL_RE.sub(repl, rule)


def split_recurrences(lines: list[str] | None) -> tuple[str | None, list[str], list[str]]:
    """Split TimeTree recurrence lines into (rrule, exdate lines, rdate lines)."""
    rrule = None
    exdates: list[str] = []
    rdates: list[str] = []
    for line in lines or []:
        name = line.split(":", 1)[0].split(";", 1)[0].strip().upper()
        if name == "RRULE":
            rrule = line.split(":", 1)[1].strip()
        elif name == "EXDATE":
            exdates.append(line)
        elif name == "RDATE":
            rdates.append(line)
        else:
            _LOGGER.debug("Ignoring unknown recurrence line %r", line)
    return rrule, exdates, rdates


def expand_event(
    event: dict[str, Any],
    range_start: datetime,
    range_end: datetime,
    max_occurrences: int = 1000,
) -> list[Occurrence]:
    """Return all occurrences of ``event`` overlapping [range_start, range_end].

    ``event`` is the dict produced by ``convert_timetree_event``: ``start``/``end``
    are dates (all-day, end exclusive) or timezone-aware datetimes, ``rrule`` is
    the rule without the ``RRULE:`` prefix, ``exdates``/``rdates`` are raw lines.
    ``range_start``/``range_end`` must be timezone-aware.
    """
    start = event["start"]
    end = event["end"]
    all_day = not isinstance(start, datetime)
    tz = ZoneInfo(event.get("timezone") or "UTC")
    rrule = event.get("rrule")

    if all_day:
        local_tz = range_start.tzinfo
        r_start = range_start.astimezone(local_tz).date()
        r_end = range_end.astimezone(local_tz).date()

        def overlaps(o_start: date, o_end: date) -> bool:
            # end is exclusive; zero-length guard keeps single-day events
            return o_end > r_start and o_start <= r_end
    else:

        def overlaps(o_start: datetime, o_end: datetime) -> bool:
            return o_end >= range_start and o_start <= range_end

    if not rrule:
        return [Occurrence(start, end, None)] if overlaps(start, end) else []

    duration = end - start

    # Expand on naive wall-clock time in the event's own timezone, so that
    # e.g. a weekly 10:00 event stays at 10:00 across DST changes.
    if all_day:
        dtstart = datetime.combine(start, time())
        win_start = datetime.combine(r_start, time()) - duration
        win_end = datetime.combine(r_end, time())
    else:
        dtstart = start.astimezone(tz).replace(tzinfo=None)
        win_start = (range_start - duration).astimezone(tz).replace(tzinfo=None)
        win_end = range_end.astimezone(tz).replace(tzinfo=None)

    try:
        rule = rrulestr(_normalize_rrule(rrule, tz, all_day), dtstart=dtstart, forceset=True)
    except (ValueError, TypeError) as err:
        key = f"{event.get('uid')}:{rrule}"
        if key not in _WARNED:  # log once, not on every calendar refresh
            _WARNED.add(key)
            _LOGGER.warning(
                "Cannot parse recurrence %r of event %r: %s", rrule, event.get("summary"), err
            )
        return [Occurrence(start, end, None)] if overlaps(start, end) else []

    for line in event.get("rdates") or []:
        for value in _parse_value_list(line, tz):
            rule.rdate(value if isinstance(value, datetime) else datetime.combine(value, dtstart.time()))

    # EXDATEs are matched by calendar day: TimeTree writes them in varying
    # forms (DATE, local or UTC DATE-TIME), and an event repeats at most daily.
    excluded_days = set()
    for line in event.get("exdates") or []:
        for value in _parse_value_list(line, tz):
            excluded_days.add(value.date() if isinstance(value, datetime) else value)

    occurrences: list[Occurrence] = []
    for occ in rule.between(win_start, win_end, inc=True):
        if occ.date() in excluded_days:
            continue
        if all_day:
            o_start: date | datetime = occ.date()
            o_end: date | datetime = o_start + duration
            rid = f"{o_start:%Y%m%d}"
        else:
            o_start = occ.replace(tzinfo=tz)
            o_end = o_start + duration
            rid = f"{o_start.astimezone(ZoneInfo('UTC')):%Y%m%dT%H%M%SZ}"
        if overlaps(o_start, o_end):
            occurrences.append(Occurrence(o_start, o_end, rid))
        if len(occurrences) >= max_occurrences:
            _LOGGER.warning("Too many occurrences for %r, truncating", event.get("summary"))
            break
    return occurrences
