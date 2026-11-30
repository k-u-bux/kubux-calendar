"""Tests for backend/network_ops.py."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch, MagicMock
from backend.network_ops import ics_parse_events, ics_fetch


# ----------------------------------------------------------------------
# ics_parse_events — pure logic
# ----------------------------------------------------------------------

SINGLE_EVENT_ICAL = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "PRODID:-//Test//\r\n"
    "BEGIN:VEVENT\r\n"
    "DTSTART:20260101T100000Z\r\n"
    "DTEND:20260101T110000Z\r\n"
    "SUMMARY:Test\r\n"
    "UID:uid-1\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def test_ics_parse_events_single():
    results = ics_parse_events(SINGLE_EVENT_ICAL)
    assert len(results) == 1
    assert "UID:uid-1" in results[0]
    assert "BEGIN:VCALENDAR" in results[0]
    assert "END:VCALENDAR" in results[0]


MULTI_EVENT_ICAL = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "PRODID:-//Test//\r\n"
    "BEGIN:VEVENT\r\n"
    "DTSTART:20260101T100000Z\r\n"
    "SUMMARY:A\r\n"
    "UID:uid-a\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "DTSTART:20260101T120000Z\r\n"
    "SUMMARY:B\r\n"
    "UID:uid-b\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def test_ics_parse_events_multiple():
    results = ics_parse_events(MULTI_EVENT_ICAL)
    assert len(results) == 2
    summaries = []
    for r in results:
        assert "BEGIN:VCALENDAR" in r
        assert "END:VCALENDAR" in r
        if "uid-a" in r:
            summaries.append("A")
        if "uid-b" in r:
            summaries.append("B")
    assert sorted(summaries) == ["A", "B"]


def test_ics_parse_events_no_vevents():
    ical = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//\r\n"
        "END:VCALENDAR\r\n"
    )
    results = ics_parse_events(ical)
    assert results == []


def test_ics_parse_events_garbage():
    """Garbage is *unknown*, not *empty* — callers must not wipe a feed."""
    results = ics_parse_events("not valid ical")
    assert results is None


def test_ics_parse_events_html_login_page():
    """A 200-OK login/error page is not a calendar."""
    results = ics_parse_events(
        "<!DOCTYPE html><html><body>Please log in</body></html>")
    assert results is None


def test_ics_parse_events_truncated_feed():
    """A download cut mid-flight must not read as 'no events'."""
    results = ics_parse_events(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:x\r\nSUMMARY:half")
    assert results is None


def test_ics_parse_events_skips_non_vevent():
    """VTODO and VJOURNAL should be skipped, only VEVENT returned."""
    ical = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//\r\n"
        "BEGIN:VTODO\r\n"
        "SUMMARY:Todo\r\n"
        "UID:todo-1\r\n"
        "END:VTODO\r\n"
        "BEGIN:VEVENT\r\n"
        "DTSTART:20260101T100000Z\r\n"
        "SUMMARY:Event\r\n"
        "UID:ev-1\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    results = ics_parse_events(ical)
    assert len(results) == 1
    assert "uid:ev-1" in results[0].lower()


# ----------------------------------------------------------------------
# ics_fetch — mock requests
# ----------------------------------------------------------------------

def test_ics_fetch_success():
    with patch("backend.network_ops._ICS_SESSION.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.text = SINGLE_EVENT_ICAL
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        result = ics_fetch("https://example.com/cal.ics")
        assert result == SINGLE_EVENT_ICAL
        mock_get.assert_called_once_with(
            "https://example.com/cal.ics", timeout=30,
            headers={"User-Agent": "Kubux-Calendar/2.0",
                     "Accept": "text/calendar"},
        )


def test_ics_fetch_http_error():
    with patch("backend.network_ops._ICS_SESSION.get") as mock_get:
        import requests
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = requests.HTTPError("404")
        mock_get.return_value = mock_resp

        result = ics_fetch("https://example.com/cal.ics")
        assert result is None


def test_ics_fetch_connection_error():
    with patch("backend.network_ops._ICS_SESSION.get") as mock_get:
        import requests
        mock_get.side_effect = requests.ConnectionError("timeout")

        result = ics_fetch("https://example.com/cal.ics")
        assert result is None


def test_ics_fetch_timeout():
    with patch("backend.network_ops._ICS_SESSION.get") as mock_get:
        import requests
        mock_get.side_effect = requests.Timeout("timed out")

        result = ics_fetch("https://example.com/cal.ics")
        assert result is None


# ----------------------------------------------------------------------
# caldav_connect — mock caldav
# ----------------------------------------------------------------------

def test_caldav_connect():
    with patch("backend.network_ops.caldav.DAVClient") as mock_client:
        mock_instance = MagicMock()
        mock_principal = MagicMock()
        mock_instance.principal.return_value = mock_principal
        mock_client.return_value = mock_instance

        from backend.network_ops import caldav_connect
        session = caldav_connect("https://nc.example.com", "user", "pass", "Personal")
        assert session.account_name == "Personal"
        assert session.principal is mock_principal


# ----------------------------------------------------------------------
# _check_writable
# ----------------------------------------------------------------------

def test_check_writable():
    with patch("backend.network_ops.caldav.DAVClient") as mock_client:
        from backend.network_ops import caldav_connect, caldav_list_calendars
        from backend.network_ops import _check_writable

        mock_cal = MagicMock()
        mock_cal.client = MagicMock()
        mock_cal.client.propfind.return_value = MagicMock()

        # Test writable
        mock_cal.client.propfind.return_value.raw = "<d:write></d:write>"
        assert _check_writable(mock_cal) is True

        # Test not writable
        mock_cal.client.propfind.return_value.raw = "<d:read></d:read>"
        assert _check_writable(mock_cal) is False


# ----------------------------------------------------------------------
# caldav_list_calendars
# ----------------------------------------------------------------------

def test_caldav_list_calendars():
    with patch("backend.network_ops.caldav.DAVClient") as mock_client:
        from backend.network_ops import DAVSession, caldav_list_calendars

        mock_principal = MagicMock()
        mock_cal = MagicMock()
        mock_cal.name = "My Calendar"
        mock_cal.url = "https://nc.example.com/remote.php/dav/calendars/user/abc123/"
        mock_cal.get_properties.return_value = {"color": "#ff0000"}
        mock_cal.client = MagicMock()
        mock_cal.client.propfind.return_value = MagicMock()
        mock_cal.client.propfind.return_value.raw = "<d:write></d:write>"
        mock_principal.calendars.return_value = [mock_cal]

        session = DAVSession(client=MagicMock(), principal=mock_principal, account_name="Personal")
        calendars = caldav_list_calendars(session)
        assert len(calendars) == 1
        assert calendars[0].name == "My Calendar"
        assert calendars[0].color == "#ff0000"
        assert calendars[0].id == "abc123"
        assert calendars[0].writable is True
        assert calendars[0].account_name == "Personal"


# ----------------------------------------------------------------------
# caldav_save_event
# ----------------------------------------------------------------------

def test_caldav_save_event():
    from backend.network_ops import caldav_save_event, CalendarInfo

    cal_info = CalendarInfo(
        id="cal1", name="Cal1", color="", url="",
        account_name="Personal", writable=True,
    )
    cal_info._caldav_cal = MagicMock()
    result = caldav_save_event(cal_info, SINGLE_EVENT_ICAL)
    assert result is True
    cal_info._caldav_cal.save_event.assert_called_once_with(SINGLE_EVENT_ICAL)


def test_caldav_save_event_not_writable():
    from backend.network_ops import caldav_save_event, CalendarInfo

    cal_info = CalendarInfo(
        id="cal1", name="Cal1", color="", url="",
        account_name="Personal", writable=False,
    )
    result = caldav_save_event(cal_info, SINGLE_EVENT_ICAL)
    assert result is False


def test_caldav_save_event_no_cal():
    from backend.network_ops import caldav_save_event, CalendarInfo

    cal_info = CalendarInfo(
        id="cal1", name="Cal1", color="", url="",
        account_name="Personal", writable=True,
    )
    cal_info._caldav_cal = None
    result = caldav_save_event(cal_info, SINGLE_EVENT_ICAL)
    assert result is False


def test_caldav_save_event_update_puts_to_existing_href():
    """An update must PUT to the resource that holds the UID.

    CalDAV addresses resources by URL; python-caldav's save_event() derives
    ``<uid>.ics`` and therefore declares a create, which a Nextcloud server
    answers with ``409 no-uid-conflict`` when the UID lives under another
    resource name.  Passing the UID must resolve the real href instead.
    """
    from backend.network_ops import caldav_save_event, CalendarInfo

    cal_info = CalendarInfo(
        id="cal1", name="Cal1", color="", url="",
        account_name="Personal", writable=True,
    )
    mock_cal = MagicMock()
    existing = MagicMock()
    existing.data = "old"
    mock_cal.event_by_uid.return_value = existing
    cal_info._caldav_cal = mock_cal

    result = caldav_save_event(cal_info, SINGLE_EVENT_ICAL, uid="uid-1")

    assert result is True
    mock_cal.event_by_uid.assert_called_once_with("uid-1")
    assert existing.data == SINGLE_EVENT_ICAL
    existing.save.assert_called_once_with()
    mock_cal.save_event.assert_not_called()


def test_caldav_save_event_update_uid_absent_creates():
    """Update op whose UID the server does not know (yet) falls back to create."""
    from caldav.lib import error as caldav_error

    from backend.network_ops import caldav_save_event, CalendarInfo

    cal_info = CalendarInfo(
        id="cal1", name="Cal1", color="", url="",
        account_name="Personal", writable=True,
    )
    mock_cal = MagicMock()
    mock_cal.event_by_uid.side_effect = caldav_error.NotFoundError
    cal_info._caldav_cal = mock_cal

    result = caldav_save_event(cal_info, SINGLE_EVENT_ICAL, uid="uid-1")

    assert result is True
    mock_cal.save_event.assert_called_once_with(SINGLE_EVENT_ICAL)


def test_caldav_save_event_create_does_not_look_up_uid():
    """A create passes no uid: a duplicate UID is a real conflict, not an edit."""
    from backend.network_ops import caldav_save_event, CalendarInfo

    cal_info = CalendarInfo(
        id="cal1", name="Cal1", color="", url="",
        account_name="Personal", writable=True,
    )
    mock_cal = MagicMock()
    cal_info._caldav_cal = mock_cal

    result = caldav_save_event(cal_info, SINGLE_EVENT_ICAL, uid=None)

    assert result is True
    mock_cal.event_by_uid.assert_not_called()
    mock_cal.save_event.assert_called_once_with(SINGLE_EVENT_ICAL)

# ----------------------------------------------------------------------
# caldav_fetch_events
# ----------------------------------------------------------------------

def test_caldav_fetch_events_success():
    from backend.network_ops import caldav_fetch_events, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_ev = MagicMock()
    mock_ev.data = SINGLE_EVENT_ICAL
    mock_ev.url = "https://nc.example.com/ev1.ics"
    mock_cal.search.return_value = [mock_ev]
    cal_info._caldav_cal = mock_cal
    result = caldav_fetch_events(cal_info,
                                 __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("pytz").UTC),
                                 __import__("datetime").datetime(2026, 1, 2, tzinfo=__import__("pytz").UTC))
    assert result is not None
    assert len(result) == 1
    assert result[0][0] == SINGLE_EVENT_ICAL
    assert result[0][1] == "https://nc.example.com/ev1.ics"


def test_caldav_fetch_events_no_cal():
    from backend.network_ops import caldav_fetch_events, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    cal_info._caldav_cal = None
    result = caldav_fetch_events(cal_info,
                                 __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("pytz").UTC),
                                 __import__("datetime").datetime(2026, 1, 2, tzinfo=__import__("pytz").UTC))
    assert result is None


def test_caldav_fetch_events_exception_returns_none():
    from backend.network_ops import caldav_fetch_events, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_cal.search.side_effect = Exception("boom")
    cal_info._caldav_cal = mock_cal
    result = caldav_fetch_events(cal_info,
                                 __import__("datetime").datetime(2026, 1, 1, tzinfo=__import__("pytz").UTC),
                                 __import__("datetime").datetime(2026, 1, 2, tzinfo=__import__("pytz").UTC))
    assert result is None


# ----------------------------------------------------------------------
# caldav_delete_event
# ----------------------------------------------------------------------

def test_caldav_delete_event_success():
    from backend.network_ops import caldav_delete_event, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_ev = MagicMock()
    mock_cal.event_by_uid.return_value = mock_ev
    cal_info._caldav_cal = mock_cal
    assert caldav_delete_event(cal_info, "uid-1") is True
    mock_ev.delete.assert_called_once()


def test_caldav_delete_event_not_found():
    """Event already gone server-side — the delete's goal is achieved."""
    from backend.network_ops import caldav_delete_event, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_cal.event_by_uid.return_value = None
    cal_info._caldav_cal = mock_cal
    assert caldav_delete_event(cal_info, "uid-1") is True


