"""Tests for backend/sync_manager.py."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch, call
import pytz

from backend.sync_manager import SyncManager
from backend.event import ImmutableEvent, CalendarSource
from backend.event_fs import EventFS, PendingOp
from backend.event_index import EventIndex

UTC = pytz.UTC

BASIC_ICAL = (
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


def _make_config(timezone="UTC", refresh_interval=300, outdate_threshold=7200):
    """Minimal mock config with required attributes."""
    cfg = MagicMock()
    cfg.timezone = timezone
    cfg.refresh_interval = refresh_interval
    cfg.outdate_threshold = outdate_threshold
    cfg.nextcloud_accounts = []
    cfg.ics_subscriptions = []
    return cfg


# ----------------------------------------------------------------------
# source_refresh_interval
# ----------------------------------------------------------------------

def test_source_refresh_interval_global_default():
    cfg = _make_config(refresh_interval=300)
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.source_refresh_interval("any-source") == 300


def test_source_refresh_interval_per_caldav():
    acc = MagicMock()
    acc.name = "Personal"
    acc.refresh_interval = 120
    acc.outdate_threshold = None
    cfg = _make_config(refresh_interval=300)
    cfg.nextcloud_accounts = [acc]

    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.source_refresh_interval("caldav:Personal:cal1") == 120


def test_source_refresh_interval_per_ics():
    sub = MagicMock()
    sub.name = "Holidays"
    sub.refresh_interval = 600
    sub.outdate_threshold = None
    cfg = _make_config(refresh_interval=300)
    cfg.ics_subscriptions = [sub]

    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.source_refresh_interval("ics:Holidays") == 600


def test_source_refresh_interval_fallback_when_none():
    acc = MagicMock()
    acc.name = "Personal"
    acc.refresh_interval = None  # no per-source override
    acc.outdate_threshold = None
    cfg = _make_config(refresh_interval=300)
    cfg.nextcloud_accounts = [acc]

    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.source_refresh_interval("caldav:Personal:cal1") == 300


# ----------------------------------------------------------------------
# source_outdate_threshold
# ----------------------------------------------------------------------

def test_source_outdate_threshold_global_default():
    cfg = _make_config(outdate_threshold=7200)
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.source_outdate_threshold("any") == 7200


def test_source_outdate_threshold_per_caldav():
    acc = MagicMock()
    acc.name = "Personal"
    acc.outdate_threshold = 3600
    acc.refresh_interval = None
    cfg = _make_config(outdate_threshold=7200)
    cfg.nextcloud_accounts = [acc]

    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.source_outdate_threshold("caldav:Personal:cal1") == 3600


# ----------------------------------------------------------------------
# get_sources_needing_refresh
# ----------------------------------------------------------------------

def test_get_sources_needing_refresh_all_never_synced():
    cfg = _make_config(refresh_interval=300)
    sources = {
        "src1": CalendarSource(id="src1", name="Cal1"),
        "src2": CalendarSource(id="src2", name="Cal2"),
    }
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    due = sm.get_sources_needing_refresh()
    assert set(due) == {"src1", "src2"}


def test_get_sources_needing_refresh_recently_synced():
    cfg = _make_config(refresh_interval=300)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._source_last_attempt["src1"] = datetime.now()
    due = sm.get_sources_needing_refresh()
    assert due == []


def test_get_sources_needing_refresh_stale():
    cfg = _make_config(refresh_interval=300)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._source_last_attempt["src1"] = datetime.now() - timedelta(seconds=600)
    due = sm.get_sources_needing_refresh()
    assert due == ["src1"]


def test_get_sources_needing_refresh_zero_interval_skipped():
    cfg = _make_config(refresh_interval=0)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    due = sm.get_sources_needing_refresh()
    assert due == []


# ----------------------------------------------------------------------
# is_source_outdated
# ----------------------------------------------------------------------

def test_is_source_outdated_no_attempt():
    """No sync attempted this session — data is unverified, not stale."""
    cfg = _make_config(outdate_threshold=7200)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    assert sm.is_source_outdated("src1") is False


def test_is_source_outdated_attempted_but_no_success():
    """Sync was attempted but never succeeded — data is stale."""
    cfg = _make_config(outdate_threshold=7200)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._source_last_attempt["src1"] = datetime.now()
    assert sm.is_source_outdated("src1") is True


def test_is_source_outdated_recent():
    cfg = _make_config(outdate_threshold=7200)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._source_last_success["src1"] = datetime.now()
    assert sm.is_source_outdated("src1") is False


def test_is_source_outdated_stale():
    cfg = _make_config(outdate_threshold=1)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._source_last_attempt["src1"] = datetime.now() - timedelta(seconds=10)
    sm._source_last_success["src1"] = datetime.now() - timedelta(seconds=10)
    assert sm.is_source_outdated("src1") is True


# ----------------------------------------------------------------------
# properties
# ----------------------------------------------------------------------

def test_properties():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.last_sync_time is None
    assert sm.is_range_covered(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)) is False
    assert sm.source_last_success("src1") is None
    assert sm.source_last_attempt("src1") is None
    assert sm.get_calendar_info("src1") is None


def test_properties_with_values():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    now = datetime.now(pytz.UTC)
    sm._last_sync_time = now
    sm._sync_windows.append((now - timedelta(days=120), now + timedelta(days=240), now))
    sm._source_last_success["src1"] = now
    sm._source_last_attempt["src1"] = now
    sm._calendars["src1"] = MagicMock()

    assert sm.last_sync_time == now
    assert sm.is_range_covered(now - timedelta(days=30), now + timedelta(days=30)) is True
    assert sm.is_range_covered(now - timedelta(days=200), now - timedelta(days=150)) is False
    assert sm.source_last_success("src1") == now
    assert sm.source_last_attempt("src1") == now
    assert sm.get_calendar_info("src1") is not None


# ----------------------------------------------------------------------
# ics_url — derived from the config, so every refresh path can fetch
# ----------------------------------------------------------------------

def test_ics_url_from_config():
    sub = MagicMock()
    sub.name = "Holidays"
    sub.url = "https://example.com/holidays.ics"
    cfg = _make_config()
    cfg.ics_subscriptions = [sub]

    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.ics_url("ics:Holidays") == "https://example.com/holidays.ics"


def test_ics_url_unknown_source():
    cfg = _make_config()
    cfg.ics_subscriptions = []

    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    assert sm.ics_url("ics:Nonexistent") is None
    assert sm.ics_url("caldav:Personal:cal1") is None


# ----------------------------------------------------------------------
# _on_refresh_done — index swap
# ----------------------------------------------------------------------

def test_on_refresh_done_swaps_index_in_place():
    """_on_refresh_done must swap the worker's index into the shared
    EventIndex object without replacing its identity."""
    cfg = _make_config()
    idx = EventIndex()
    sm = SyncManager(fs=MagicMock(), index=idx, sources={}, config=cfg)

    # Worker builds a fresh index with an event
    new_index = EventIndex()
    ev = ImmutableEvent.from_ical(BASIC_ICAL, "src1", config_tz=UTC)
    new_index.add(ev)

    original_id = id(idx)
    sm._on_refresh_done({
        "synced": ["src1"],
        "sessions": {}, "calendars": {}, "sources": {},
        "source_last_success": {}, "source_last_attempt": {},
        "last_sync_time": None,
        "sync_start": None, "sync_end": None,
        "new_index": new_index,
    })

    # Shared index now has the worker's event, identity preserved
    assert id(idx) == original_id
    assert "uid-1" in idx
    assert len(idx) == 1


# ----------------------------------------------------------------------
# _on_connect_all_done
# ----------------------------------------------------------------------

def test_on_connect_all_done_adds_sources():
    cfg = _make_config()
    idx = EventIndex()
    sources: dict = {}
    sm = SyncManager(fs=MagicMock(), index=idx, sources=sources, config=cfg)

    result = {
        "sources": {
            "caldav:Personal:cal1": {
                "id": "caldav:Personal:cal1",
                "name": "My Calendar",
                "color": "#ff0000",
                "account_name": "Personal",
                "read_only": False,
                "source_type": "caldav",
                "is_outdated": False,
            }
        },
        "sessions": {},
        "calendars": {},
        "source_last_success": {"caldav:Personal:cal1": datetime(2026, 1, 1, tzinfo=UTC)},
        "source_last_attempt": {"caldav:Personal:cal1": datetime(2026, 1, 1, tzinfo=UTC)},
        "last_sync_time": datetime(2026, 1, 1, tzinfo=UTC),
        "sync_start": datetime(2025, 1, 1, tzinfo=UTC),
        "sync_end": datetime(2026, 6, 1, tzinfo=UTC),
    }
    sm._on_connect_all_done(result)

    assert "caldav:Personal:cal1" in sm._sources
    assert sm._sources["caldav:Personal:cal1"].name == "My Calendar"


def test_on_connect_all_done_updates_existing_source():
    cfg = _make_config()
    idx = EventIndex()
    src = CalendarSource(id="caldav:Personal:cal1", name="Old", color="#000000",
                         read_only=False, is_outdated=True)
    sources = {"caldav:Personal:cal1": src}
    sm = SyncManager(fs=MagicMock(), index=idx, sources=sources, config=cfg)

    result = {
        "sources": {
            "caldav:Personal:cal1": {
                "id": "caldav:Personal:cal1",
                "name": "My Calendar",
                "color": "#ff0000",
                "account_name": "Personal",
                "read_only": False,
                "source_type": "caldav",
                "is_outdated": False,
            }
        },
        "sessions": {},
        "calendars": {},
        "source_last_success": {},
        "source_last_attempt": {},
        "last_sync_time": None,
        "sync_start": None,
        "sync_end": None,
    }
    sm._on_connect_all_done(result)

    # name is NOT overwritten (only read_only, is_outdated, color are updated)
    assert sources["caldav:Personal:cal1"].name == "Old"
    assert sources["caldav:Personal:cal1"].color == "#ff0000"
    assert sources["caldav:Personal:cal1"].is_outdated is False


# ----------------------------------------------------------------------
# _on_sync_pending_done
# ----------------------------------------------------------------------

def test_on_sync_pending_done_keeps_pending_for_confirmation(tmp_path):
    """PUT success is not confirmation.

    After a successful delete PUT, the pending op stays in pending.json
    marked as awaiting confirmation.  A later refresh that reads back the
    server state confirms the deletion (event absent from cache), and only
    then is the op removed.
    """
    cfg = _make_config()
    fs = EventFS(base=tmp_path)
    idx = EventIndex()
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}

    ev = ImmutableEvent.from_ical(BASIC_ICAL, "src1", config_tz=UTC)
    fs.save_event(ev)
    fs.add_pending(PendingOp(uid="uid-1", source_id="src1", operation="delete"))
    idx.add(ev)

    sm = SyncManager(fs=fs, index=idx, sources=sources, config=cfg)

    sent_op = fs.load_pending()[0]
    result = {"success": 1, "failed": 0, "done_uids": ["uid-1"],
              "sent": {"uid-1": SyncManager._op_signature(sent_op)},
              "last_sync_time": datetime.now()}
    sm._on_sync_pending_done(result)

    # Op is still pending (awaiting read-back confirmation)
    assert len(fs.load_pending()) == 1
    assert fs.load_pending()[0].uid == "uid-1"
    assert "uid-1" in sm._awaiting_confirmation.get("src1", set())

    # Now a refresh runs; server no longer returns the event → cache is
    # purged of it.  The pending delete is confirmed and dropped.
    fs.delete_event("src1", "uid-1")  # what replace_source does when the server omits it
    sm._confirm_pending_uids()

    assert len(fs.load_pending()) == 0
    assert "uid-1" not in sm._awaiting_confirmation.get("src1", set())


def _series_with_exdate(exdate_line):
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//\r\n"
        "BEGIN:VEVENT\r\nUID:uid-s\r\n"
        "DTSTART;TZID=Europe/Berlin:20261127T110000\r\n"
        "DTEND;TZID=Europe/Berlin:20261127T120000\r\n"
        "RRULE:FREQ=WEEKLY;BYDAY=FR\r\n" + exdate_line +
        "SUMMARY:Series\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def _awaiting_delete_instance(tmp_path, cached_ical):
    """SyncManager with a delete_instance op awaiting confirmation and
    *cached_ical* as the refreshed server copy of the series."""
    fs = EventFS(base=tmp_path)
    idx = EventIndex()
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    fs.save_event(ImmutableEvent.from_ical(cached_ical, "src1", config_tz=UTC))
    fs.add_pending(PendingOp(
        uid="uid-s", source_id="src1", operation="delete_instance",
        instance_start=datetime.fromisoformat("2026-11-27T11:00:00+01:00"),
    ))
    sm = SyncManager(fs=fs, index=idx, sources=sources, config=_make_config())
    sm._awaiting_confirmation["src1"] = {"uid-s"}
    return sm, fs


def test_delete_instance_confirmed_by_exdate_in_cache(tmp_path):
    """Regression: an instance delete leaves the series on the server, so
    absence never came and the op stayed pending forever.  It is confirmed
    when the refreshed master carries the EXDATE."""
    sm, fs = _awaiting_delete_instance(
        tmp_path,
        _series_with_exdate("EXDATE;TZID=Europe/Berlin:20261127T110000\r\n"))
    sm._confirm_pending_uids()
    assert fs.load_pending() == []
    assert "uid-s" not in sm._awaiting_confirmation.get("src1", set())


def test_delete_instance_not_confirmed_by_undefined_tzid(tmp_path):
    """An EXDATE under the undefined TZID "UTC+01:00" is not honoured by
    the server and does not confirm the deletion."""
    sm, fs = _awaiting_delete_instance(
        tmp_path,
        _series_with_exdate('EXDATE;TZID="UTC+01:00":20261127T110000\r\n'))
    sm._confirm_pending_uids()
    assert len(fs.load_pending()) == 1
    assert "uid-s" in sm._awaiting_confirmation["src1"]


def test_delete_instance_confirmation_refresh_window(tmp_path):
    """Regression: the confirmation window was read from ical_data only,
    which a delete_instance op lacks — the refresh ran with None..None
    and fetched nothing.  The window is anchored at instance_start and
    has the width of a regular refresh, so other occurrences bring the
    series back."""
    from backend.event import SYNC_WINDOW_PAST_DAYS, SYNC_WINDOW_FUTURE_DAYS
    fs = EventFS(base=tmp_path)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    fs.add_pending(PendingOp(
        uid="uid-s", source_id="src1", operation="delete_instance",
        instance_start=datetime.fromisoformat("2026-11-27T11:00:00+01:00"),
    ))
    sm = SyncManager(fs=fs, index=EventIndex(), sources=sources, config=_make_config())
    op = fs.load_pending()[0]
    result = {"success": 1, "failed": 0, "done_uids": ["uid-s"],
              "sent": {"uid-s": SyncManager._op_signature(op)},
              "last_sync_time": datetime.now()}
    with patch.object(sm, "_enqueue_refresh") as enqueue:
        sm._on_sync_pending_done(result)
    inst = datetime(2026, 11, 27, 11, 0)
    enqueue.assert_called_once_with(
        "src1",
        inst - timedelta(days=SYNC_WINDOW_PAST_DAYS + 1),
        inst + timedelta(days=SYNC_WINDOW_FUTURE_DAYS + 1),
    )


# ----------------------------------------------------------------------
# copy_state_from
# ----------------------------------------------------------------------

def test_copy_state_from():
    cfg = _make_config()
    sm1 = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    sm1._last_sync_time = datetime(2026, 1, 1, tzinfo=UTC)
    sm1._sync_windows.append((datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)))
    sm1._source_last_success["src1"] = datetime(2026, 1, 1, tzinfo=UTC)
    sm1._source_last_attempt["src1"] = datetime(2026, 1, 1, tzinfo=UTC)

    sm2 = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    sm2.copy_state_from(sm1)

    assert sm2._last_sync_time == sm1._last_sync_time
    assert sm2._sync_windows == sm1._sync_windows
    assert sm2._source_last_success == sm1._source_last_success
    assert sm2._source_last_attempt == sm1._source_last_attempt


# ----------------------------------------------------------------------
# _on_connect_all_done auto-color assignment
# ----------------------------------------------------------------------

def test_on_connect_all_done_assigns_color_when_empty():
    """When server reports no color, a random one is assigned."""
    cfg = _make_config()
    idx = EventIndex()
    sources: dict = {}
    sm = SyncManager(fs=MagicMock(), index=idx, sources=sources, config=cfg)

    result = {
        "sources": {
            "caldav:Personal:cal1": {
                "id": "caldav:Personal:cal1",
                "name": "No Color Cal",
                "color": "",
                "account_name": "Personal",
                "read_only": False,
                "source_type": "caldav",
                "is_outdated": False,
            }
        },
        "sessions": {},
        "calendars": {},
        "source_last_success": {},
        "source_last_attempt": {},
        "last_sync_time": None,
        "sync_start": None,
        "sync_end": None,
    }
    sm._on_connect_all_done(result)

    src = sm._sources["caldav:Personal:cal1"]
    assert src.color.startswith("#")
    assert len(src.color) == 7


# ----------------------------------------------------------------------
# _on_refresh_done
# ----------------------------------------------------------------------

def test_on_refresh_done_applies_state():
    cfg = _make_config()
    sources = {"src1": CalendarSource(id="src1", name="Cal1", color="#000000")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)

    result = {
        "synced": ["src1"],
        "sessions": {},
        "calendars": {},
        "sources": {
            "src1": {
                "color": "#ff0000",
                "read_only": False,
                "is_outdated": False,
            }
        },
        "source_last_success": {"src1": datetime(2026, 1, 1, tzinfo=UTC)},
        "source_last_attempt": {"src1": datetime(2026, 1, 1, tzinfo=UTC)},
        "last_sync_time": datetime(2026, 1, 1, tzinfo=UTC),
        "sync_start": datetime(2025, 12, 1, tzinfo=UTC),
        "sync_end": datetime(2026, 3, 1, tzinfo=UTC),
    }
    sm._on_refresh_done(result)

    assert sm._sources["src1"].color == "#ff0000"
    assert sm._last_sync_time == result["last_sync_time"]
    assert sm._source_last_success["src1"] == result["source_last_success"]["src1"]
    # Sync window should be recorded
    assert len(sm._sync_windows) == 1
    assert sm._sync_windows[0][0] == result["sync_start"]
    assert sm._sync_windows[0][1] == result["sync_end"]


def test_on_refresh_done_no_sync_time():
    """When no sync_time in result, last_sync_time is not updated."""
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    sm._on_refresh_done({
        "synced": [],
        "sessions": {}, "calendars": {}, "sources": {},
        "source_last_success": {}, "source_last_attempt": {},
        "last_sync_time": None, "sync_start": None, "sync_end": None,
    })
    assert sm._last_sync_time is None


# ----------------------------------------------------------------------
# refresh_due_in_background
# ----------------------------------------------------------------------

def test_refresh_due_in_background_dispatches():
    cfg = _make_config(refresh_interval=300)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    with patch('backend.sync_manager.dispatch_task') as mock:
        sm.refresh_due_in_background(
            datetime(2026, 1, 1), datetime(2026, 2, 1)
        )
        mock.assert_called_once()


def test_refresh_due_in_background_no_due():
    """No due sources → no dispatch."""
    cfg = _make_config(refresh_interval=300)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._source_last_attempt["src1"] = datetime.now()  # just synced
    with patch('backend.sync_manager.dispatch_task') as mock:
        sm.refresh_due_in_background(
            datetime(2026, 1, 1), datetime(2026, 2, 1)
        )
        mock.assert_not_called()


# ----------------------------------------------------------------------
# sync_pending_in_background
# ----------------------------------------------------------------------

def test_sync_pending_in_background_dispatches(tmp_path):
    cfg = _make_config()
    fs = EventFS(base=tmp_path)
    fs.add_pending(PendingOp(uid="u1", source_id="src1", operation="create"))
    sm = SyncManager(fs=fs, index=MagicMock(), sources={}, config=cfg)
    with patch('backend.sync_manager.dispatch_task') as mock:
        sm.sync_pending_in_background()
        mock.assert_called_once()


def test_sync_pending_in_background_no_ops():
    """No pending ops → no dispatch."""
    cfg = _make_config()
    fs = MagicMock()
    fs.load_pending.return_value = []
    sm = SyncManager(fs=fs, index=MagicMock(), sources={}, config=cfg)
    with patch('backend.sync_manager.dispatch_task') as mock:
        sm.sync_pending_in_background()
        mock.assert_not_called()


# ----------------------------------------------------------------------
# _sync_one
# ----------------------------------------------------------------------

def test_sync_one_missing_cal_info():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    op = PendingOp(uid="u1", source_id="src1", operation="create")
    ok = sm._sync_one(op, {}, {}, {})
    assert ok is False


def test_sync_one_missing_session():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    cal_info = MagicMock()
    src = CalendarSource(id="src1", name="Cal1", account_name="acc1")
    op = PendingOp(uid="u1", source_id="src1", operation="create")
    ok = sm._sync_one(op, {"src1": cal_info}, {}, {"src1": src})
    assert ok is False


def test_sync_one_create_missing_event():
    """If the pending event is not in pending_events/, create returns False."""
    cfg = _make_config()
    fs = MagicMock()
    fs.load_pending_event.return_value = None
    sm = SyncManager(fs=fs, index=MagicMock(), sources={}, config=cfg)
    cal_info = MagicMock()
    session = MagicMock()
    src = CalendarSource(id="src1", name="Cal1", account_name="acc1")
    op = PendingOp(uid="u1", source_id="src1", operation="create")
    ok = sm._sync_one(op, {"src1": cal_info}, {"acc1": session}, {"src1": src})
    assert ok is False


def test_sync_one_update_passes_uid_to_save():
    """An update must hand the UID to caldav_save_event so the PUT can target
    the href that holds it (not a derived <uid>.ics)."""
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    cal_info = MagicMock()
    session = MagicMock()
    src = CalendarSource(id="src1", name="Cal1", account_name="acc1")
    op = PendingOp(uid="u1", source_id="src1", operation="update", ical_data="X")
    with patch("backend.sync_manager.caldav_save_event", return_value=True) as save:
        ok = sm._sync_one(op, {"src1": cal_info}, {"acc1": session}, {"src1": src})
    assert ok is True
    save.assert_called_once_with(cal_info, "X", "u1")


def test_sync_one_create_passes_no_uid():
    """A create must not look up the UID: a duplicate is a real conflict."""
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    cal_info = MagicMock()
    session = MagicMock()
    src = CalendarSource(id="src1", name="Cal1", account_name="acc1")
    op = PendingOp(uid="u1", source_id="src1", operation="create", ical_data="X")
    with patch("backend.sync_manager.caldav_save_event", return_value=True) as save:
        ok = sm._sync_one(op, {"src1": cal_info}, {"acc1": session}, {"src1": src})
    assert ok is True
    save.assert_called_once_with(cal_info, "X", None)


def test_sync_one_delete_instance_no_start():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    op = PendingOp(uid="u1", source_id="src1", operation="delete_instance", instance_start=None)
    ok = sm._sync_one(op, {}, {}, {})
    assert ok is False


def test_sync_one_unknown_operation():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    op = PendingOp(uid="u1", source_id="src1", operation="unknown")
    cal_info = MagicMock()
    session = MagicMock()
    src = CalendarSource(id="src1", name="Cal1", account_name="acc1")
    ok = sm._sync_one(op, {"src1": cal_info}, {"acc1": session}, {"src1": src})
    assert ok is False


# ----------------------------------------------------------------------
# _try_connect_missing
# ----------------------------------------------------------------------

def test_try_connect_missing_no_accounts():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    result = sm._try_connect_missing()
    assert result == {"sessions": {}, "calendars": {}}

# ----------------------------------------------------------------------
# _do_connect_all (worker)
# ----------------------------------------------------------------------

def test_do_connect_all_caldav(tmp_path):
    cfg = _make_config()
    fs = EventFS(base=tmp_path)
    idx = EventIndex()
    sources = {}
    acc = MagicMock()
    acc.name = "Personal"
    acc.url = "https://nc.example.com"
    acc.username = "user"
    acc.get_password = MagicMock(return_value="pw")
    cfg.nextcloud_accounts = [acc]
    sm = SyncManager(fs=fs, index=idx, sources=sources, config=cfg)

    with patch("backend.sync_manager.caldav_connect") as mock_connect, \
         patch("backend.sync_manager.caldav_list_calendars") as mock_list, \
         patch("backend.sync_manager.caldav_fetch_events") as mock_fetch:
        mock_connect.return_value = MagicMock()
        mock_cal = MagicMock()
        mock_cal.id = "cal1"
        mock_cal.name = "Cal1"
        mock_cal.color = "#ff0000"
        mock_cal.writable = True
        mock_list.return_value = [mock_cal]
        mock_fetch.return_value = [(BASIC_ICAL, "/cal/ev1.ics")]
        result = sm._do_connect_all(
            datetime(2025, 1, 1, tzinfo=UTC),
            datetime(2026, 6, 1, tzinfo=UTC),
        )

    sid = "caldav:Personal:cal1"
    assert sid in result["calendars"]
    # _do_connect_all no longer fetches events — it only discovers calendars.
    # Event fetching is done by the subsequent refresh in the queue.
    assert sid in result["sources"]
    assert result["sources"][sid]["name"] == "Cal1"


def test_do_connect_all_no_accounts(tmp_path):
    cfg = _make_config()
    fs = EventFS(base=tmp_path)
    idx = EventIndex()
    sm = SyncManager(fs=fs, index=idx, sources={}, config=cfg)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = datetime(2026, 6, 1, tzinfo=UTC)
    result = sm._do_connect_all(start, end)
    assert result["sessions"] == {}
    assert result["calendars"] == {}
    assert result["sync_start"] == start
    assert result["sync_end"] == end


# ----------------------------------------------------------------------
# _do_sync_pending (worker)
# ----------------------------------------------------------------------

def test_do_sync_pending_success(tmp_path):
    cfg = _make_config()
    fs = EventFS(base=tmp_path)
    idx = EventIndex()
    sources = {"src1": CalendarSource(id="src1", name="Cal1", account_name="acc1")}
    sm = SyncManager(fs=fs, index=idx, sources=sources, config=cfg)
    fs.add_pending(PendingOp(uid="u1", source_id="src1", operation="create"))
    with patch.object(sm, "_sync_one", return_value=True):
        result = sm._do_sync_pending({}, {}, sources, {}, {}, {})
    assert result["success"] == 1
    assert result["done_uids"] == ["u1"]


def test_do_sync_pending_failure_counts(tmp_path):
    cfg = _make_config()
    fs = EventFS(base=tmp_path)
    idx = EventIndex()
    sources = {"src1": CalendarSource(id="src1", name="Cal1", account_name="acc1")}
    sm = SyncManager(fs=fs, index=idx, sources=sources, config=cfg)
    fs.add_pending(PendingOp(uid="u1", source_id="src1", operation="delete"))
    with patch.object(sm, "_sync_one", return_value=False):
        result = sm._do_sync_pending({}, {}, sources, {}, {}, {})
    assert result["success"] == 0
    assert result["failed"] == 1
    assert result["done_uids"] == []


def _awaiting_create(tmp_path, sent_ical, current_ical, sent_ago_s):
    """SyncManager whose create op for u1 was sent *sent_ago_s* seconds
    ago with *sent_ical*; pending.json now holds *current_ical*."""
    fs = EventFS(base=tmp_path)
    sources = {"src1": CalendarSource(id="src1", name="Cal1", account_name="acc1")}
    sm = SyncManager(fs=fs, index=EventIndex(), sources=sources, config=_make_config())
    sent = PendingOp(uid="u1", source_id="src1", operation="create", ical_data=sent_ical)
    fs.add_pending(PendingOp(uid="u1", source_id="src1", operation="create", ical_data=current_ical))
    awaiting = {"src1": {"u1"}}
    attempt = {"u1": datetime.now() - timedelta(seconds=sent_ago_s)}
    sent_ops = {"u1": SyncManager._op_signature(sent)}
    return sm, sources, awaiting, attempt, sent_ops


def test_do_sync_pending_skips_op_awaiting_confirmation(tmp_path):
    """Regression: the loop ran over all ops instead of the filtered ones,
    so an op awaiting confirmation was re-sent on every pass."""
    sm, sources, awaiting, attempt, sent_ops = _awaiting_create(
        tmp_path, BASIC_ICAL, BASIC_ICAL, sent_ago_s=10)
    with patch.object(sm, "_sync_one", return_value=True) as sync_one:
        result = sm._do_sync_pending({}, {}, sources, awaiting, attempt, sent_ops)
    sync_one.assert_not_called()
    assert result["skipped_uids"] == ["u1"]


def test_do_sync_pending_resends_after_ttl(tmp_path):
    sm, sources, awaiting, attempt, sent_ops = _awaiting_create(
        tmp_path, BASIC_ICAL, BASIC_ICAL, sent_ago_s=10_000)  # far past the TTL
    with patch.object(sm, "_sync_one", return_value=True) as sync_one:
        result = sm._do_sync_pending({}, {}, sources, awaiting, attempt, sent_ops)
    sync_one.assert_called_once()
    assert result["done_uids"] == ["u1"]


def test_do_sync_pending_sends_newer_edit_while_awaiting(tmp_path):
    """A newer edit of a uid whose earlier PUT awaits confirmation is
    sent right away, not held back until the TTL expires."""
    newer = BASIC_ICAL.replace("SUMMARY:Test", "SUMMARY:Edited")
    sm, sources, awaiting, attempt, sent_ops = _awaiting_create(
        tmp_path, BASIC_ICAL, newer, sent_ago_s=10)
    with patch.object(sm, "_sync_one", return_value=True) as sync_one:
        result = sm._do_sync_pending({}, {}, sources, awaiting, attempt, sent_ops)
    sync_one.assert_called_once()
    assert result["sent"]["u1"][2] == newer



# ----------------------------------------------------------------------
# _refresh_ics (worker)
# ----------------------------------------------------------------------

ICS_ICAL = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "PRODID:-//Test//\r\n"
    "BEGIN:VEVENT\r\n"
    "DTSTART:20260101T100000Z\r\n"
    "DTEND:20260101T110000Z\r\n"
    "SUMMARY:Holiday\r\n"
    "UID:ics-1\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def _ics_fixture(tmp_path):
    """SyncManager with one ICS subscription configured (URL from config)."""
    cfg = _make_config()
    sub = MagicMock()
    sub.name = "Holidays"
    sub.url = "https://example.com/h.ics"
    sub.refresh_interval = None
    sub.outdate_threshold = None
    cfg.ics_subscriptions = [sub]
    fs = EventFS(base=tmp_path)
    sources = {"ics:Holidays": CalendarSource(id="ics:Holidays", name="Holidays", source_type="ics")}
    return SyncManager(fs=fs, index=EventIndex(), sources=sources, config=cfg), fs


def test_refresh_ics_ok(tmp_path):
    sm, fs = _ics_fixture(tmp_path)
    with patch("backend.sync_manager.ics_fetch", return_value=ICS_ICAL), \
         patch("backend.sync_manager.ics_parse_events", return_value=[ICS_ICAL]):
        result = sm._refresh_ics(
            "ics:Holidays", datetime.now(UTC),
            datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC),
        )
    assert result["ok"] is True
    events = fs.list_events("ics:Holidays")
    assert len(events) == 1


def test_refresh_ics_fetch_fails(tmp_path):
    sm, fs = _ics_fixture(tmp_path)
    with patch("backend.sync_manager.ics_fetch", return_value=None):
        result = sm._refresh_ics(
            "ics:Holidays", datetime.now(UTC),
            datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC),
        )
    assert result["ok"] is False


def test_refresh_ics_not_icalendar_keeps_cached_events(tmp_path):
    """Regression: an HTML error page must not erase the subscription.

    The feed answered with a non-calendar body (expired session, proxy
    error, truncated download).  Reading that as "no events" used to
    replace the cached feed with nothing and leave it empty until a
    later fetch happened to succeed.
    """
    sm, fs = _ics_fixture(tmp_path)
    with patch("backend.sync_manager.ics_fetch", return_value=ICS_ICAL), \
         patch("backend.sync_manager.ics_parse_events", return_value=[ICS_ICAL]):
        sm._refresh_ics(
            "ics:Holidays", datetime.now(UTC),
            datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC),
        )
    assert len(fs.list_events("ics:Holidays")) == 1

    with patch("backend.sync_manager.ics_fetch", return_value="<html>Log in</html>"), \
         patch("backend.sync_manager.ics_parse_events", return_value=None):
        result = sm._refresh_ics(
            "ics:Holidays", datetime.now(UTC),
            datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC),
        )
    assert result["ok"] is False
    assert len(fs.list_events("ics:Holidays")) == 1     # cache survives


def test_refresh_ics_long_uid(tmp_path):
    """Regression: NAME_MAX-busting UIDs must not abort the whole feed.

    Exchange "availability" subscriptions carry UIDs holding a busy-time
    blob; hex-encoding one overruns the 255-byte file-name limit, the
    write raised OSError, and the source synced nothing at all — the
    download looked flaky because it depended on which events the feed
    happened to contain.
    """
    long_uid = ("busy-040000008200E00074C5B7101A82E00800000000F834F45EF356DD01"
                "0000000000000000100000003046CD5A69826F41B9A2E6BEF1134317"
                "-mod@kubux.net")
    feed = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Test//\r\n"
        "BEGIN:VEVENT\r\n"
        "DTSTART:20260101T100000Z\r\n"
        "DTEND:20260101T110000Z\r\n"
        "SUMMARY:Busy\r\n"
        f"UID:{long_uid}\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    sm, fs = _ics_fixture(tmp_path)
    with patch("backend.sync_manager.ics_fetch", return_value=feed):
        result = sm._refresh_ics(          # parses for real, no mock
            "ics:Holidays", datetime.now(UTC),
            datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC),
        )
    assert result["ok"] is True
    assert [e.uid for e in fs.list_events("ics:Holidays")] == [long_uid]


# ----------------------------------------------------------------------
# Regression: failed refresh must not record a sync window (would make
# is_range_covered claim the stale cache is fresh and suppress refetch)
# ----------------------------------------------------------------------

def test_on_refresh_done_no_window_on_failed_refresh():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    sm._on_refresh_done({
        "synced": [],
        "sessions": {}, "calendars": {}, "sources": {},
        "source_last_success": {}, "source_last_attempt": {},
        "last_sync_time": None,
        "sync_start": datetime(2025, 12, 1, tzinfo=UTC),
        "sync_end": datetime(2026, 3, 1, tzinfo=UTC),
    })
    assert sm._sync_windows == []


def test_on_refresh_done_records_window_when_synced():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    sm._on_refresh_done({
        "synced": ["src1"],
        "sessions": {}, "calendars": {}, "sources": {},
        "source_last_success": {}, "source_last_attempt": {},
        "last_sync_time": None,
        "sync_start": datetime(2025, 12, 1, tzinfo=UTC),
        "sync_end": datetime(2026, 3, 1, tzinfo=UTC),
    })
    assert len(sm._sync_windows) == 1


# ----------------------------------------------------------------------
# Regression: last_sync_time of a source must not be wiped when that
# source was not part of the refresh round's successes
# ----------------------------------------------------------------------

def test_on_refresh_done_preserves_last_sync_time_for_unsynced_source():
    cfg = _make_config()
    prev = datetime(2026, 1, 1, tzinfo=UTC)
    src = CalendarSource(id="src1", name="Cal1")
    src.last_sync_time = prev
    sources = {"src1": src}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._on_refresh_done({
        "synced": ["src1"],
        "sessions": {}, "calendars": {},
        "sources": {"src1": {"color": "#ff0000", "read_only": False, "is_outdated": False}},
        "source_last_success": {},  # src1 not in this round's successes
        "source_last_attempt": {},
        "last_sync_time": None,
        "sync_start": None, "sync_end": None,
    })
    assert src.last_sync_time == prev


# ----------------------------------------------------------------------
# _enqueue_refresh merge — pending slot must not drop viewport windows
# ----------------------------------------------------------------------

def test_enqueue_refresh_merges_windows_union():
    """A second enqueue must not discard the first request's window."""
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    sm._sync_running = True  # force queueing, no dispatch

    past_start = datetime(2026, 1, 1)
    past_end = datetime(2026, 2, 1)
    sm._enqueue_refresh(None, past_start, past_end)

    now_start = datetime(2026, 6, 1)
    now_end = datetime(2026, 12, 1)
    sm._enqueue_refresh(None, now_start, now_end)

    assert sm._pending_refresh is not None
    source_id, w_start, w_end = sm._pending_refresh
    assert source_id is None
    assert w_start == past_start   # union keeps the far-past start
    assert w_end == now_end        # and the latest end


def test_enqueue_refresh_all_sources_wins_over_specific_source():
    cfg = _make_config()
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources={}, config=cfg)
    sm._sync_running = True

    sm._enqueue_refresh("src1", datetime(2026, 1, 1), datetime(2026, 2, 1))
    sm._enqueue_refresh(None, datetime(2026, 6, 1), datetime(2026, 7, 1))

    source_id, w_start, w_end = sm._pending_refresh
    assert source_id is None
    assert w_start == datetime(2026, 1, 1)
    assert w_end == datetime(2026, 7, 1)


def test_refresh_due_forwards_window():
    """refresh_due_in_background passes the given window to the queue."""
    cfg = _make_config(refresh_interval=300)
    sources = {"src1": CalendarSource(id="src1", name="Cal1")}
    sm = SyncManager(fs=MagicMock(), index=MagicMock(), sources=sources, config=cfg)
    sm._sync_running = True

    start = datetime(2026, 1, 1)
    end = datetime(2026, 2, 1)
    sm.refresh_due_in_background(start, end)

    assert sm._pending_refresh == (None, start, end)
