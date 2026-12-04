"""Calendar platform for TimeTree Calendar integration."""
from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, CONF_CALENDAR_NAME, CONF_CALENDAR_ID
from .recurrence import expand_event

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up TimeTree calendar platform.

    Creates one calendar with all events, plus one calendar per label (TimeTree's
    colored tags) that is used by at least one event. Labels that come into use
    later get their calendar on the next update.
    """
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    calendar_name = entry.data[CONF_CALENDAR_NAME]
    calendar_id = entry.data[CONF_CALENDAR_ID]

    async_add_entities(
        [TimeTreeCalendarEntity(coordinator, calendar_name, calendar_id, entry.entry_id)], True
    )

    added_labels: set[int] = set()

    @callback
    def _add_label_calendars() -> None:
        data = coordinator.data or {}
        used = {ev.get("label_id") for ev in data.get("events") or []}
        new_entities = []
        for label_id in sorted(lid for lid in used if lid is not None and lid not in added_labels):
            added_labels.add(label_id)
            new_entities.append(
                TimeTreeLabelCalendarEntity(
                    coordinator, calendar_name, calendar_id, entry.entry_id, label_id
                )
            )
        if new_entities:
            _LOGGER.debug("Adding %d label calendars", len(new_entities))
            async_add_entities(new_entities, True)

    _add_label_calendars()
    entry.async_on_unload(coordinator.async_add_listener(_add_label_calendars))


class TimeTreeCalendarEntity(CoordinatorEntity, CalendarEntity):
    """Representation of a TimeTree Calendar."""

    def __init__(self, coordinator, calendar_name: str, calendar_id: int, entry_id: str) -> None:
        """Initialize the TimeTree calendar entity."""
        super().__init__(coordinator)
        self._calendar_name = calendar_name
        self._calendar_id = calendar_id
        self._attr_name = f"TimeTree {calendar_name}"
        self._attr_unique_id = f"timetree_{calendar_id}"
        self._entry_id = entry_id

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current or next upcoming event."""
        if not self._events():
            return None

        now = dt_util.now()
        # Look one day back so a running all-day event counts as current
        events = self._events_in_range(now - timedelta(days=1), now + timedelta(days=366))
        upcoming = [ev for ev in events if _as_datetime(ev.end) > now]
        return upcoming[0] if upcoming else None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return calendar events within a datetime range."""
        if not self._events():
            return []
        return self._events_in_range(start_date, end_date)

    def _events_in_range(self, start_date: datetime, end_date: datetime) -> list[CalendarEvent]:
        """Expand all events (including recurrences) overlapping the range."""
        start_date = dt_util.as_local(start_date)
        end_date = dt_util.as_local(end_date)
        events: list[CalendarEvent] = []
        for event_data in self._events():
            data = dict(event_data)
            if isinstance(data["start"], datetime):
                data["start"] = _ensure_aware(data["start"])
                data["end"] = _ensure_aware(data["end"])
            for occ in expand_event(data, start_date, end_date):
                events.append(
                    CalendarEvent(
                        start=occ.start,
                        end=occ.end,
                        summary=data.get("summary", ""),
                        description=data.get("description") or None,
                        location=data.get("location") or None,
                        uid=data.get("uid"),
                        recurrence_id=occ.recurrence_id,
                        rrule=data.get("rrule") if occ.recurrence_id else None,
                    )
                )

        # All-day (date) and timed (datetime) events mixed: sort on datetime
        events.sort(key=lambda ev: _as_datetime(ev.start))
        return events

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        return {
            "calendar_id": self._calendar_id,
            "calendar_name": self._calendar_name,
            "event_count": len(self._events()),
        }

    def _events(self) -> list[dict[str, Any]]:
        """Return the raw events this calendar shows (all events of the TimeTree calendar)."""
        data = self.coordinator.data or {}
        return data.get("events") or []


class TimeTreeLabelCalendarEntity(TimeTreeCalendarEntity):
    """Calendar with only the events of one TimeTree label (e.g. one person)."""

    def __init__(
        self, coordinator, calendar_name: str, calendar_id: int, entry_id: str, label_id: int
    ) -> None:
        """Initialize the label calendar entity."""
        super().__init__(coordinator, calendar_name, calendar_id, entry_id)
        self._label_id = label_id
        self._attr_unique_id = f"timetree_{calendar_id}_label_{label_id}"
        # Name is fixed at creation, so the entity_id stays stable (e.g.
        # calendar.timetree_sarah); a later rename in TimeTree only changes
        # the label_name attribute. Rename the entity in HA if wanted.
        self._attr_name = f"TimeTree {self._label_info().get('name') or f'Label {label_id}'}"

    def _label_info(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return (data.get("labels") or {}).get(self._label_id, {})

    def _events(self) -> list[dict[str, Any]]:
        return [ev for ev in super()._events() if ev.get("label_id") == self._label_id]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        attrs = super().extra_state_attributes
        info = self._label_info()
        attrs.update(
            {
                "label_id": self._label_id,
                "label_name": info.get("name"),
                "label_color": info.get("color"),
            }
        )
        return attrs


def _ensure_aware(value: datetime) -> datetime:
    """Return a timezone-aware datetime (naive values are taken as local)."""
    return dt_util.as_local(value) if value.tzinfo is None else value


def _as_datetime(value: date | datetime) -> datetime:
    """Convert a date (all-day) to local midnight, for comparing and sorting."""
    if isinstance(value, datetime):
        return _ensure_aware(value)
    return dt_util.start_of_local_day(value)