def test_caldav_delete_event_not_found_exception():
    """NotFoundError from the caldav lib also counts as success."""
    from caldav.lib.error import NotFoundError
    from backend.network_ops import caldav_delete_event, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_cal.event_by_uid.side_effect = NotFoundError()
    cal_info._caldav_cal = mock_cal
    assert caldav_delete_event(cal_info, "uid-1") is True


def test_caldav_delete_event_other_exception_fails():
    from backend.network_ops import caldav_delete_event, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_cal.event_by_uid.side_effect = ConnectionError("boom")
    cal_info._caldav_cal = mock_cal
    assert caldav_delete_event(cal_info, "uid-1") is False



def test_caldav_delete_event_no_cal():
    from backend.network_ops import caldav_delete_event, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    cal_info._caldav_cal = None
    assert caldav_delete_event(cal_info, "uid-1") is False


# ----------------------------------------------------------------------
# caldav_add_exdate
# ----------------------------------------------------------------------

def test_caldav_add_exdate_no_master_returns_false():
    """If no master VEVENT (only overrides), add_exdate returns False."""
    from backend.network_ops import caldav_add_exdate, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_ev = MagicMock()
    override_ical = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//T//\r\n"
        "BEGIN:VEVENT\r\nUID:u1\r\nDTSTART:20260101T100000Z\r\n"
        "RECURRENCE-ID:20260101T100000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    mock_ev.data = override_ical
    mock_cal.event_by_uid.return_value = mock_ev
    cal_info._caldav_cal = mock_cal
    import pytz
    from datetime import datetime
    result = caldav_add_exdate(cal_info, "u1", datetime(2026, 1, 2, 10, 0, tzinfo=pytz.UTC))
    assert result is False


