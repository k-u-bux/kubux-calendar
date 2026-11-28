"""
Main Window for Kubux Calendar.

The primary application window with calendar view, sidebar, and navigation.
"""

import json
from datetime import datetime, date, timedelta
from typing import Optional, Callable
import pytz

from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QToolBar, QPushButton, QLabel, QComboBox,
    QScrollArea, QFrame,
    QSplitter, QStatusBar, QMessageBox, QApplication,
    QCalendarWidget, QColorDialog, QDialog, QSizePolicy
)
from PySide6.QtCore import Qt, QTimer, Signal, QFileSystemWatcher, QPoint
from PySide6.QtGui import QCloseEvent, QFont, QFontMetrics, QKeySequence, QShortcut

from backend.config import Config
from library.timezone_utils import set_timezone
from backend import EventStore, EventView, CalendarSource

# EventView is what get_events() returns (has all properties the GUI needs)
EventData = EventView

from .widgets.calendar_widget import CalendarWidget, ViewType
from .widgets.config_state import (
    set_layout_config,
    set_localization_config,
    set_colors_config,
    set_labels_config,
)
from .sidebar import CalendarSidebar
from .event_dialog import EventDialog, EventPrefill
from library.calendar_ref import resolve_calendar_id
from library.log import debug_log, Level


# Module-level reference so EventStore can write the complete state file.
main_window: 'MainWindow | None' = None


