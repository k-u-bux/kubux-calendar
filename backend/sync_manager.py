"""
Sync manager for Kubux Calendar v2.

Orchestrates all network I/O through :mod:`task_dispatch` and keeps
:class:`EventFS`, :class:`EventIndex`, and the GUI in sync.

Every network call runs in a background thread via ``dispatch_task``.
Results are delivered to the main thread through the dispatcher's
Qt-signal mechanism; the manager then updates EventFS / EventIndex
and fires the user-supplied *on_change* callback.

Concurrent sync requests are serialised: a queue holds pending
(source_id, sync_start, sync_end) tuples.  Only one runs at a time.
"""

from collections import namedtuple
from datetime import datetime, timedelta
from typing import Optional, Callable

import pytz

from library.color_utils import get_unused_color
from .event import (
    ImmutableEvent, CalendarSource,
    SYNC_WINDOW_PAST_DAYS, SYNC_WINDOW_FUTURE_DAYS,
    ical_events_match, instance_excluded, PENDING_OP_TO_STATE,
)
from .event_fs import EventFS, SourceMeta, PendingOp
from .event_index import EventIndex
from .network_ops import (
    DAVSession, CalendarInfo,
    caldav_connect, caldav_list_calendars, caldav_fetch_events,
    caldav_save_event, caldav_delete_event, caldav_add_exdate,
    ics_fetch, ics_parse_events,
)
from library.task_dispatch import dispatch_task
from library.log import debug_log, Level