def test_caldav_add_exdate_no_cal_returns_false():
    from backend.network_ops import caldav_add_exdate, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    cal_info._caldav_cal = None
    import pytz
    from datetime import datetime
    assert caldav_add_exdate(cal_info, "u1", datetime(2026, 1, 2, 10, 0, tzinfo=pytz.UTC)) is False


from datetime import datetime
import pytz


def _series_ical(dtstart_line, extra=""):
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//T//\r\n"
        "BEGIN:VEVENT\r\nUID:u1\r\n" + dtstart_line + "\r\n"
        "RRULE:FREQ=WEEKLY;BYDAY=FR\r\n" + extra +
        "SUMMARY:S\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def _run_add_exdate(ical_text, instance_start):
    """Run caldav_add_exdate against a mock server holding *ical_text*.

    Returns (result, mock_event) — mock_event.data holds what was PUT.
    """
    from backend.network_ops import caldav_add_exdate, CalendarInfo
    cal_info = CalendarInfo(id="cal1", name="Cal1", color="", url="",
                            account_name="Personal", writable=True)
    mock_cal = MagicMock()
    mock_ev = MagicMock()
    mock_ev.data = ical_text
    mock_cal.event_by_uid.return_value = mock_ev
    cal_info._caldav_cal = mock_cal
    return caldav_add_exdate(cal_info, "u1", instance_start), mock_ev


