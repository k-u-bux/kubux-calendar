"""
Pure network operations for Kubux Calendar v2.

Stateless functions for CalDAV and ICS HTTP interactions.
Every function blocks, returns data, and has no side effects
beyond the network call itself.  Designed to run inside
:func:`task_dispatch.dispatch_task`.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
import pytz
import requests

import caldav
from caldav.elements import ical as caldav_ical
from caldav.lib import error as caldav_error

from icalendar import Calendar as ICalCalendar
import uuid as _uuid

from library.log import debug_log, Level
from library.timezone_utils import to_utc
from .event import find_master_vevent, exdate_for_instance, master_has_exdate


# ==================== Data Types ====================

@dataclass
class CalendarInfo:
    """Information about a remote CalDAV calendar."""
    id: str
    name: str
    color: str
    url: str
    account_name: str
    writable: bool = True
    # Internal — not serialised.
    _caldav_cal: Optional[caldav.Calendar] = field(default=None, repr=False)


@dataclass
class DAVSession:
    """
    Lightweight wrapper around a *caldav.DAVClient* connection.

    Passed to ``caldav_*`` functions so they don't need credentials.
    """
    client: caldav.DAVClient
    principal: caldav.Principal
    account_name: str


# ==================== CalDAV — connect ================================

def caldav_connect(url: str, username: str, password: str,
                   account_name: str = "") -> DAVSession:
    """
    Connect to a CalDAV server.

    Raises on failure (caller should catch and handle).
    """
    caldav_url = f"{url.rstrip('/')}/remote.php/dav"
    client = caldav.DAVClient(url=caldav_url, username=username, password=password)
    principal = client.principal()
    return DAVSession(client=client, principal=principal,
                      account_name=account_name or url)


# ==================== CalDAV — calendars ==============================

def _check_writable(cal: caldav.Calendar) -> bool:
    """Check write privileges via PROPFIND."""
    try:
        body = (
            '<?xml version="1.0" encoding="utf-8" ?>'
            '<D:propfind xmlns:D="DAV:">'
            '  <D:prop><D:current-user-privilege-set/></D:prop>'
            '</D:propfind>'
        )
        resp = cal.client.propfind(cal.url, props=body, depth=0)
        if resp is None:
            return True
        raw = getattr(resp, "raw", None) or getattr(resp, "text", None) or str(resp)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        lower = raw.lower()
        return ("<d:write" in lower or "<write" in lower or
                "<d:bind" in lower or "<bind" in lower)
    except Exception as e:
        debug_log(Level.WARN, f"caldav: _check_writable failed — {e}")
        return True  # Assume writable on error


def caldav_list_calendars(session: DAVSession) -> list[CalendarInfo]:
    """Return metadata for every calendar visible to *session*."""
    result: list[CalendarInfo] = []
    for cal in session.principal.calendars():
        try:
            name = cal.name or "Unnamed"
        except Exception as e:
            debug_log(Level.WARN, f"caldav: failed to get calendar name — {e}")
            name = "Unnamed"

        color = ""
        try:
            props = cal.get_properties([caldav_ical.CalendarColor()])
            for v in (props or {}).values():
                if v and isinstance(v, str):
                    color = v.strip()
                    break
        except Exception as e:
            debug_log(Level.DEBUG, f"caldav: failed to get calendar color — {e}")

        url_str = str(cal.url)
        cal_id = (url_str.split("/")[-2] if url_str.endswith("/")
                  else url_str.split("/")[-1])

        result.append(CalendarInfo(
            id=cal_id, name=name, color=color, url=url_str,
            account_name=session.account_name,
            writable=_check_writable(cal),
            _caldav_cal=cal,
        ))
    return result


# ==================== CalDAV — events ==================================

def caldav_fetch_events(calendar: CalendarInfo,
                        start: datetime, end: datetime) -> Optional[list[tuple[str, Optional[str]]]]:
    """
    Fetch events from a CalDAV calendar.

    Returns a list of ``(raw_vcalendar_text, href)`` tuples on success
    (may be empty if the calendar has no events), or *None* if the
    network request itself failed.

    *href* is the CalDAV resource URL needed for PUT/DELETE.
    """
    cal = calendar._caldav_cal
    if cal is None:
        return None

    start = to_utc(start)
    end = to_utc(end)

    try:
        results: list[tuple[str, Optional[str]]] = []
        for ev in cal.search(start=start, end=end, event=True, expand=False, split_expanded=False):
            try:
                href = str(ev.url) if ev.url else None
                results.append((ev.data, href))
            except Exception as e:
                debug_log(Level.DEBUG, f"caldav: skip unparseable event — {e}")
                continue
        if not results:
            # Verify calendar is reachable before trusting empty result.
            # A transient server hiccup can cause search() to return []
            # without throwing, which would wipe the local cache.
            try:
                cal.get_properties([])
            except Exception:
                debug_log(Level.WARN, f"caldav: fetch_events — empty result but PROPFIND failed, keeping cache")
                return None
        return results
    except Exception as e:
        debug_log(Level.ERROR, f"caldav: fetch_events failed — {e}")
        return None


def caldav_save_event(calendar: CalendarInfo,
                      ical_text: str,
                      uid: Optional[str] = None) -> bool:
    """Create or update an event on the server.  Returns success.

    *uid* is the event's UID when the caller is updating a resource that
    already exists.  CalDAV addresses resources by URL, not by UID, so the
    PUT target has to be the href that actually holds that UID — python-caldav
    would otherwise derive ``<uid>.ics`` and declare a create, which the
    server rejects with ``409 no-uid-conflict`` whenever that UID lives under
    a different resource name (any client that names its resources itself).
    """
    cal = calendar._caldav_cal
    if cal is None or not calendar.writable:
        return False
    try:
        if uid:
            try:
                existing = cal.event_by_uid(uid)
            except caldav_error.NotFoundError:
                existing = None
            if existing is not None:
                existing.data = ical_text
                existing.save()
                return True
        cal.save_event(ical_text)
        return True
    except Exception as e:
        debug_log(Level.ERROR, f"caldav: save_event failed — {e}")
        return False

def caldav_delete_event(calendar: CalendarInfo,
                        uid: str) -> bool:
    """Delete an event by UID.  Returns success."""
    cal = calendar._caldav_cal
    debug_log(Level.DEBUG, f"caldav: delete uid={uid} cal={cal is not None} writable={calendar.writable}")
    if cal is None:
        debug_log(Level.DEBUG, "caldav: delete — calendar._caldav_cal is None")
        return False
    try:
        ev = cal.event_by_uid(uid)
        if ev:
            debug_log(Level.DEBUG, "caldav: delete — found event, deleting...")
            ev.delete()
            debug_log(Level.DEBUG, "caldav: delete — OK")
            return True
        # Event not on the server — the goal of the delete is already
        # achieved.  Returning False would retry the op forever.
        debug_log(Level.DEBUG, "caldav: delete — event_by_uid returned None (already gone)")
        return True
    except caldav_error.NotFoundError:
        debug_log(Level.DEBUG, "caldav: delete — not found on server (already gone)")
        return True
    except Exception as e:
        debug_log(Level.ERROR, f"caldav: delete exception: {e}")
    return False



def caldav_add_exdate(calendar: CalendarInfo,
                      uid: str, instance_start: datetime) -> bool:
    """Add an EXDATE to exclude a specific recurring instance.

    The EXDATE must be added to the *master* VEVENT (the one without
    RECURRENCE-ID).  Blindly targeting the first VEVENT could modify an
    override sub-event instead of the master recurrence rule.
    """
    cal = calendar._caldav_cal
    if cal is None:
        return False
    try:
        ev = cal.event_by_uid(uid)
        if not ev:
            return False
        ical = ICalCalendar.from_ical(ev.data)
        master = find_master_vevent(ical)
        if master is None:
            debug_log(Level.WARN, f"caldav: add_exdate - no master VEVENT for uid={uid}")
            return False
        value, tzid = exdate_for_instance(master, instance_start)
        if master_has_exdate(master, value, tzid):
            debug_log(Level.DEBUG, f"caldav: add_exdate - EXDATE already on server for uid={uid}")
            return True
        master.add("exdate", value,
                   parameters={"TZID": tzid} if tzid else None)
        ev.data = ical.to_ical().decode("utf-8")
        ev.save()
        return True
    except Exception as e:
        debug_log(Level.ERROR, f"caldav: add_exdate failed — {e}")
        return False


# ==================== ICS subscriptions ================================

def ics_fetch(url: str, timeout: int = 30) -> Optional[str]:
    """
    Fetch an ICS feed.

    Returns raw VCALENDAR text, or *None* on failure.
    """
    try:
        resp = requests.get(
            url, timeout=timeout,
            headers={"User-Agent": "Kubux-Calendar/2.0",
                     "Accept": "text/calendar"},
        )
        resp.raise_for_status()
        # Respect the server-declared charset.  iCalendar defaults to
        # UTF-8 (RFC 5545) when no charset is given — requests would
        # otherwise guess ISO-8859-1 for text/* responses.
        content_type = resp.headers.get("Content-Type", "")
        if "charset" not in content_type.lower():
            resp.encoding = "utf-8"
        return resp.text

    except Exception as e:
        debug_log(Level.ERROR, f"ics: fetch failed — {e}")
        return None


def ics_parse_events(vcalendar_text: str) -> list[str]:
    """
    Split a VCALENDAR into individual per-event VCALENDAR texts.

    Each returned string is a standalone VCALENDAR containing exactly
    one VEVENT (suitable for :meth:`ImmutableEvent.from_ical`).
    """
    try:
        cal = ICalCalendar.from_ical(vcalendar_text)
    except Exception as e:
        debug_log(Level.WARN, f"ics: parse_events failed — {e}")
        return []

    results: list[str] = []
    for comp in cal.walk():
        if comp.name == "VEVENT":
            wrapper = ICalCalendar()
            wrapper.add("prodid", "-//Kubux Calendar//kubux.net//")
            wrapper.add("version", "2.0")
            wrapper.add_component(comp)
            results.append(wrapper.to_ical().decode("utf-8"))
    return results