class MainWindow(QMainWindow):
    """
    Main application window.
    
    Contains:
    - Toolbar with navigation and view switching
    - Sidebar with calendar visibility toggles
    - Main calendar view (day/week/month)
    """
    
    def __init__(self, config: Config, parent=None):
        super().__init__(parent)

        global main_window
        main_window = self

        # Track open event dialogs
        self._event_dialogs: list[EventDialog] = []

        # State file for persistence (using JSON, not QSettings)
        self._ui_state: dict = {}

        # Auto-refresh timer
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.timeout.connect(self._on_auto_refresh)

        # Sync timer for pending changes (uses exponential backoff)
        self._sync_timer = QTimer(self)
        self._sync_timer.timeout.connect(self._on_sync_timer)
        self._current_sync_interval = config.sync.initial_interval
        # Don't start the timer yet — wait until connect_all completes.
        # Starting it now would race with CalDAV session setup.
        self._sync_timer_started = False
        self._last_pending_count = 0
        self._last_display_signature = None  # Signature of last displayed event set

        # Debounced state save (avoids sync disk I/O on rapid navigation)
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save_state)

        # Config file watcher
        self._config_watcher = QFileSystemWatcher(self)
        config_path = Config.get_default_config_path()
        if config_path.exists():
            self._config_watcher.addPath(str(config_path))
        self._config_watcher.fileChanged.connect(self._on_config_file_changed)

        # Pending-changes watcher — lets a running instance pick up events
        # queued from outside (e.g. the kubux-calendar-attach XDG handler).
        self._pending_watcher = QFileSystemWatcher(self)
        self._pending_watcher.fileChanged.connect(self._on_pending_file_changed)

        self._init_from_config(config)

        self._setup_window()

    def _init_from_config(self, config: Config, captured_scroll: dict = None):
        """Apply *config* to the running UI.  Shared between __init__ and _apply_config.

        Sets module-level config singletons, rebuilds the UI, (re)creates the
        event store, loads persisted state, and starts data loading.
        """
        is_reload = hasattr(self, 'event_store') and self.event_store is not None

        self.config = config
        self._state_file = config.state_file

        # [General] default_calendar is read once, at startup: while the app
        # runs, a new event defaults to the calendar used last in this
        # session, so a config change must not move it.  Kept in memory only
        # — the dialog state file never learns about it.
        if not hasattr(self, "_startup_default_calendar_ref"):
            self._startup_default_calendar_ref = (config.default_calendar or "").strip()
            self._startup_default_calendar_done = False
            self._startup_default_calendar_id: Optional[str] = None

        set_timezone(config.timezone)
        set_layout_config(config.layout)
        set_localization_config(config.localization)
        set_colors_config(config.colors)
        set_labels_config(config.labels)

        # Apply text_font as application default
        text_font = QFont(config.layout.text_font, config.layout.text_font_size)
        QApplication.instance().setFont(text_font)
        self._interface_font = QFont(config.layout.interface_font, config.layout.interface_font_size)

        # (Re)create event store with new config.
        # On reload: clone existing store to preserve events + sync state (no re-fetch).
        # On first init: create fresh.
        if is_reload:
            self.event_store = self.event_store.clone(config)
        else:
            self.event_store = EventStore(config)
        self.event_store.set_on_change_callback(self._on_data_changed)
        self.event_store.set_on_sync_status_callback(self._on_sync_status_changed)

        # Watch pending.json so externally queued events (kubux-calendar-attach)
        # are picked up live.  The path is stable across config reloads.
        pending_file = str(self.event_store._fs._pending_file)
        if pending_file not in self._pending_watcher.files():
            self._pending_watcher.addPath(pending_file)

        # UI is rebuilt below - invalidate the display signature so the
        # change-detection skip doesn't leave the fresh views empty.
        self._last_display_signature = None

        # Rebuild UI widgets
        self._setup_ui()
        self._setup_toolbar()
        self._setup_shortcuts()
        self._setup_statusbar()

        # Mark initializing before restoring state, so _save_state() calls
        # triggered indirectly (e.g. via view_changed signal) don't fire
        # with incomplete window geometry.
        self._initializing = True

        # Restore persisted state
        self._load_ui_state()
        self._load_state()

        # Override scroll restoration with captured data if provided
        if captured_scroll:
            self._pending_restore_view_type = captured_scroll['view']
            self._pending_restore_scroll_pos = captured_scroll['scroll_pos']
            self._pending_restore_list_dt_str = (
                captured_scroll['list_dt'].isoformat() if captured_scroll['list_dt'] else None
            )
            self._calendar_widget.set_date(captured_scroll['date'])

        # On reload the EventIndex already has events — skip network init.
        # On first init, start the full two-phase load.
        if is_reload:
            self._sidebar.refresh()
            self._sidebar.update_tooltips()
            self._update_display_from_cache()
        else:
            self._initializing = True
            QTimer.singleShot(0, self._initialize_data)

        # Start / restart auto-refresh timer
        self._auto_refresh_timer.start(60 * 1000)

        # Re-add config path to watcher (may have been removed during file editing)
        config_path = Config.get_default_config_path()
        if config_path.exists() and str(config_path) not in self._config_watcher.files():
            self._config_watcher.addPath(str(config_path))

        debug_log(Level.DEBUG, f"Config applied, timezone={config.timezone}")
    
    def _setup_window(self):
        """Configure main window properties."""
        self.setWindowTitle(self.config.labels.window_title)
        self.setMinimumSize(800, 600)
        
        # Restore window geometry (ui_state already loaded by _init_from_config)
        geometry = self._ui_state.get("geometry")
        if geometry:
            import base64
            self.restoreGeometry(base64.b64decode(geometry))
        else:
            self.resize(1200, 800)
    
    def _setup_shortcuts(self):
        """Set up keyboard shortcuts from config bindings."""
        # Previous period
        prev_shortcut = QShortcut(QKeySequence(self.config.bindings.prev), self)
        prev_shortcut.activated.connect(self._calendar_widget.go_previous)
        
        # Next period
        next_shortcut = QShortcut(QKeySequence(self.config.bindings.next), self)
        next_shortcut.activated.connect(self._calendar_widget.go_next)
        
        # New event
        if self.config.bindings.new_event:
            new_event_shortcut = QShortcut(QKeySequence(self.config.bindings.new_event), self)
            new_event_shortcut.activated.connect(self._on_new_event)
    
    def _setup_ui(self):
        """Set up the main UI layout."""
        # Central widget with splitter
        self._splitter = QSplitter(Qt.Horizontal)
        
        # Sidebar
        sidebar_scroll = QScrollArea()
        sidebar_scroll.setWidgetResizable(True)
        sidebar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sidebar_scroll.setMinimumWidth(50)  # Allow sidebar to be made smaller
        sidebar_scroll.setMaximumWidth(400)  # Allow sidebar to be made wider
        
        self._sidebar = CalendarSidebar(self.event_store, interface_font=self._interface_font)
        self._sidebar.setFont(self._interface_font)
        sidebar_scroll.setWidget(self._sidebar)
        self._splitter.addWidget(sidebar_scroll)
        
        # Main calendar view
        main_widget = QWidget()
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        
        self._calendar_widget = CalendarWidget()
        self._calendar_widget.slot_double_clicked.connect(self._on_slot_double_clicked)
        self._calendar_widget.event_clicked.connect(self._on_event_clicked)
        self._calendar_widget.event_double_clicked.connect(self._on_event_double_clicked)
        self._calendar_widget.event_time_changed.connect(self._on_event_time_changed)
        self._calendar_widget.view_changed.connect(self._on_view_changed)
        self._calendar_widget.date_changed.connect(self._on_date_changed)
        self._calendar_widget.visible_range_changed.connect(self._on_list_visible_range_changed)
        self._calendar_widget.follow_present_changed.connect(self._save_state)
        
        main_layout.addWidget(self._calendar_widget)
        self._splitter.addWidget(main_widget)
        
        # Save state immediately when the user drags the splitter handle
        self._splitter.splitterMoved.connect(self._save_state)

        # Sidebar doesn't stretch — main widget absorbs all extra space on window resize
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)

        # Set default splitter sizes (will be overridden by saved state if available)
        self._splitter.setSizes([200, 1000])
        
        self.setCentralWidget(self._splitter)
    
    def _setup_toolbar(self):
        """Set up the navigation toolbar."""
        toolbar = QToolBar("Navigation")
        toolbar.setMovable(False)
        toolbar.setContentsMargins( 0, 0, 4, 0 )
        self.addToolBar(toolbar)
        
        # Access the toolbar's internal layout and set margins (left, top, right, bottom)
        if toolbar.layout():
            toolbar.layout().setContentsMargins( 8, 12, 8, 8 )
        
        # === LEFT BLOCK ===
        # Date label (info first) - clickable to open calendar popup
        self._date_label = QPushButton()
        self._date_label.setFlat(True)
        self._date_label.setStyleSheet("QPushButton { padding: 0; border: none; text-align: left; }")
        date_font = QFont(self._interface_font)
        date_font.setBold(True)
        self._date_label.setFont(date_font)
        fm = QFontMetrics(date_font)
        min_width = fm.horizontalAdvance("8888/88/88 - 8888/88/88XX")
        self._date_label.setMinimumWidth(min_width)
        self._date_label.setCursor(Qt.PointingHandCursor)
        self._date_label.clicked.connect(self._show_date_picker_popup)
        toolbar.addWidget(self._date_label)
        
        toolbar.addSeparator()
        
        # View switcher
        self._view_combo = QComboBox()
        self._view_combo.setFont(self._interface_font)
        self._view_combo.addItem(self.config.labels.view_day, ViewType.DAY)
        self._view_combo.addItem(self.config.labels.view_week, ViewType.WEEK)
        self._view_combo.addItem(self.config.labels.view_month, ViewType.MONTH)
        self._view_combo.insertSeparator(3)  # Add separator after Month
        self._view_combo.addItem(self.config.labels.view_list, ViewType.LIST)
        self._view_combo.setCurrentIndex(1)  # Default to week view
        self._view_combo.currentIndexChanged.connect(self._on_view_combo_changed)
        toolbar.addWidget(self._view_combo)
        
        toolbar.addSeparator()
        
        # Navigation buttons
        self._prev_btn = QPushButton(self.config.labels.button_prev)
        self._prev_btn.setFont(self._interface_font)
        self._prev_btn.setToolTip("Previous")
        self._prev_btn.clicked.connect(self._calendar_widget.go_previous)
        toolbar.addWidget(self._prev_btn)
        
        self._today_btn = QPushButton(self.config.labels.button_today)
        self._today_btn.setFont(self._interface_font)
        self._today_btn.clicked.connect(self._calendar_widget.go_today)
        toolbar.addWidget(self._today_btn)
        
        self._next_btn = QPushButton(self.config.labels.button_next)
        self._next_btn.setFont(self._interface_font)
        self._next_btn.setToolTip("Next")
        self._next_btn.clicked.connect(self._calendar_widget.go_next)
        toolbar.addWidget(self._next_btn)
        
        # === LEFT SPACER: Push New Event to center ===
        left_spacer = QWidget()
        left_spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        toolbar.addWidget(left_spacer)
        
        # === CENTER: New Event button ===
        self._new_event_btn = QPushButton(self.config.labels.button_new_event)
        self._new_event_btn.setFont(self._interface_font)
        self._new_event_btn.clicked.connect(self._on_new_event)
        toolbar.addWidget(self._new_event_btn)
        
        # === RIGHT SPACER: Push actions to right ===
        right_spacer = QWidget()
        right_spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        toolbar.addWidget(right_spacer)
        
        # === RIGHT BLOCK: Actions ===
        self._reload_btn = QPushButton(self.config.labels.button_reload)
        self._reload_btn.setFont(self._interface_font)
        self._reload_btn.setToolTip("Reload events from all calendars")
        self._reload_btn.clicked.connect(self._on_reload_clicked)
        toolbar.addWidget(self._reload_btn)
        
        self._edit_config_btn = QPushButton(self.config.labels.button_edit_config)
        self._edit_config_btn.setFont(self._interface_font)
        self._edit_config_btn.setToolTip("Open configuration file")
        self._edit_config_btn.clicked.connect(self._on_edit_config)
        toolbar.addWidget(self._edit_config_btn)
        
        self._quit_btn = QPushButton(self.config.labels.button_quit)
        self._quit_btn.setFont(self._interface_font)
        self._quit_btn.setToolTip("Exit application")
        self._quit_btn.clicked.connect(self.close)
        toolbar.addWidget(self._quit_btn)
        
        self._update_date_label()
    
    def _setup_statusbar(self):
        """Set up the status bar."""
        self._statusbar = QStatusBar()
        self._statusbar.setFont(self._interface_font)
        self.setStatusBar(self._statusbar)
        self._statusbar.showMessage("Ready")
    
    def _load_ui_state(self):
        """Load UI state from the JSON state file."""
        if self._state_file.exists():
            try:
                with open(self._state_file, 'r') as f:
                    state = json.load(f)
                    self._ui_state = state.get('ui', {})
            except Exception as e:
                debug_log(Level.ERROR, f"Error loading UI state: {e}")
                self._ui_state = {}
        else:
            self._ui_state = {}
    
    def _save_ui_state(self):
        """Save UI state to the JSON state file.

        Delegates to EventStore._save_state() which writes the complete
        file including both UI and event-store sections.
        """
        self.event_store._save_state()
    
    def _load_state(self):
        """Load persisted application state from JSON."""
        
        # View type
        view_str = self._ui_state.get("view_type", "week")
        view_map = {"day": ViewType.DAY, "week": ViewType.WEEK, "month": ViewType.MONTH, "list": ViewType.LIST}
        view_type = view_map.get(view_str, ViewType.WEEK)
        
        # Current date
        date_str = self._ui_state.get("current_date")
        if date_str:
            try:
                current_date = date.fromisoformat(date_str)
            except:
                current_date = date.today()
        else:
            current_date = date.today()
        
        # Apply state
        self._calendar_widget.set_date(current_date)
        self._calendar_widget.set_view(view_type)
        
        # Update view combo (index 4 for List due to separator at index 3)
        view_index = {ViewType.DAY: 0, ViewType.WEEK: 1, ViewType.MONTH: 2, ViewType.LIST: 4}
        self._view_combo.setCurrentIndex(view_index.get(view_type, 1))
        
        # Restore scroll position (defer to after layout and data load)
        scroll_pos = self._ui_state.get("scroll_position", 0)
        list_top_datetime_str = self._ui_state.get("list_top_datetime")

        debug_log(Level.DEBUG, f"_load_state: view_type={view_type}, scroll_pos={scroll_pos}, list_dt={list_top_datetime_str}")

        # In list view, seed the saved position immediately: this replaces the
        # pending scroll target that set_view() captured from the previous
        # (default week) view, so the first rebuild already lands correctly.
        if view_type == ViewType.LIST and list_top_datetime_str:
            try:
                list_top_dt = datetime.fromisoformat(list_top_datetime_str)
                lv = self._calendar_widget._list_view
                lv._pending_scroll_datetime = list_top_dt
                lv._anchor_datetime = list_top_dt
            except ValueError:
                pass
        
        # Follow-present mode
        self._pending_restore_follow_present = self._ui_state.get("follow_present", False)

        # Store for deferred scroll restoration
        self._pending_restore_view_type = view_type
        self._pending_restore_scroll_pos = scroll_pos
        self._pending_restore_list_dt_str = list_top_datetime_str
        
        # Restore splitter sizes (sidebar width)
        splitter_sizes = self._ui_state.get("splitter_sizes")
        if splitter_sizes and isinstance(splitter_sizes, list) and len(splitter_sizes) == 2:
            self._splitter.setSizes(splitter_sizes)
    
    def _save_state(self):
        """Save application state to JSON."""
        import base64
        
        # Window geometry (encode as base64 string for JSON)
        self._ui_state["geometry"] = base64.b64encode(self.saveGeometry().data()).decode('utf-8')
        
        # View type
        view_type = self._calendar_widget.get_current_view()
        self._ui_state["view_type"] = view_type.value
        
        # Current date
        current_date = self._calendar_widget.get_current_date()
        self._ui_state["current_date"] = current_date.isoformat()
        
        # Scroll position - save separately for list view and day/week views
        if view_type == ViewType.LIST:
            # For list view, save the position anchor (first visible event).
            # The anchor survives transient states (mid-rebuild) where no
            # widget is visible; fall back to the live visible check.
            first_visible_dt = (self._calendar_widget.get_list_anchor_datetime()
                                or self._calendar_widget.get_list_first_visible_datetime())
            if first_visible_dt:
                self._ui_state["list_top_datetime"] = first_visible_dt.isoformat()
                debug_log(Level.DEBUG, f"_save_state: list_top_datetime={first_visible_dt.isoformat()}")
        else:
            scroll_pos = self._calendar_widget.get_scroll_position()
            self._ui_state["scroll_position"] = scroll_pos
            debug_log(Level.DEBUG, f"_save_state: scroll_position={scroll_pos}")
        
        # Follow-present mode
        self._ui_state["follow_present"] = self._calendar_widget.is_follow_present()

        # Splitter sizes (sidebar width)
        self._ui_state["splitter_sizes"] = self._splitter.sizes()
        
        # Save to file
        self._save_ui_state()
    
    def _initialize_data(self):
        """Initialize calendar data progressively for fast startup.
        
        Phase 1: Load source metadata only (fast) - sidebar appears immediately
        Phase 2: Load events for visible sources first (shows events quickly)
        Phase 3: Load events for invisible sources (background)
        Phase 4: Network sync (already deferred via timer)
        """
        # Force window to paint first (eliminates black flash)
        self.repaint()
        QApplication.processEvents()
        
        self._statusbar.showMessage("Loading calendars...")
        
        # Phase 1: Load source metadata only (fast)
        if self.event_store.initialize_sources_only():
            self._sidebar.refresh()
            self._sidebar.update_tooltips()
            QApplication.processEvents()  # Show sidebar immediately

            # Sources are known now: read the configured default calendar.
            self._resolve_startup_default_calendar()
            
            # Note: Don't restore scroll position here - it's done in _load_events_progressively
            # AFTER events are loaded and displayed

            # Phase 2 & 3: Load events progressively via timer (yield to event loop)
            self._pending_sources_to_load = None  # Will be populated by _load_events_progressively
            QTimer.singleShot(0, self._load_events_progressively)
        else:
            self._statusbar.showMessage("No cached data - syncing from servers...")
            # No cached data - start network sync immediately
            QTimer.singleShot(0, self._do_async_network_refresh)

    def _resolve_startup_default_calendar(self):
        """Resolve the new-event default calendar from the config, once per run.

        ``[General] default_calendar`` is read at startup and kept **in
        memory**: it decides which calendar a new event starts on until this
        session uses one itself, nothing is persisted.  Retried from
        ``_open_event_dialog`` when no sources were cached yet at startup, so
        it still applies on a first run once the calendars are fetched.
        """
        if self._startup_default_calendar_done:
            return
        if not self._startup_default_calendar_ref:
            self._startup_default_calendar_done = True
            return

        calendars = self.event_store.get_writable_calendars()
        if not calendars:
            return  # nothing cached yet — try again when a new event is created
        self._startup_default_calendar_done = True
        self._startup_default_calendar_id = resolve_calendar_id(
            self._startup_default_calendar_ref, calendars)

    def _load_events_progressively(self):
        """Load events from sources progressively, visible sources first.
        
        Called via timer to allow UI updates between loads.
        """
        # First call: set up the queue of sources to load
        if not hasattr(self, '_pending_sources_to_load') or self._pending_sources_to_load is None:
            visible, invisible = self.event_store.get_sources_by_visibility()
            # Load visible sources first, then invisible
            self._pending_sources_to_load = visible + invisible
            self._total_sources_to_load = len(self._pending_sources_to_load)
            self._sources_loaded = 0
        
        if not self._pending_sources_to_load:
            # All sources loaded - finalize
            self._pending_sources_to_load = None
            # Clear initialization flag - now safe to respond to signals
            self._initializing = False
            
            # Final display update with all loaded events (from repository, no network)
            self._update_display_from_cache()
            self._update_sync_status()
            
            # NOW restore scroll position (after events are loaded and displayed)
            # Use singleShot to ensure layout is complete
            QTimer.singleShot(50, self._restore_scroll_position)
            
            # Start network sync after a short delay (let UI settle first)
            QTimer.singleShot(100, self._do_async_network_refresh)
            return
        
        # Load next source
        source_id = self._pending_sources_to_load.pop(0)
        self._sources_loaded += 1
        
        # Update status
        source = self.event_store.get_calendar(source_id)
        source_name = source.name if source else source_id
        self._statusbar.showMessage(f"Loading {source_name}... ({self._sources_loaded}/{self._total_sources_to_load})")
        
        # Load events for this source from storage (no network)
        event_count = self.event_store.load_events_for_source(source_id)
        debug_log(Level.DEBUG, f"Loaded {event_count} events from {source_id}")
        
        # Schedule next source load (don't refresh display for each source - wait until all loaded)
        QTimer.singleShot(1, self._load_events_progressively)
    
    def _do_async_network_refresh(self):
        """Start network refresh in background after UI is shown.
        
        Does NOT call _refresh_events() here - that's handled by the
        network worker's completion callback via _on_data_changed().
        This prevents multiple redundant display updates.
        """
        debug_log(Level.DEBUG, "Starting async network refresh")
        self._statusbar.showMessage("Syncing from servers...")
        
        # Start background refresh - completion will trigger _on_data_changed()
        self.event_store.refresh_all_in_background()
        
        # Note: DO NOT call _refresh_events() here - wait for completion callback
    
    def _restore_scroll_position(self):
        """Restore scroll position after data load (deferred from _load_state)."""
        view_type = getattr(self, '_pending_restore_view_type', None)
        scroll_pos = getattr(self, '_pending_restore_scroll_pos', 0)
        list_dt_str = getattr(self, '_pending_restore_list_dt_str', None)
        follow_present = getattr(self, '_pending_restore_follow_present', False)
        
        debug_log(Level.DEBUG, f"_restore_scroll_position: view_type={view_type}, scroll_pos={scroll_pos}, list_dt={list_dt_str}, follow_present={follow_present}")
        
        if follow_present:
            # Follow-present overrides saved scroll: jump to current time
            self._calendar_widget.go_today()
        elif view_type == ViewType.LIST:
            if list_dt_str:
                # Scroll to saved datetime
                try:
                    list_top_dt = datetime.fromisoformat(list_dt_str)
                    # Keep the anchor pointing at the restored position so
                    # later rebuilds (e.g. sync completion) stay there.
                    # (The pending scroll target was already seeded in
                    # _load_state - no need to set it again here.)
                    self._calendar_widget._list_view._anchor_datetime = list_top_dt
                    self._calendar_widget.scroll_list_to_datetime(list_top_dt)
                except:
                    # Fallback: scroll to upcoming if datetime invalid
                    self._calendar_widget.go_today()
            else:
                # No saved datetime - scroll to upcoming events
                self._calendar_widget.go_today()
        else:
            debug_log(Level.DEBUG, f"_restore_scroll_position: calling set_scroll_position({scroll_pos})")
            self._calendar_widget.set_scroll_position(scroll_pos)
    
    def _refresh_events(self):
        """Refresh events for the current view (may trigger network fetch if needed)."""
        self._statusbar.showMessage("Loading events...")
        
        start, end = self._calendar_widget.get_date_range()
        events = self.event_store.get_events(start, end)
        self._last_display_signature = self._events_signature(events)
        self._calendar_widget.set_events(events)

        self._statusbar.showMessage(f"Loaded {len(events)} events", 3000)
    
    @staticmethod
    def _events_signature(events) -> tuple:
        """Cheap content signature of an event list, for change detection.

        Includes is_outdated so that events crossing the staleness threshold
        (time-dependent) still trigger a rebuild.
        """
        return tuple(
            (e.uid, e.start, e.end, e.summary, e.location, e.description,
             e.all_day, e.calendar_name, e.calendar_color, e.read_only,
             e.is_recurring, e.sync_status, e.pending_operation, e.is_outdated,
             e.confirmed_at)
            for e in events
        )

    def _update_display_from_cache(self):
        """Update display from cached events only (no network fetch).

        Used during initial load to display events from repository without
        triggering network access.

        Skips the rebuild entirely when the event data hasn't changed since
        the last display update (avoids resetting the list view scroll
        position on every auto-refresh tick).
        """
        start, end = self._calendar_widget.get_date_range()
        # Use get_events_from_cache() which only returns cached data, no network
        events = self.event_store.get_events_from_cache(start, end)

        signature = self._events_signature(events)
        if signature == self._last_display_signature:
            debug_log(Level.DEBUG, "_update_display_from_cache: unchanged, skipping rebuild")
            return
        self._last_display_signature = signature

        self._statusbar.showMessage("Displaying events...")
        self._calendar_widget.set_events(events)

        debug_log(Level.DEBUG, f"_update_display_from_cache: {len(events)} events")
        self._statusbar.showMessage(f"Loaded {len(events)} events from cache", 3000)
    
    def _update_date_label(self):
        """Update the date label in the toolbar using yyyy/mm/dd format."""
        current_date = self._calendar_widget.get_current_date()
        view_type = self._calendar_widget.get_current_view()
        
        if view_type == ViewType.DAY:
            # Single date: yyyy/mm/dd
            text = current_date.strftime("%Y/%m/%d")
        elif view_type == ViewType.WEEK:
            from backend.config import LocalizationConfig
            localization = LocalizationConfig()
            # Use the config's localization if available from event_store
            try:
                localization = self.event_store.config.localization
            except AttributeError:
                pass
            week_start = localization.get_week_start(current_date)
            week_end = week_start + timedelta(days=6)
            if week_start.year == week_end.year and week_start.month == week_end.month:
                # Same month: yyyy/mm/dd-dd
                text = f"{week_start.strftime('%Y/%m/%d')}-{week_end.day:02d}"
            else:
                # Different months: yyyy/mm/dd - yyyy/mm/dd
                text = f"{week_start.strftime('%Y/%m/%d')} - {week_end.strftime('%Y/%m/%d')}"
        elif view_type == ViewType.LIST:
            # For list view, show visible range (will be updated dynamically)
            visible_range = self._calendar_widget.get_list_visible_range()
            if visible_range[0] and visible_range[1]:
                start_date = visible_range[0].date()
                end_date = visible_range[1].date()
                if start_date == end_date:
                    text = start_date.strftime("%Y/%m/%d")
                elif start_date.year == end_date.year and start_date.month == end_date.month:
                    text = f"{start_date.strftime('%Y/%m/%d')}-{end_date.day:02d}"
                else:
                    text = f"{start_date.strftime('%Y/%m/%d')} - {end_date.strftime('%Y/%m/%d')}"
            else:
                text = "No events"
        else:  # MONTH
            # Month view: yyyy/mm (first day of month)
            first_of_month = current_date.replace(day=1)
            last_day = (first_of_month.replace(month=first_of_month.month % 12 + 1, day=1) - timedelta(days=1)).day if first_of_month.month < 12 else 31
            text = f"{current_date.strftime('%Y/%m')}/01-{last_day:02d}"
        
        self._date_label.setText(text)
    
    def _show_date_picker_popup(self):
        """Show a calendar popup for fast date navigation."""
        dialog = QDialog(self)
        dialog.setWindowFlags(Qt.Popup | Qt.FramelessWindowHint)
        
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        
        calendar = QCalendarWidget()
        calendar.setGridVisible(True)
        calendar.setSelectedDate(self._calendar_widget.get_current_date())
        layout.addWidget(calendar)
        
        today_btn = QPushButton("Today")
        today_btn.setFont(self._interface_font)
        layout.addWidget(today_btn)
        
        def on_date_selected(qdate):
            selected = qdate.toPython()
            dialog.close()
            dialog.deleteLater()
            self._calendar_widget.set_date(selected)
        
        def on_today():
            dialog.close()
            dialog.deleteLater()
            self._calendar_widget.set_date(date.today())
        
        calendar.clicked.connect(on_date_selected)
        today_btn.clicked.connect(on_today)
        
        # Position below the button
        btn_pos = self._date_label.mapToGlobal(self._date_label.rect().bottomLeft())
        dialog.move(btn_pos)
        
        dialog.show()
    
    def _on_list_visible_range_changed(self, start: datetime, end: datetime):
        """Handle visible range change in list view - update date label."""
        if self._calendar_widget.get_current_view() == ViewType.LIST:
            start_str = start.strftime("%Y/%m/%d")
            end_str = end.strftime("%Y/%m/%d")
            self._date_label.setText(f"{start_str} - {end_str}")
    
    def _on_view_combo_changed(self, index: int):
        """Handle view combo box change."""
        view_type = self._view_combo.currentData()
        if view_type:
            self._calendar_widget.set_view(view_type)
    
    def _on_view_changed(self, view_type: ViewType):
        """Handle view change from calendar widget.

        Query the local index for the new view's date range — no network fetch.
        """
        self._update_date_label()
        if not getattr(self, '_initializing', False):
            self._update_display_from_cache()
            self._save_timer.start(500)
    
    def _on_date_changed(self, d: date):
        """Handle date change."""
        self._update_date_label()
        # Skip refresh during initialization (data not loaded yet)
        if not getattr(self, '_initializing', False):
            self._refresh_events()
            self._save_timer.start(500)
    
    def _on_data_changed(self):
        """Handle data change from event store.
        
        Uses _update_display_from_cache() instead of _refresh_events() to avoid
        triggering additional network fetches. The data change callback is typically
        fired AFTER a network sync, so the repository already has fresh data.
        
        Preserves list view scroll position across the update.
        """
        # Start sync timer on first connect_all completion (CalDAV sessions are ready)
        if not self._sync_timer_started:
            self._sync_timer_started = True
            self._sync_timer.start(self._current_sync_interval * 1000)
            debug_log(Level.DEBUG, f"Sync timer started ({self._current_sync_interval}s interval)")

        # Note: no list-view scroll capture/restore needed here - ListView
        # preserves its position anchor internally across rebuilds.
        self._update_display_from_cache()
        self._sidebar.refresh()
        self._sidebar.update_tooltips()
        self._update_sync_status()
    
    def _on_sync_status_changed(self, pending_count: int, last_sync_time):
        """Handle sync status change from event store (sync queue callback)."""
        if pending_count > self._last_pending_count:
            # New pending ops appeared — retry immediately, then backoff
            self._current_sync_interval = 0
            self._sync_timer.start(0)
            debug_log(Level.DEBUG, f"Sync timer reset to 0s (new pending)")
        self._last_pending_count = pending_count
        self._update_sync_status()
    
    def _on_auto_refresh(self):
        """Handle auto-refresh timer tick - refresh sources that are due (non-blocking)."""
        # Use background refresh - UI remains responsive
        self.event_store.refresh_due_sources_in_background()
        
        # Re-evaluate stale status — EventView.is_outdated compares confirmed_at
        # vs datetime.now() live, so re-creating views picks up events that
        # crossed the threshold since the last sync / display update.
        self._update_display_from_cache()
        self._update_sync_status()
        self._sidebar.update_tooltips()
    
    def _on_sync_timer(self):
        """Handle sync timer tick - attempt to sync pending changes (non-blocking).

        Uses exponential backoff: interval doubles on each attempt while
        pending changes remain, capped at config.sync.max_interval.
        Resets to initial_interval when pending count drops to zero or
        new pending changes appear.
        """
        pending_count = self.event_store.get_pending_sync_count()
        if pending_count > 0:
            debug_log(Level.DEBUG, f"Sync timer - {pending_count} pending changes (interval: {self._current_sync_interval}s)")
            # Use background sync - UI remains responsive
            self.event_store.sync_pending_in_background()

            # Exponential backoff: double interval, cap at max, floor at initial
            raw = self._current_sync_interval * self.config.sync.backoff_multiplier
            new_interval = min(
                self.config.sync.max_interval,
                max(int(raw), self.config.sync.initial_interval),
            )
            if new_interval != self._current_sync_interval:
                self._current_sync_interval = int(new_interval)
                self._sync_timer.start(self._current_sync_interval * 1000)
                debug_log(Level.DEBUG, f"Sync timer backoff to {self._current_sync_interval}s")
        else:
            # No pending — reset to initial interval
            if self._current_sync_interval != self.config.sync.initial_interval:
                self._current_sync_interval = self.config.sync.initial_interval
                self._sync_timer.start(self._current_sync_interval * 1000)
                debug_log(Level.DEBUG, f"Sync timer reset to {self._current_sync_interval}s (no pending)")

        # Update status bar
        self._update_sync_status()
    
    def _update_sync_status(self):
        """Update status bar with sync status."""
        pending_count = self.event_store.get_pending_sync_count()
        last_sync = self.event_store.get_last_sync_time()
        
        if pending_count > 0:
            self._statusbar.showMessage(f"{pending_count} changes pending synchronization")
        elif last_sync:
            # Show count of cached events (not just visible ones)
            cached_count = self.event_store.get_cached_event_count()
            time_str = last_sync.strftime("%H:%M")
            # Count stale events based on per-event mtime
            stale_count = self.event_store.get_stale_event_count()
            if stale_count:
                self._statusbar.showMessage(
                    f"Last sync at {time_str}, {cached_count} events cached, {stale_count} stale"
                )
            else:
                self._statusbar.showMessage(f"Last sync at {time_str}, {cached_count} events cached")
    
    def _on_reload_clicked(self):
        """Handle reload button click - force refresh from server (non-blocking)."""
        debug_log(Level.DEBUG, "Reload clicked - calling event_store.refresh_in_background()")
        self._statusbar.showMessage("Reloading from server...")
        
        # Use background refresh - UI remains responsive
        # Data change callback will trigger _refresh_events() when complete
        self.event_store.refresh_in_background()
    
    def _on_config_file_changed(self, path: str):
        """Handle config file change - reload configuration."""
        debug_log(Level.DEBUG, f"Config file changed: {path}")
        
        # Some editors (like vim) delete and recreate the file, which removes it from the watcher
        # Re-add the path if it exists
        config_path = Config.get_default_config_path()
        if config_path.exists() and str(config_path) not in self._config_watcher.files():
            self._config_watcher.addPath(str(config_path))
        
        # Delay reload slightly to ensure file is fully written
        QTimer.singleShot(500, self._load_pending_config)
    
    def _on_pending_file_changed(self, path: str):
        """React to external writes to pending.json.

        The kubux-calendar-attach XDG handler (and other tools) can append
        pending operations while the GUI is open.  When the pending count
        rises vs. what we last reported, refresh the display and let the
        sync-status path reset the sync timer so the new event is pushed to
        the server promptly.  Changes that originate inside this app are
        already handled by their own callbacks (`_last_pending_count` is up
        to date, so nothing extra happens here).
        """
        if getattr(self, "_initializing", False):
            return
        try:
            count = self.event_store.get_pending_sync_count()
        except Exception as e:
            debug_log(Level.DEBUG, f"_on_pending_file_changed: {e}")
            return
        if count > self._last_pending_count:
            self._on_sync_status_changed(count, None)
            self._update_display_from_cache()

    def _load_pending_config(self):
        """Load new config and apply or defer depending on open dialogs."""
        try:
            new_config = Config.load()
            
            # Capture current scroll position NOW before any processing
            current_scroll_pos = self._calendar_widget.get_scroll_position()
            current_view = self._calendar_widget.get_current_view()
            current_date = self._calendar_widget.get_current_date()
            current_list_dt = None
            if current_view == ViewType.LIST:
                current_list_dt = (self._calendar_widget.get_list_anchor_datetime()
                                   or self._calendar_widget.get_list_first_visible_datetime())
            
            debug_log(Level.DEBUG, f"_load_pending_config: captured scroll_pos={current_scroll_pos}, view={current_view}")
            
            if self._event_dialogs:
                # Dialogs are open - defer config application
                self._pending_config = new_config
                self._pending_scroll_capture = {
                    'scroll_pos': current_scroll_pos,
                    'view': current_view,
                    'date': current_date,
                    'list_dt': current_list_dt
                }
                self._statusbar.showMessage("Config changed. Will apply when edit dialogs close.", 5000)
                debug_log(Level.DEBUG, "Config change deferred until dialogs close")
            else:
                # No dialogs open - apply immediately with captured scroll position
                self._apply_config(new_config, captured_scroll={
                    'scroll_pos': current_scroll_pos,
                    'view': current_view,
                    'date': current_date,
                    'list_dt': current_list_dt
                })
                
        except Exception as e:
            error_msg = f"Failed to load config: {e}"
            debug_log(Level.ERROR, error_msg)
            self._statusbar.showMessage(error_msg, 5000)
    
    def _on_event_dialog_closed(self, dialog: EventDialog):
        """Handle event dialog close - check if we should apply pending config."""
        if dialog in self._event_dialogs:
            self._event_dialogs.remove(dialog)

        # The session has used a calendar: it now decides what a new event
        # starts on, so the config's startup default steps back (it was read
        # once at startup and is not re-read).
        if getattr(dialog, "calendar_used_this_session", False):
            self._startup_default_calendar_id = None
        
        # If all dialogs closed and we have pending config, apply it
        if not self._event_dialogs and hasattr(self, '_pending_config') and self._pending_config:
            pending = self._pending_config
            pending_scroll = getattr(self, '_pending_scroll_capture', None)
            self._pending_config = None
            self._pending_scroll_capture = None
            self._apply_config(pending, captured_scroll=pending_scroll)
    
    def _apply_config(self, new_config: Config, captured_scroll: dict = None):
        """Apply new configuration by rebuilding the UI in place."""
        debug_log(Level.DEBUG, "Applying new config...")
        try:
            self._auto_refresh_timer.stop()
            self._clear_ui()
            self._init_from_config(new_config, captured_scroll)
            QApplication.processEvents()
            self._restore_scroll_position()
            self._initializing = False
            self._statusbar.showMessage("Configuration applied successfully", 3000)
        except Exception as e:
            error_msg = f"Failed to apply config: {e}"
            debug_log(Level.ERROR, error_msg)
            self._statusbar.showMessage(error_msg, 5000)
            QMessageBox.warning(self, "Config Apply Error", f"Failed to apply configuration:\n{e}")
    
    def _clear_ui(self):
        """Clear existing UI components to prepare for rebuild."""
        # Remove keyboard shortcuts — they are parented to the MainWindow
        # (not the central widget), so they survive a UI rebuild and would
        # otherwise accumulate: each config reload would add another set,
        # making every keypress fire N times.
        for shortcut in self.findChildren(QShortcut):
            shortcut.setEnabled(False)
            shortcut.deleteLater()

        # Remove central widget
        old_central = self.centralWidget()
        if old_central:
            old_central.deleteLater()
        self.setCentralWidget(None)

        
        # Remove toolbar
        for toolbar in self.findChildren(QToolBar):
            self.removeToolBar(toolbar)
            toolbar.deleteLater()
        
        # Remove statusbar (will be recreated)
        old_statusbar = self.statusBar()
        if old_statusbar:
            self.setStatusBar(None)
    
    def _on_slot_double_clicked(self, dt: datetime):
        """Handle double-click on empty time slot to create event."""
        self._open_event_dialog(initial_datetime=dt)
    
    def _on_event_clicked(self, event: EventData):
        """Handle single click on event - open for editing."""
        self._open_event_dialog(event=event)
    
    def _on_event_double_clicked(self, event: EventData):
        """Handle double-click on event to edit."""
        self._open_event_dialog(event=event)
    
    def _on_event_time_changed(self, event: EventData, new_start: datetime, new_end: datetime):
        """Handle event time change from drag-and-drop."""
        import sys
        
        # Skip if times haven't actually changed
        from library.timezone_utils import to_local_datetime
        old_start = to_local_datetime(event.start)
        old_end = to_local_datetime(event.end)
        
        # Compare times (ignoring timezone for comparison)
        if (new_start.replace(tzinfo=None) == old_start.replace(tzinfo=None) and
            new_end.replace(tzinfo=None) == old_end.replace(tzinfo=None)):
            return

        # Day-column values are always local wall-clock time. Strip any
        # tzinfo leaked from multi-day portion calculations.
        new_start = new_start.replace(tzinfo=None)
        new_end = new_end.replace(tzinfo=None)
        
        debug_log(Level.DEBUG, f"Event time changed: {event.summary}")
        debug_log(Level.DEBUG, f"  Old: {old_start} - {old_end}")
        debug_log(Level.DEBUG, f"  New: {new_start} - {new_end}")
        
        # Handle recurring events - ask user what to do
        if event.is_recurring:
            result = QMessageBox.question(
                self,
                "Modify Recurring Event",
                f"'{event.summary}' is a recurring event.\n\n"
                "Moving recurring events affects all instances in the series.\n"
                "To modify just this instance, edit the event and change dates there.\n\n"
                "Move all instances?",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel
            )
            if result != QMessageBox.Yes:
                # User cancelled - refresh to restore display
                self._refresh_events()
                return
        
        # Convert local times to UTC, then to the event's own timezone
        from library.timezone_utils import local_naive_to_utc
        
        new_start_utc = local_naive_to_utc(new_start)
        new_end_utc = local_naive_to_utc(new_end)
        
        tzid = event.immutable_event.tzid
        if tzid and tzid != "UTC":
            try:
                tz = pytz.timezone(tzid)
                new_start = new_start_utc.astimezone(tz)
                new_end = new_end_utc.astimezone(tz)
            except Exception:
                new_start = new_start_utc
                new_end = new_end_utc
        elif tzid is None:
            # Floating — keep naive local time (new_start/new_end already naive from signal)
            pass
        else:
            new_start = new_start_utc
            new_end = new_end_utc
        
        # event is an EventView — mutable via dirty-tracking
        event.start = new_start
        event.end = new_end
        
        # Mark as pending BEFORE sync and refresh to show triangle
        self.event_store.mark_pending(event.uid, "update", event.source.id)
        self._refresh_events()
        QApplication.processEvents()  # Force immediate repaint

        # Save through event store (sync to server)
        success = self.event_store.update_event(event)
        if success:
            self._refresh_events()
        else:
            # Refresh to restore original display
            self._refresh_events()
    
    def _on_new_event(self):
        """Handle new event button click."""
        # Default to current time
        now = datetime.now()
        # Round to next hour
        if now.minute > 0:
            now = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        self._open_event_dialog(initial_datetime=now)
    
    def _open_event_dialog(
        self,
        event: Optional[EventData] = None,
        initial_datetime: Optional[datetime] = None,
        prefill: Optional[EventPrefill] = None,
    ) -> EventDialog:
        """Open an event dialog window.

        *prefill*: values a new event starts with (a clone).
        """
        if event is None:
            # New event: make sure the configured default calendar has been
            # read (it may have been deferred — nothing cached at startup).
            self._resolve_startup_default_calendar()
        dialog = EventDialog(
            event_store=self.event_store,
            event_data=event,
            initial_datetime=initial_datetime,
            startup_default_calendar_id=self._startup_default_calendar_id,
            prefill=prefill,
        )

        dialog.event_saved.connect(self._on_event_saved)
        dialog.event_deleted.connect(self._on_event_deleted)
        dialog.closed.connect(lambda d=dialog: self._on_event_dialog_closed(d))
        dialog.clone_requested.connect(
            lambda p, d=dialog: self._open_clone_dialog(d, p))

        self._event_dialogs.append(dialog)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _open_clone_dialog(self, source: EventDialog, prefill: EventPrefill):
        """Open a new-event window for a clone of *source*'s event.

        Offset from the source window so the two do not sit exactly on
        top of each other (both restore the same saved geometry).
        """
        clone = self._open_event_dialog(prefill=prefill)
        clone.move(source.pos() + QPoint(30, 30))

    def _on_event_saved(self, event: EventData):
        """Handle event saved."""
        self._refresh_events()
    
    def _on_event_deleted(self, event: EventData):
        """Handle event deleted."""
        self._refresh_events()
        self._statusbar.showMessage(f"Event '{event.summary}' deleted", 3000)
    
    def _on_edit_config(self):
        """Open the configuration file with the system default application."""
        import subprocess
        config_path = Config.get_default_config_path()
        
        if not config_path.exists():
            QMessageBox.warning(
                self,
                "Config Not Found",
                f"Configuration file not found at:\n{config_path}\n\nPlease create the file first."
            )
            return
        
        try:
            subprocess.Popen(["xdg-open", str(config_path)])
            self._statusbar.showMessage(f"Opened config: {config_path}", 3000)
        except Exception as e:
            QMessageBox.critical(
                self,
                "Error",
                f"Could not open config file:\n{e}"
            )
    
    def closeEvent(self, event: QCloseEvent):
        """Handle window close."""
        # Close all event dialogs
        for dialog in self._event_dialogs[:]:
            dialog.close()
        
        # Save state
        self._save_state()
        
        # v2 uses task_dispatch — nothing to shut down explicitly
        from library.task_dispatch import shutdown_tasks
        shutdown_tasks()
        
        super().closeEvent(event)