class SyncManager:
    """
    Manages background synchronisation between server sources and
    the local filesystem cache / in-memory index.

    Not a QObject — it fires plain Python callbacks.  The EventStore
    facade wires those callbacks to Qt signals.
    """

    def __init__(
        self,
        fs: EventFS,
        index: EventIndex,
        sources: dict[str, CalendarSource],
        config,                          # backend.config.Config
        on_change: Optional[Callable[[], None]] = None,
        on_sync_status: Optional[Callable[[], None]] = None,
    ):
        self._fs = fs
        self._index = index
        self._sources = sources          # shared reference with EventStore
        self._config = config
        self._on_change = on_change
        self._on_sync_status = on_sync_status

        # Cached timezone object (avoids repeated pytz.timezone() calls)
        self._config_tz = pytz.timezone(config.timezone)

        # CalDAV runtime state (populated by connect)
        self._sessions: dict[str, DAVSession] = {}          # account_name → session
        self._calendars: dict[str, CalendarInfo] = {}       # source_id → CalendarInfo

        # Timing
        self._last_sync_time: Optional[datetime] = None
        self._source_last_attempt: dict[str, datetime] = {}
        self._source_last_success: dict[str, datetime] = {}

        # Sync windows — each is (start, end, sync_time).  A viewport is
        # covered if any non-stale window contains it.  Windows older than
        # outdate_threshold are pruned on each check.
        self._sync_windows: list[tuple[datetime, datetime, datetime]] = []

        # Single pending refresh slot.  When a new request arrives while
        # a refresh is running, it is MERGED into this slot (union of
        # windows) — see _enqueue_refresh.
        self._pending_refresh: Optional[tuple] = None
        self._sync_running: bool = False

        # UIDs whose PUT succeeded but have not yet been *confirmed* by a
        # read-back.  Mapping source_id → set[uid].  The pending op stays
        # in pending.json until a refresh returns matching data; only then
        # is the op removed (see _confirm_pending_uids).  UIDs in this
        # structure are skipped by sync_pending_in_background so the timer
        # does not re-PUT the same change while awaiting confirmation.
        # A uid that remains unconfirmed for > CONFIRMATION_TTL seconds
        # will be re-PUT (see _do_sync_pending).
        self._awaiting_confirmation: dict[str, set[str]] = {}
        self._confirmation_attempt_time: dict[str, datetime] = {}
        # uid → signature of the op that was sent (see _op_signature).
        # Only that exact op is skipped while awaiting confirmation; a
        # newer edit of the same uid is sent right away.
        self._sent_ops: dict[str, tuple] = {}
        self._CONFIRMATION_TTL = 300  # 5 minutes before re-PUT

    # ------------------------------------------------------------------
    # State transfer (for EventStore.clone)
    # ------------------------------------------------------------------

    def copy_state_from(self, other: 'SyncManager') -> None:
        """Transfer runtime sync state from *other* to this fresh SyncManager.

        Used by :meth:`EventStore.clone` to preserve sync timing and live
        CalDAV sessions so the cloned store does not trigger a full re-fetch.
        """
        self._last_sync_time = other._last_sync_time
        self._sync_windows = list(other._sync_windows)
        self._source_last_attempt = dict(other._source_last_attempt)
        self._source_last_success = dict(other._source_last_success)
        self._sessions = dict(other._sessions)       # share live connections
        self._calendars = dict(other._calendars)      # share calendar metadata

    # ------------------------------------------------------------------
    # Public properties
    # ------------------------------------------------------------------

    @property
    def last_sync_time(self) -> Optional[datetime]:
        return self._last_sync_time

    def is_range_covered(self, start: datetime, end: datetime) -> bool:
        """Return True if *start*..*end* is covered by a non-stale sync window."""
        now = datetime.now(pytz.UTC)
        stale: list[tuple[datetime, datetime, datetime]] = []
        covered = False
        for w_start, w_end, sync_time in self._sync_windows:
            threshold = self._config.outdate_threshold
            if (now - sync_time).total_seconds() > threshold:
                stale.append((w_start, w_end, sync_time))
                continue
            if start >= w_start and end <= w_end:
                covered = True
        # Prune stale windows
        for s in stale:
            self._sync_windows.remove(s)
        return covered

    def source_last_success(self, source_id: str) -> Optional[datetime]:
        return self._source_last_success.get(source_id)

    def source_last_attempt(self, source_id: str) -> Optional[datetime]:
        return self._source_last_attempt.get(source_id)

    def is_source_outdated(self, source_id: str) -> bool:
        threshold = self.source_outdate_threshold(source_id)
        last_attempt = self._source_last_attempt.get(source_id)
        last_success = self._source_last_success.get(source_id)
        # No sync attempted yet this session — data is "unverified" not stale
        if last_attempt is None:
            return False
        # Sync was attempted but never succeeded — data is stale
        if last_success is None:
            return True
        # Sync succeeded but too long ago
        return (datetime.now() - last_success).total_seconds() > threshold

    def get_calendar_info(self, source_id: str) -> Optional[CalendarInfo]:
        return self._calendars.get(source_id)

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------

    def source_refresh_interval(self, source_id: str) -> int:
        """Per-source or global refresh interval in seconds."""
        # Check per-source config from account/subscription
        for acc in self._config.nextcloud_accounts:
            if source_id.startswith(f"caldav:{acc.name}:"):
                if acc.refresh_interval is not None:
                    return acc.refresh_interval
        for sub in self._config.ics_subscriptions:
            sid = f"ics:{sub.name}"
            if sid == source_id:
                if sub.refresh_interval is not None:
                    return sub.refresh_interval
        return self._config.refresh_interval

    def source_outdate_threshold(self, source_id: str) -> int:
        for acc in self._config.nextcloud_accounts:
            if source_id.startswith(f"caldav:{acc.name}:"):
                if acc.outdate_threshold is not None:
                    return acc.outdate_threshold
        for sub in self._config.ics_subscriptions:
            sid = f"ics:{sub.name}"
            if sid == source_id:
                if sub.outdate_threshold is not None:
                    return sub.outdate_threshold
        return self._config.outdate_threshold

    def ics_url(self, source_id: str) -> Optional[str]:
        """URL of the ICS subscription behind *source_id*, or None.

        Derived from the config rather than kept in a second map, so a
        subscription is fetchable on *every* refresh path — a registry
        that only some entry points filled would silently skip the feed
        on the others.
        """
        for sub in self._config.ics_subscriptions:
            if f"ics:{sub.name}" == source_id:
                return sub.url
        return None

    # ------------------------------------------------------------------
    # Source registration / removal
    # ------------------------------------------------------------------

    def _remove_source(self, source_id: str) -> None:
        """Remove a source and all its data from local state.

        If the source has pending "create" operations (unsaved user data),
        marks it as orphaned instead of removing it so the user can rescue
        their events.
        """
        pending = self._fs.load_pending()
        creates = [op for op in pending
                   if op.source_id == source_id and op.operation == "create"]

        if creates:
            src = self._sources.get(source_id)
            if src:
                src.is_orphaned = True
            return

        # Remove non-create pending ops for this source — they can never succeed
        remaining = [op for op in pending if op.source_id != source_id]
        self._fs.save_pending(remaining)

        # Clean up all local state
        self._sources.pop(source_id, None)
        self._calendars.pop(source_id, None)
        self._source_last_success.pop(source_id, None)
        self._source_last_attempt.pop(source_id, None)
        self._fs.purge_source(source_id)

    # ------------------------------------------------------------------
    # Shared worker helpers
    # ------------------------------------------------------------------

    def _connect_account(self, account) -> tuple:
        """Connect a CalDAV account and list its calendars.

        Returns ``(session, calendars)`` on success, ``(None, [])`` on failure.
        Runs in a worker thread — never mutates shared state.
        """
        try:
            pw = account.get_password(self._config.password_program)
            session = caldav_connect(account.url, account.username, pw, account.name)
            calendars = caldav_list_calendars(session)
            return session, calendars
        except Exception as e:
            debug_log(Level.ERROR, f"sync: CalDAV error for {account.name}: {e}")
            return None, []

    def _register_calendars(self, result: dict, session, account, calendars, now) -> None:
        """Register a connected account's calendars into a worker result dict.

        Populates ``sessions``, ``calendars``, ``sources`` and per-source
        timing for every calendar the server reported.
        """
        result["sessions"][account.name] = session
        for cal_info in calendars:
            source_id = f"caldav:{account.name}:{cal_info.id}"
            result["calendars"][source_id] = cal_info
            # Snapshot of source fields to apply on main thread
            result["sources"][source_id] = {
                "id": source_id,
                "name": cal_info.name,
                "color": cal_info.color,
                "account_name": account.name,
                "read_only": not cal_info.writable,
                "source_type": "caldav",
                "is_outdated": False,
            }
            result["source_last_attempt"][source_id] = now
            # Mark last_success so the source is not treated as outdated
            # even though we haven't fetched events yet.
            result["source_last_success"][source_id] = now

    def _detect_removed_sources(self, result: dict, ids) -> None:
        """Detect CalDAV sources that existed locally but are missing from the
        server response — only for accounts that connected successfully.
        Stores the result under ``removed_sources``."""
        removed = []
        for sid in ids:
            src = self._sources.get(sid)
            if src and src.source_type == "caldav":
                if src.account_name in result.get("sessions", {}):
                    if sid not in result.get("calendars", {}):
                        removed.append(sid)
        result["removed_sources"] = removed

    @staticmethod
    def _bump_success(result: dict, sid: str, fetch_result: dict, now: datetime) -> None:
        """Apply a successful per-source fetch result into the worker result dict."""
        result["synced"].append(sid)
        result["source_last_success"][sid] = fetch_result.get("last_success", now)
        if "source_data" in fetch_result:
            result["sources"][sid] = fetch_result["source_data"]

    def _record_source_success(self, result: dict, source_id: str, name: str,
                               color: str, account_name: str, read_only: bool,
                               source_type: str, now: datetime) -> None:
        """Record a successful per-source fetch: source_data + SourceMeta.

        Shared by the CalDAV and ICS fetch paths — both persist the same
        metadata shape and snapshot the source fields for the main thread.
        """
        result["source_data"] = {
            "id": source_id,
            "name": name,
            "color": color,
            "account_name": account_name,
            "read_only": read_only,
            "source_type": source_type,
            "is_outdated": False,
        }
        result["last_success"] = now
        self._fs.save_source_meta(SourceMeta(
            source_id=source_id, name=name, color=color,
            read_only=read_only, source_type=source_type,
            account_name=account_name, last_success=now,
        ))

    # ------------------------------------------------------------------
    # Connect & discover (background) — sessions only, no event fetching
    # ------------------------------------------------------------------

    def connect_all_in_background(
        self,
        sync_start: datetime,
        sync_end: datetime,
    ) -> None:
        """Connect to every configured CalDAV account, in background.

        Discovers calendars and builds sessions.  Does NOT fetch events —
        that is done by the first refresh in the queue.

        *sync_start* / *sync_end* are forwarded to the subsequent refresh
        so the initial fetch covers the right window.
        """
        dispatch_task(self._on_connect_all_done, self._do_connect_all, sync_start, sync_end)

    def _do_connect_all(
        self,
        sync_start: datetime,
        sync_end: datetime,
    ) -> dict:
        """Runs in worker thread.  Connects, discovers calendars, returns metadata."""
        now = datetime.now()

        result: dict = {
            "sessions": {},
            "calendars": {},
            "sources": {},          # source_id → CalendarSource data dict
            "source_last_success": {},
            "source_last_attempt": {},
            "last_sync_time": now,
            "sync_start": sync_start,
            "sync_end": sync_end,
        }
        debug_log(Level.DEBUG, f"sync: _do_connect_all running, accounts={len(self._config.nextcloud_accounts)}, ics_urls={len(self._config.ics_subscriptions)}")

        # --- CalDAV -------------------------------------------------------
        for account in self._config.nextcloud_accounts:
            debug_log(Level.DEBUG, f"sync: connecting CalDAV account '{account.name}' at {account.url}")
            session, calendars = self._connect_account(account)
            if session is None:
                continue
            debug_log(Level.DEBUG, f"sync: found {len(calendars)} calendars for {account.name}")
            self._register_calendars(result, session, account, calendars, now)

        # --- ICS — just register source metadata, no fetch yet ------------
        for sub in self._config.ics_subscriptions:
            source_id = f"ics:{sub.name}"
            debug_log(Level.DEBUG, f"sync: registering ICS {source_id} for later fetch")
            result["source_last_attempt"][source_id] = now
            result["source_last_success"][source_id] = now
            src = self._sources.get(source_id)
            if src:
                result["sources"][source_id] = {
                    "id": source_id,
                    "name": src.name,
                    "color": src.color,
                    "read_only": True,
                    "source_type": "ics",
                    "is_outdated": False,
                }

        # Detect CalDAV sources that existed locally but are missing from the
        # server response — only for accounts that connected successfully.
        self._detect_removed_sources(result, list(self._sources.keys()))

        return result

    def _on_connect_all_done(self, result):
        """Main-thread callback — applies sessions, then enqueues a full refresh."""
        debug_log(Level.DEBUG, f"sync: connect_all done — {len(result.get('sessions', {}))} sessions, {len(result.get('calendars', {}))} calendars")

        # Apply sessions
        self._sessions.update(result.get("sessions", {}))
        # Apply calendars
        self._calendars.update(result.get("calendars", {}))
        # Apply sources: create new, update existing
        for sid, src_data in result.get("sources", {}).items():
            existing = self._sources.get(sid)
            if existing:
                existing.read_only = src_data["read_only"]
                existing.is_outdated = src_data["is_outdated"]
                existing.color = src_data["color"]
                existing.account_name = src_data.get("account_name", existing.account_name)
            else:
                color = src_data["color"]
                if not color:
                    used = [s.color for s in self._sources.values()]
                    color = get_unused_color(used)
                self._sources[sid] = CalendarSource(
                    id=src_data["id"],
                    name=src_data["name"],
                    color=color,
                    account_name=src_data["account_name"],
                    read_only=src_data["read_only"],
                    source_type=src_data["source_type"],
                )
        # Apply timing
        self._source_last_success.update(result.get("source_last_success", {}))
        self._source_last_attempt.update(result.get("source_last_attempt", {}))
        self._last_sync_time = result.get("last_sync_time")

        # Remove sources that were deleted on the server
        for sid in result.get("removed_sources", []):
            self._remove_source(sid)

        if self._on_change:
            self._on_change()
        if self._on_sync_status:
            self._on_sync_status()

        # Now enqueue a full refresh to actually fetch events.
        # The queue will serialise this with any already-pending refresh.
        sync_start = result.get("sync_start")
        sync_end = result.get("sync_end")
        self._enqueue_refresh(None, sync_start, sync_end)

    # ------------------------------------------------------------------
    # Refresh queue — serialises all event-fetching tasks
    # ------------------------------------------------------------------

    def _enqueue_refresh(
        self,
        source_id: Optional[str],
        sync_start: datetime,
        sync_end: datetime,
    ) -> None:
        """Queue a refresh request.  Dispatches if idle.

        When a request is already pending, the two are *merged* instead
        of the new one overwriting the old: the sync window becomes the
        union of both ranges and a request for all sources
        (``source_id=None``) wins over a source-specific one.  This
        prevents a viewport-anchored request (e.g. the user navigated
        far into the past) from being silently discarded when the
        auto-refresh timer or Reload enqueues shortly after.
        """
        if self._pending_refresh is not None:
            p_source, p_start, p_end = self._pending_refresh
            # source_id=None (all sources) supersedes a specific source
            if p_source is None:
                source_id = None
            # Union of both windows — None-safe: a pending refresh may carry
            # None bounds (e.g. a delete op has no ical_data to derive a
            # window from).  Keep whichever bound is not None.
            if p_start is not None and sync_start is not None:
                sync_start = min(p_start, sync_start)
            elif p_start is not None:
                sync_start = p_start
            if p_end is not None and sync_end is not None:
                sync_end = max(p_end, sync_end)
            elif p_end is not None:
                sync_end = p_end

        self._pending_refresh = (source_id, sync_start, sync_end)
        self._dispatch_next_if_idle()

    def _dispatch_next_if_idle(self) -> None:
        """If no refresh is running and a pending request exists, dispatch it."""
        if self._sync_running:
            return
        if self._pending_refresh is None:
            return
        source_id, sync_start, sync_end = self._pending_refresh
        self._pending_refresh = None
        self._sync_running = True
        debug_log(Level.DEBUG, f"sync: dispatching refresh (source_id={source_id})")
        dispatch_task(self._on_refresh_done,
                      self._do_refresh, source_id, sync_start, sync_end)

    def refresh_in_background(
        self,
        source_id: Optional[str],
        sync_start: datetime,
        sync_end: datetime,
    ) -> None:
        """Refresh one or all sources.  Queued if another sync is running."""
        debug_log(Level.DEBUG, f"sync: refresh_in_background (source_id={source_id})")
        self._enqueue_refresh(source_id, sync_start, sync_end)

    def refresh_due_in_background(
        self,
        sync_start: datetime,
        sync_end: datetime,
    ) -> None:
        """Refresh sources that are due.  Queued if another sync is running."""
        due = self.get_sources_needing_refresh()
        if not due:
            return
        # A single refresh with source_id=None covers all sources,
        # which will refresh the overdue ones.  Queue it.
        self._enqueue_refresh(None, sync_start, sync_end)

    # ------------------------------------------------------------------
    # Refresh — worker (does the actual file I/O)
    # ------------------------------------------------------------------

    def _do_refresh(
        self,
        source_id: Optional[str],
        sync_start: datetime,
        sync_end: datetime,
    ) -> dict:
        """Runs in worker thread.  Returns result dict — no shared state mutation."""
        now = datetime.now()

        result: dict = {
            "synced": [],
            "sessions": {},
            "calendars": {},
            "sources": {},          # source_id → {color, read_only, is_outdated}
            "source_last_success": {},
            "source_last_attempt": {},
            "last_sync_time": None,
            "sync_start": sync_start,
            "sync_end": sync_end,
        }

        # Try to connect any missing CalDAV sessions
        connect_result = self._try_connect_missing()
        result["sessions"].update(connect_result["sessions"])
        result["calendars"].update(connect_result["calendars"])

        ids = [source_id] if source_id else list(self._sources.keys())
        debug_log(Level.DEBUG, f"sync: _do_refresh sources={ids}")

        # Group CalDAV sources by account so we connect once per account
        caldav_by_account: dict[str, list[str]] = {}
        ics_ids: list[str] = []
        for sid in ids:
            src = self._sources.get(sid)
            if src is None:
                continue
            if src.source_type == "caldav":
                caldav_by_account.setdefault(src.account_name, []).append(sid)
            elif src.source_type == "ics":
                ics_ids.append(sid)

        # Refresh CalDAV — connect once per account, then fetch per calendar
        for account_name, source_ids in caldav_by_account.items():
            debug_log(Level.DEBUG, f"sync: connecting CalDAV account '{account_name}' for {len(source_ids)} calendars")
            session = result["sessions"].get(account_name)
            if session is None:
                # Find matching account config and connect
                acc = next((a for a in self._config.nextcloud_accounts if a.name == account_name), None)
                if acc is None:
                    debug_log(Level.DEBUG, f"sync: no account config for {account_name}")
                    continue
                session, _ = self._connect_account(acc)
                if session is None:
                    continue

            # List calendars once per account
            try:
                calendars = caldav_list_calendars(session)
                result["sessions"][account_name] = session
            except Exception as e:
                debug_log(Level.ERROR, f"sync: list calendars failed for {account_name}: {e}")
                continue

            # Build lookup: source_id → CalendarInfo
            cal_info_map: dict[str, CalendarInfo] = {}
            for cal_info in calendars:
                cid = f"caldav:{account_name}:{cal_info.id}"
                cal_info_map[cid] = cal_info
                result["calendars"][cid] = cal_info

            # Fetch each source
            for sid in source_ids:
                result["source_last_attempt"][sid] = now
                cal_info = cal_info_map.get(sid)
                if cal_info is None:
                    debug_log(Level.DEBUG, f"sync:   {sid} not found in server calendar list")
                    continue
                try:
                    fetch_result = self._fetch_caldav_source(sid, cal_info, session, now, sync_start, sync_end)
                    if fetch_result["ok"]:
                        self._bump_success(result, sid, fetch_result, now)
                        debug_log(Level.DEBUG, f"sync:   {sid} OK")
                    else:
                        debug_log(Level.DEBUG, f"sync:   {sid} FAILED")
                except Exception as e:
                    debug_log(Level.ERROR, f"sync:   {sid} exception: {e}")

        # Refresh ICS — each source is independent
        for sid in ics_ids:
            result["source_last_attempt"][sid] = now
            try:
                fetch_result = self._refresh_ics(sid, now, sync_start, sync_end)
                if fetch_result["ok"]:
                    self._bump_success(result, sid, fetch_result, now)
                    debug_log(Level.DEBUG, f"sync:   {sid} OK")
                else:
                    debug_log(Level.DEBUG, f"sync:   {sid} FAILED")
            except Exception as e:
                debug_log(Level.ERROR, f"sync:   {sid} exception: {e}")

        if result["synced"]:
            result["last_sync_time"] = now

        # Detect CalDAV sources that were targeted but are missing from the
        # server response — only for accounts that connected successfully.
        self._detect_removed_sources(result, ids)

        # Build a fresh index in the worker thread — reading .ics files
        # from disk is expensive and must not block the GUI.
        new_index = EventIndex()
        pending_by_uid: dict[str, str] = {}
        for op in self._fs.load_pending():
            pending_by_uid[op.uid] = PENDING_OP_TO_STATE.get(op.operation, "clean")
        for source_id in self._sources:
            for ev in self._fs.list_events(source_id):
                pending_op = pending_by_uid.get(ev.uid)
                if pending_op and pending_op != ev.sync_state:
                    ev = ev.with_updates(sync_state=pending_op)
                new_index.add(ev)
        result["new_index"] = new_index

        return result

    def _fetch_caldav_source(
        self,
        source_id: str,
        cal_info: CalendarInfo,
        session: DAVSession,
        now: datetime,
        sync_start: datetime,
        sync_end: datetime,
    ) -> dict:
        """Fetch events for a single CalDAV source. Returns result dict — no shared state mutation."""
        result: dict = {"ok": False}
        src = self._sources.get(source_id)
        if src is None:
            return result
        if session is None:
            return result

        debug_log(Level.DEBUG, f"sync: fetching {source_id} in window {sync_start}..{sync_end}...")
        raw_events = caldav_fetch_events(cal_info, sync_start, sync_end)
        if raw_events is None:
            debug_log(Level.DEBUG, f"sync: fetch failed for {source_id} — keeping cached events")
            return result
        debug_log(Level.DEBUG, f"sync: got {len(raw_events)} raw events")
        events = []
        for ical_text, href in raw_events:
            try:
                ev = ImmutableEvent.from_ical(
                    ical_text, source_id, config_tz=self._config_tz, caldav_href=href)
                events.append(ev)
            except Exception as e:
                debug_log(Level.DEBUG, f"sync:   parse error: {e}")
                continue
        self._fs.replace_source(source_id, events, sync_start, sync_end)
        debug_log(Level.DEBUG, f"sync: stored {len(events)} events for {source_id}")

        # Extract account_name from source_id (caldav:{account_name}:{calendar_id})
        parts = source_id.split(":", 2)
        account_name = parts[1] if len(parts) == 3 and parts[0] == "caldav" else src.account_name

        # Source data to apply on main thread + persist metadata
        self._record_source_success(
            result, source_id, cal_info.name, cal_info.color,
            account_name, not cal_info.writable, "caldav", now,
        )
        result["ok"] = True
        return result

    def _refresh_ics(
        self,
        source_id: str,
        now: datetime,
        sync_start: Optional[datetime] = None,
        sync_end: Optional[datetime] = None,
    ) -> dict:
        """Fetch events for a single ICS source. Returns result dict — no shared state mutation."""
        result: dict = {"ok": False}
        url = self.ics_url(source_id)
        if url is None:
            return result
        raw = ics_fetch(url)
        if raw is None:
            return result
        texts = ics_parse_events(raw)
        if texts is None:
            # The server answered, but not with a calendar (login page,
            # proxy error, truncated download).  Keeping the cached events
            # is the only safe reading: replacing the source with "no
            # events" would erase the whole subscription.
            debug_log(Level.WARN,
                      f"sync: {source_id} — response was not iCalendar data; "
                      "keeping cached events")
            return result
        events = []
        for t in texts:
            try:
                events.append(ImmutableEvent.from_ical(t, source_id, config_tz=self._config_tz))
            except Exception as e:
                debug_log(Level.DEBUG, f"sync: ics_event parse — skipping: {e}")
                continue
        self._fs.replace_source(source_id, events, sync_start, sync_end)

        src = self._sources.get(source_id)
        if src:
            self._record_source_success(
                result, source_id, src.name, src.color, "",
                True, "ics", now,
            )
        result["ok"] = True
        return result

    def _on_refresh_done(self, result: dict):
        """Main-thread callback — applies worker results, then dispatches next."""
        # Apply sessions
        self._sessions.update(result.get("sessions", {}))
        # Apply calendars
        self._calendars.update(result.get("calendars", {}))
        # Apply timing
        self._source_last_success.update(result.get("source_last_success", {}))
        self._source_last_attempt.update(result.get("source_last_attempt", {}))
        if result.get("last_sync_time"):
            self._last_sync_time = result["last_sync_time"]

        # Record sync window — but only if at least one source actually
        # synced.  Recording a window after a failed refresh would make
        # is_range_covered() claim the stale cache is fresh and suppress
        # further background fetches.
        sync_start = result.get("sync_start")
        sync_end = result.get("sync_end")
        if sync_start is not None and sync_end is not None and result.get("synced"):
            self._sync_windows.append((sync_start, sync_end, datetime.now(pytz.UTC)))


        # Apply source mutations (color, outdated) from fetch results
        for sid, src_data in result.get("sources", {}).items():
            src = self._sources.get(sid)
            if src:
                color = src_data.get("color", src.color)
                if not color:
                    color = src.color
                src.color = color
                src.read_only = src_data.get("read_only", src.read_only)
                src.is_outdated = src_data.get("is_outdated", src.is_outdated)
                src.account_name = src_data.get("account_name", src.account_name)
                # Only update last_sync_time when this source actually
                # synced in this round — never wipe a previous value.
                if sid in result.get("source_last_success", {}):
                    src.last_sync_time = result["source_last_success"][sid]


        # Remove sources that were deleted on the server
        for sid in result.get("removed_sources", []):
            self._remove_source(sid)

        self._sync_running = False

        # Swap the worker-built index into the shared EventIndex in O(1).
        # EventStore holds a reference to the same object, so we must
        # preserve its identity — replace_with() swaps internal state
        # instead of replacing the object.
        if "new_index" in result:
            self._index.replace_with(result["new_index"])

        # New server data is now on disk.  Confirm any pending ops that
        # were awaiting a read-back — if the server data matches the
        # pending edit, the op is dropped.
        self._confirm_pending_uids()

        if self._on_change:
            self._on_change()
        if self._on_sync_status:
            self._on_sync_status()

        # Dispatch the next queued refresh
        self._dispatch_next_if_idle()

    # ------------------------------------------------------------------
    # Refresh due sources
    # ------------------------------------------------------------------

    def get_sources_needing_refresh(self) -> list[str]:
        now = datetime.now()
        due: list[str] = []
        for sid in self._sources:
            interval = self.source_refresh_interval(sid)
            if interval <= 0:
                continue
            last = self._source_last_attempt.get(sid)
            if last is None or (now - last).total_seconds() >= interval:
                due.append(sid)
        return due

    # ------------------------------------------------------------------
    # Pending sync (background)
    # ------------------------------------------------------------------

    def sync_pending_in_background(self) -> None:
        ops = self._fs.load_pending()
        if not ops:
            return
        # Snapshot shared dicts on the main thread before dispatching.
        # The worker thread must not read self._calendars / self._sessions /
        # self._sources directly — they are mutated by main-thread callbacks.
        calendars_snapshot = dict(self._calendars)
        sessions_snapshot = dict(self._sessions)
        sources_snapshot = dict(self._sources)
        awaiting_snapshot = {
            sid: set(uids) for sid, uids in self._awaiting_confirmation.items()
        }
        attempt_time_snapshot = dict(self._confirmation_attempt_time)
        sent_snapshot = dict(self._sent_ops)
        dispatch_task(self._on_sync_pending_done, self._do_sync_pending,
                      calendars_snapshot, sessions_snapshot, sources_snapshot,
                      awaiting_snapshot, attempt_time_snapshot, sent_snapshot)

    @staticmethod
    def _op_signature(op: PendingOp) -> tuple:
        """What a pending op sends to the server — equal signatures mean
        the same change."""
        return (op.operation, op.source_id, op.ical_data, op.instance_start)

    def _do_sync_pending(
        self,
        calendars: dict[str, CalendarInfo],
        sessions: dict[str, DAVSession],
        sources: dict[str, CalendarSource],
        awaiting_uids_snapshot: dict[str, set[str]],
        attempt_time_snapshot: dict[str, datetime],
        sent_snapshot: dict[str, tuple],
    ) -> dict:
        """Runs in worker thread. Returns result dict — no shared state mutation.

        Ops that are awaiting read-back confirmation are skipped (they are
        still in pending.json, but sync has already PUT them; a refresh is
        in flight to confirm).  If a uid has been awaiting > CONFIRMATION_TTL
        it is re-PUT anyway (the confirmation refresh may never have come).
        An op that differs from the one sent for its uid (a newer edit) is
        not skipped.
        """
        now = datetime.now()
        ops = self._fs.load_pending()
        result = {"success": 0, "failed": 0, "done_uids": [], "last_sync_time": None}

        filtered: list[PendingOp] = []
        for op in ops:
            awaiting = awaiting_uids_snapshot.get(op.source_id, set())
            if op.uid not in awaiting:
                filtered.append(op)
                continue
            if sent_snapshot.get(op.uid) != self._op_signature(op):
                debug_log(Level.DEBUG, f"sync: uid={op.uid} changed since it was sent — PUT the newer edit")
                filtered.append(op)
                continue
            # Check if this uid has been waiting too long — re-PUT it
            attempt_time = attempt_time_snapshot.get(op.uid)
            if attempt_time and (now - attempt_time).total_seconds() > self._CONFIRMATION_TTL:
                debug_log(Level.DEBUG, f"sync: uid={op.uid} has been awaiting confirmation > {self._CONFIRMATION_TTL}s — re-PUT")
                filtered.append(op)
            else:
                result["skipped_uids"] = result.get("skipped_uids", [])
                result["skipped_uids"].append(op.uid)
                debug_log(Level.DEBUG, f"sync: skipping uid={op.uid} — awaiting confirmation")

        result = {"success": 0, "failed": 0, "done_uids": [], "sent": {}, "skipped_uids": result.get("skipped_uids", []), "last_sync_time": None}

        debug_log(Level.DEBUG, f"sync: {len(filtered)} of {len(ops)} pending ops to process")
        debug_log(Level.DEBUG, f"sync: calendars keys: {list(calendars.keys())}")
        debug_log(Level.DEBUG, f"sync: sessions keys: {list(sessions.keys())}")

        for op in filtered:
            debug_log(Level.DEBUG, f"sync: processing op={op.operation} uid={op.uid} source_id={op.source_id}")
            ok = self._sync_one(op, calendars, sessions, sources)
            if ok:
                result["success"] += 1
                result["done_uids"].append(op.uid)
                result["sent"][op.uid] = self._op_signature(op)
            else:
                result["failed"] += 1

        if result["success"] > 0:
            result["last_sync_time"] = datetime.now()
        return result

    def _sync_one(
        self,
        op: PendingOp,
        calendars: dict[str, CalendarInfo],
        sessions: dict[str, DAVSession],
        sources: dict[str, CalendarSource],
    ) -> bool:
        """Execute a single pending operation.  Returns success."""
        source_id = op.source_id
        cal_info = calendars.get(source_id)
        src = sources.get(source_id)
        debug_log(Level.DEBUG, f"sync: _sync_one op={op.operation} uid={op.uid} source_id={source_id}")
        if cal_info is None:
            debug_log(Level.DEBUG, f"sync: cal_info for {source_id} NOT FOUND in calendars (keys={list(calendars.keys())})")
        if src is None:
            debug_log(Level.DEBUG, f"sync: src for {source_id} NOT FOUND in sources")
        if cal_info is None or src is None:
            return False
        session = sessions.get(src.account_name)
        if session is None:
            debug_log(Level.DEBUG, f"sync: session for {src.account_name} NOT FOUND in sessions (keys={list(sessions.keys())})")
            return False
        debug_log(Level.DEBUG, f"sync: session OK for {src.account_name}")

        if op.operation in ("create", "update"):
            if not op.ical_data:
                debug_log(Level.WARN, f"sync: pending op for {op.uid} has no ical_data — cannot sync")
                return False
            return caldav_save_event(cal_info, op.ical_data,
                                     op.uid if op.operation == "update" else None)

        elif op.operation == "delete":
            return caldav_delete_event(cal_info, op.uid)

        elif op.operation == "delete_instance":
            if op.instance_start is None:
                return False
            return caldav_add_exdate(cal_info, op.uid,
                                     op.instance_start)

        return False

    def _on_sync_pending_done(self, result: dict):
        """Main-thread callback — applies worker results to shared state.

        PUT success is NOT treated as confirmation.  The pending op stays
        on disk; its uid is added to _awaiting_confirmation and a refresh
        is queued so the server data can be read back and compared.
        Only when _confirm_pending_uids() sees matching data in the
        refreshed cache is the pending op removed and the pending event
        file deleted.
        """
        done_uids = result.get("done_uids", [])
        if not done_uids:
            if result.get("success", 0) == 0 and result.get("failed", 0) > 0:
                # Nothing succeeded — let the retry timer handle it.
                pass
            return

        ops = self._fs.load_pending()
        by_uid = {o.uid: o for o in ops}
        refresh_sources: set[str] = set()

        for uid in done_uids:
            op = by_uid.get(uid)
            if op is None:
                continue
            self._confirmation_attempt_time[uid] = datetime.now()
            self._sent_ops[uid] = result["sent"][uid]
            debug_log(Level.DEBUG, f"sync: PUT succeeded for uid={uid} op={op.operation} source_id={op.source_id} — awaiting read-back confirmation")
            if op.operation == "delete":
                # Delete is confirmed by absence: after the refresh removes
                # the cached file (inside sync window), the op is dropped
                # by _confirm_pending_uids.  Nothing to re-PUT.
                if op.source_id not in self._awaiting_confirmation:
                    self._awaiting_confirmation[op.source_id] = set()
                self._awaiting_confirmation[op.source_id].add(uid)
                refresh_sources.add(op.source_id)
            elif op.operation == "delete_instance":
                # Same treatment: EXDATE needs a read-back too.
                if op.source_id not in self._awaiting_confirmation:
                    self._awaiting_confirmation[op.source_id] = set()
                self._awaiting_confirmation[op.source_id].add(uid)
                refresh_sources.add(op.source_id)
            else:  # create / update
                if op.source_id not in self._awaiting_confirmation:
                    self._awaiting_confirmation[op.source_id] = set()
                self._awaiting_confirmation[op.source_id].add(uid)
                refresh_sources.add(op.source_id)

        if result.get("last_sync_time"):
            self._last_sync_time = result["last_sync_time"]

        # Queue a refresh of the affected sources so the server data is
        # read back onto disk.  The refresh window is anchored at the
        # pending event's time range — not now — so the server fetch
        # actually covers the event's position and the cache gets populated.
        if refresh_sources:
            for sid in refresh_sources:
                # Find the widest time range among pending events for this source
                w_start = None
                w_end = None
                for uid in self._awaiting_confirmation.get(sid, set()):
                    op = by_uid.get(uid)
                    if op and op.operation == "delete_instance":
                        # The affected time is the occurrence, not the
                        # series.  The window must also hold other
                        # occurrences: a server returns a series only
                        # if a remaining occurrence lies in the window,
                        # and only then does the refreshed master (with
                        # its EXDATE) reach the cache.  Use the width of
                        # a regular refresh.
                        inst = op.instance_start.replace(tzinfo=None)
                        lo = inst - timedelta(days=SYNC_WINDOW_PAST_DAYS)
                        hi = inst + timedelta(days=SYNC_WINDOW_FUTURE_DAYS)
                        if w_start is None or lo < w_start:
                            w_start = lo
                        if w_end is None or hi > w_end:
                            w_end = hi
                    elif op and op.ical_data:
                        try:
                            pev = ImmutableEvent.from_ical(
                                op.ical_data, op.source_id, config_tz=self._config_tz,
                            )
                            ev_start = pev.start.replace(tzinfo=None) if pev.start.tzinfo else pev.start
                            ev_end = pev.end.replace(tzinfo=None) if pev.end.tzinfo else pev.end
                            if w_start is None or ev_start < w_start:
                                w_start = ev_start
                            if w_end is None or ev_end > w_end:
                                w_end = ev_end
                        except Exception:
                            pass
                # Widen by 1 day each side for safety
                if w_start is not None:
                    w_start -= timedelta(days=1)
                if w_end is not None:
                    w_end += timedelta(days=1)
                debug_log(Level.DEBUG, f"sync: queueing confirmation refresh for {sid} window={w_start}..{w_end}")
                self._enqueue_refresh(sid, w_start, w_end)

        if self._on_change:
            self._on_change()
        if self._on_sync_status:
            self._on_sync_status()

    def _confirm_pending_uids(self) -> None:
        """Drop pending ops whose change has been confirmed by a refresh.

        For each uid in _awaiting_confirmation, compare the refreshed cache
        version (on disk) with the pending_events version.  If they carry
        the same iCal text, the server has the new data — remove the op and
        the pending file.  For deletes, confirmation is the *absence* of
        the event in the window (the refresh already removed it from cache).
        For instance deletes, it is the EXDATE in the cached master.
        """
        if not self._awaiting_confirmation:
            return

        # Re-read pending ops once
        ops = self._fs.load_pending()
        remaining_ops: list[PendingOp] = []
        confirmed_any = False

        for op in ops:
            awaiting = self._awaiting_confirmation.get(op.source_id, set())
            if op.uid not in awaiting:
                remaining_ops.append(op)
                continue

            # Was the change confirmed by the refresh?
            if op.operation in ("delete", "delete_instance"):
                # Deletion is confirmed when the event no longer appears in
                # cache.  replace_source() already removed it from cache if
                # the server no longer returns it (inside the sync window).
                # An instance deletion leaves the series in place; it is
                # confirmed when the cached master carries the EXDATE.
                cached = self._fs.load_event(op.source_id, op.uid)
                if cached is None:
                    debug_log(Level.DEBUG, f"sync: deletion confirmed for uid={op.uid} — absent from server")
                    self._awaiting_confirmation[op.source_id].discard(op.uid)
                    self._confirmation_attempt_time.pop(op.uid, None)
                    self._sent_ops.pop(op.uid, None)
                    confirmed_any = True
                    continue  # drop op
                elif (op.operation == "delete_instance"
                      and instance_excluded(cached.ical_data, op.instance_start)):
                    debug_log(Level.DEBUG, f"sync: instance deletion confirmed for uid={op.uid} — EXDATE present on server")
                    self._awaiting_confirmation[op.source_id].discard(op.uid)
                    self._confirmation_attempt_time.pop(op.uid, None)
                    self._sent_ops.pop(op.uid, None)
                    confirmed_any = True
                    continue  # drop op
                else:
                    debug_log(Level.WARN, f"sync: deletion NOT confirmed for uid={op.uid} — still present in cache; op remains pending")
                    remaining_ops.append(op)
                    continue
            else:
                # create / update — compare pending vs confirmed cache.
                cached_ev = self._fs.load_event(op.source_id, op.uid)
                if not op.ical_data:
                    debug_log(Level.WARN, f"sync: pending op for uid={op.uid} has no ical_data — op remains pending")
                    remaining_ops.append(op)
                    continue
                if cached_ev is None:
                    debug_log(Level.DEBUG, f"sync: uid={op.uid} not yet in cache — server may not have returned it (outside window?); op remains pending")
                    remaining_ops.append(op)
                    continue
                if ical_events_match(op.ical_data, cached_ev.ical_data):
                    debug_log(Level.DEBUG, f"sync: PUT confirmed for uid={op.uid} — server data matches pending edit")
                    self._awaiting_confirmation[op.source_id].discard(op.uid)
                    self._confirmation_attempt_time.pop(op.uid, None)
                    self._sent_ops.pop(op.uid, None)
                    confirmed_any = True
                    continue  # drop op (confirmed)
                else:
                    debug_log(Level.WARN, f"sync: PUT NOT confirmed for uid={op.uid} — server data differs from pending edit; op remains pending")
                    remaining_ops.append(op)
                    continue

        # Clean up empty confirmation sets
        for sid in list(self._awaiting_confirmation.keys()):
            if not self._awaiting_confirmation[sid]:
                del self._awaiting_confirmation[sid]

        if confirmed_any:
            self._fs.save_pending(list(remaining_ops))
            # Reset sync_state for confirmed events in the in-memory index
            # so the next _build_event_views() call does not mark them
            # as pending — the pending op is gone, the marker must vanish.
            remaining_uids = {o.uid for o in remaining_ops}
            for op in ops:
                if op.uid not in remaining_uids:
                    ev = self._index.get(op.uid)
                    if ev and ev.sync_state != "clean":
                        updated = ev.with_updates(sync_state="clean")
                        self._index.add(updated)

    # ------------------------------------------------------------------
    # Helper — reconnect missing CalDAV clients
    # ------------------------------------------------------------------

    def _try_connect_missing(self) -> dict:
        """Runs in worker thread. Returns result dict — no shared state mutation."""
        result: dict = {"sessions": {}, "calendars": {}}
        for acc in self._config.nextcloud_accounts:
            if acc.name in self._sessions:
                continue
            try:
                pw = acc.get_password(self._config.password_program)
                session = caldav_connect(acc.url, acc.username, pw, acc.name)
                for cal_info in caldav_list_calendars(session):
                    cid = f"caldav:{acc.name}:{cal_info.id}"
                    result["calendars"][cid] = cal_info
                result["sessions"][acc.name] = session
            except Exception as e:
                debug_log(Level.WARN, f"sync: _try_connect_missing failed for {acc.name}: {e}")
        return result