def _exdate_lines(ical_text):
    return [l for l in ical_text.splitlines() if l.startswith("EXDATE")]


# What pending.json yields after a round trip: a fixed-offset datetime.
_FIXED_OFFSET_INSTANCE = datetime.fromisoformat("2026-11-27T11:00:00+01:00")


def test_caldav_add_exdate_uses_dtstart_tzid():
    """Regression: a fixed-offset instance_start was written with the
    undefined TZID "UTC+01:00", which the server ignores.  The EXDATE
    must carry the master DTSTART's own TZID and wall-clock time."""
    ok, ev = _run_add_exdate(
        _series_ical("DTSTART;TZID=Europe/Berlin:20261127T110000"),
        _FIXED_OFFSET_INSTANCE)
    assert ok is True
    ev.save.assert_called_once()
    assert _exdate_lines(ev.data) == ["EXDATE;TZID=Europe/Berlin:20261127T110000"]


def test_caldav_add_exdate_utc_series():
    ok, ev = _run_add_exdate(
        _series_ical("DTSTART:20261127T100000Z"), _FIXED_OFFSET_INSTANCE)
    assert ok is True
    assert _exdate_lines(ev.data) == ["EXDATE:20261127T100000Z"]


def test_caldav_add_exdate_all_day_series():
    ok, ev = _run_add_exdate(
        _series_ical("DTSTART;VALUE=DATE:20261127"),
        datetime(2026, 11, 27, 0, 0, tzinfo=pytz.UTC))
    assert ok is True
    assert _exdate_lines(ev.data) == ["EXDATE;VALUE=DATE:20261127"]


def test_caldav_add_exdate_floating_series():
    # A floating instance is carried as its wall-clock time localized to UTC.
    ok, ev = _run_add_exdate(
        _series_ical("DTSTART:20261127T110000"),
        datetime(2026, 11, 27, 11, 0, tzinfo=pytz.UTC))
    assert ok is True
    assert _exdate_lines(ev.data) == ["EXDATE:20261127T110000"]


def test_caldav_add_exdate_skips_existing_exdate():
    """An EXDATE already on the server is not added a second time."""
    ok, ev = _run_add_exdate(
        _series_ical("DTSTART;TZID=Europe/Berlin:20261127T110000",
                     "EXDATE;TZID=Europe/Berlin:20261127T110000\r\n"),
        _FIXED_OFFSET_INSTANCE)
    assert ok is True
    ev.save.assert_not_called()


def test_caldav_add_exdate_undefined_tzid_does_not_count():
    """An EXDATE at the same wall-clock time under the undefined TZID
    "UTC+01:00" is not the exclusion — the correct one is still added."""
    junk = 'EXDATE;TZID="UTC+01:00":20261127T110000\r\n'
    ok, ev = _run_add_exdate(
        _series_ical("DTSTART;TZID=Europe/Berlin:20261127T110000", junk),
        _FIXED_OFFSET_INSTANCE)
    assert ok is True
    ev.save.assert_called_once()
    assert "EXDATE;TZID=Europe/Berlin:20261127T110000" in _exdate_lines(ev.data)


# ----------------------------------------------------------------------
# Regression: ics_fetch must respect the declared charset and only
# default to UTF-8 (RFC 5545) when none is declared
# ----------------------------------------------------------------------

def test_ics_fetch_respects_declared_charset():
    with patch("backend.network_ops._ICS_SESSION.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "text/calendar; charset=iso-8859-1"}
        mock_resp.encoding = "iso-8859-1"
        mock_resp.text = SINGLE_EVENT_ICAL
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        result = ics_fetch("https://example.com/cal.ics")
        assert result == SINGLE_EVENT_ICAL
        # Declared charset must not be overridden
        assert mock_resp.encoding == "iso-8859-1"


def test_ics_fetch_defaults_to_utf8_without_charset():
    with patch("backend.network_ops._ICS_SESSION.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "text/calendar"}
        mock_resp.encoding = None
        mock_resp.text = SINGLE_EVENT_ICAL
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        result = ics_fetch("https://example.com/cal.ics")
        assert result == SINGLE_EVENT_ICAL
        assert mock_resp.encoding == "utf-8"


# ----------------------------------------------------------------------
# Regression: a feed served over a flaky link must still arrive.  A
# single dropped request used to cost the whole refresh interval.
# ----------------------------------------------------------------------

def _flaky_feed_server(fail_first: int):
    """Local HTTP server that fails the first *fail_first* requests."""

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        seen = 0

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            H.seen += 1
            if H.seen <= fail_first:
                body, code, ctype = b"upstream hiccup", 503, "text/plain"
            else:
                body, code, ctype = SINGLE_EVENT_ICAL.encode(), 200, "text/calendar"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, H


def test_ics_fetch_retries_transient_failure():
    srv, handler = _flaky_feed_server(fail_first=2)
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/feed.ics"
        result = ics_fetch(url)
        assert result == SINGLE_EVENT_ICAL
        assert handler.seen == 3          # two failures, then the good one
    finally:
        srv.shutdown()
        srv.server_close()


def test_ics_fetch_gives_up_on_permanent_failure():
    """A failure that does not heal is reported as one, after the retries."""
    srv, handler = _flaky_feed_server(fail_first=99)
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/feed.ics"
        assert ics_fetch(url) is None
    finally:
        srv.shutdown()
        srv.server_close()

