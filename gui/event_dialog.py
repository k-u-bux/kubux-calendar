"""
Event Dialog for creating and editing calendar events.

This is an independent window (not a modal dialog) for editing event details.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
import pytz

import json

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLineEdit, QTextEdit, QDateTimeEdit, QCheckBox,
    QComboBox, QPushButton, QLabel, QGroupBox,
    QSpinBox, QMessageBox, QFrame, QScrollArea
)
from PySide6.QtCore import Qt, Signal, QDateTime
from PySide6.QtGui import QFont, QCloseEvent, QFontMetrics

from backend import EventStore, EventView, RecurrenceRule

# EventView is what get_events() and create_event() return
EventData = EventView
from library.timezone_utils import ensure_tz, DATETIME_FORMAT, DATE_FORMAT
from library.log import debug_log, Level
from .widgets.recurrence_widget import RecurrenceWidget


# Common timezones for the selector.  Sorted by offset for convenience.
COMMON_TZ = [
    "UTC",
    # Americas
    "America/New_York", "America/Chicago", "America/Denver",
    "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu",
    "America/Toronto", "America/Vancouver", "America/Mexico_City",
    "America/Sao_Paulo", "America/Argentina/Buenos_Aires",
    # Europe
    "Europe/London", "Europe/Paris", "Europe/Berlin",
    "Europe/Madrid", "Europe/Rome", "Europe/Amsterdam",
    "Europe/Brussels", "Europe/Vienna", "Europe/Zurich",
    "Europe/Stockholm", "Europe/Oslo", "Europe/Copenhagen",
    "Europe/Warsaw", "Europe/Prague", "Europe/Budapest",
    "Europe/Athens", "Europe/Istanbul", "Europe/Moscow",
    "Europe/Helsinki", "Europe/Lisbon", "Europe/Dublin",
    # Africa
    "Africa/Cairo", "Africa/Casablanca", "Africa/Johannesburg",
    "Africa/Lagos", "Africa/Nairobi",
    # Asia
    "Asia/Dubai", "Asia/Karachi", "Asia/Kolkata",
    "Asia/Dhaka", "Asia/Bangkok", "Asia/Singapore",
    "Asia/Hong_Kong", "Asia/Shanghai", "Asia/Tokyo",
    "Asia/Seoul", "Asia/Jerusalem", "Asia/Riyadh",
    "Asia/Tehran", "Asia/Baghdad",
    # Australia / Pacific
    "Australia/Perth", "Australia/Adelaide", "Australia/Sydney",
    "Australia/Melbourne", "Australia/Brisbane",
    "Pacific/Auckland", "Pacific/Fiji", "Pacific/Guam",
    # Other
    "Atlantic/Azores", "Atlantic/Reykjavik",
    "Indian/Maldives", "Indian/Mauritius",
]

# Floating timezone sentinel
FLOATING_LABEL = "Floating"


@dataclass(frozen=True)
class EventPrefill:
    """Field values a new-event dialog starts with (a clone's source).

    *start*/*end* are naive wall-clock times in *tzid* (None = floating),
    exactly as the source dialog displayed them.  *calendar_id* None means
    the calendar a new event would start on.
    """
    summary: str
    calendar_id: Optional[str]
    all_day: bool
    tzid: Optional[str]
    start: datetime
    end: datetime
    location: str
    description: str
    recurrence: Optional[RecurrenceRule]


class EventDialog(QWidget):
    """Independent window for creating/editing calendar events."""

    event_saved = Signal(EventData)
    event_deleted = Signal(EventData)
    closed = Signal()
    clone_requested = Signal(object)  # EventPrefill of the values shown

    def __init__(self, event_store: EventStore, event_data: Optional[EventData] = None,
                 initial_datetime: Optional[datetime] = None, parent=None,
                 startup_default_calendar_id: Optional[str] = None,
                 prefill: Optional[EventPrefill] = None):
        """*startup_default_calendar_id*: calendar a **new** event starts on.

        Supplied by MainWindow from ``[General] default_calendar`` (read at
        startup, in memory).  It takes precedence over the remembered
        last-used calendar until this run has used one itself; the dialog
        never persists it.

        *prefill*: values a new event starts with (a clone); only used
        when *event_data* is None.
        """
        super().__init__(parent)
        self.event_store = event_store
        self.event_data = event_data
        self.is_new = event_data is None
        self.prefill = prefill if self.is_new else None
        self.initial_datetime = initial_datetime or datetime.now()
        self.startup_default_calendar_id = startup_default_calendar_id
        self.calendar_used_this_session = False
        self._display_tzid: Optional[str] = None  # tz the time fields currently display
        self._ignore_tz_change = False
        
        self._setup_window()
        self._setup_ui()
        self._populate_data()
    
    def _setup_window(self):
        if self.is_new:
            self.setWindowTitle(self.event_store.config.labels.dialog_new_event)
        else:
            # dialog_edit_event is a format template ("Edit: {}").  Labels
            # without a placeholder are used verbatim (summary appended).
            label = self.event_store.config.labels.dialog_edit_event
            try:
                title = label.format(self.event_data.summary) if "{}" in label else f"{label} {self.event_data.summary}"
            except Exception:
                title = f"{label} {self.event_data.summary}"
            self.setWindowTitle(title)

        self.setWindowFlags(Qt.Window)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMinimumSize(400, 500)
        
        # Dedicated state file (separate from EventStore's state.json)
        self._state_file = self.event_store.config.state_file.with_name("dialog_state.json")
        self._dialog_state = self._load_dialog_state()
        
        # Restore window geometry from JSON state
        geometry = self._dialog_state.get("event_dialog_geometry")
        if geometry:
            import base64
            self.restoreGeometry(base64.b64decode(geometry))
        else:
            self.resize(500, 600)
    
    def _load_dialog_state(self) -> dict:
        """Load dialog state from the dedicated state file."""
        if self._state_file.exists():
            try:
                with open(self._state_file, 'r') as f:
                    return json.load(f)
            except Exception:
                pass
        return {}
    
    def _save_dialog_state(self):
        """Save dialog state to the dedicated state file."""
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self._state_file, 'w') as f:
                json.dump(self._dialog_state, f, indent=2)
        except Exception as e:
            debug_log(Level.ERROR, f"Error saving dialog state: {e}")
    
    def _remember_calendar(self, calendar_id: str):
        """Remember the calendar a new event should start on.

        Written to the dialog state (it survives restarts) and flags this run
        as having used a calendar, which retires the config's startup default.
        """
        self._dialog_state["last_calendar_id"] = calendar_id
        self.calendar_used_this_session = True
    
    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        layout.setContentsMargins(8, 8, 8, 8)
        
        if self.event_data and self.event_data.read_only:
            notice = QLabel(self.event_store.config.labels.readonly_notice)
            notice.setStyleSheet(
                f"background: {self.event_store.config.colors.readonly_notice_background}; "
                f"padding: 8px; border-radius: 4px; "
                f"color: {self.event_store.config.colors.readonly_notice_text};"
            )
            layout.addWidget(notice)
        
        # Create scrollable content area
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameStyle(QFrame.NoFrame)
        
        # Content widget inside scroll area
        scroll_content = QWidget()
        content_layout = QVBoxLayout(scroll_content)
        content_layout.setSpacing(8)
        content_layout.setContentsMargins(0, 0, 0, 0)
        
        form = QFormLayout()
        form.setSpacing(8)
        
        self._title_edit = QLineEdit()
        self._title_edit.setPlaceholderText("Event title")
        form.addRow(self.event_store.config.labels.field_title, self._title_edit)
        
        self._calendar_combo = QComboBox()
        self._calendars = self.event_store.get_writable_calendars()
        for cal in self._calendars:
            self._calendar_combo.addItem(f"{cal.name} ({cal.account_name})", cal.id)
        
        # Show calendar dropdown for new events and editable existing events
        # Read-only events show a static label
        if self.event_data and self.event_data.read_only:
            # Read-only: show label
            cal_label = QLabel(f"{self.event_data.calendar_name}")
            form.addRow(self.event_store.config.labels.field_calendar, cal_label)
        else:
            # Editable: show dropdown
            form.addRow(self.event_store.config.labels.field_calendar, self._calendar_combo)
            
            if self.is_new:
                # New event: a clone keeps its source's calendar; otherwise
                # the config's [General] default_calendar decides at startup
                # (passed in by MainWindow), otherwise the calendar used
                # last — nothing is written here in any case.
                last_calendar_id = ((self.prefill.calendar_id if self.prefill else None)
                                    or self.startup_default_calendar_id
                                    or self._dialog_state.get("last_calendar_id"))
                if last_calendar_id:
                    for i in range(self._calendar_combo.count()):
                        if self._calendar_combo.itemData(i) == last_calendar_id:
                            self._calendar_combo.setCurrentIndex(i)
                            break
            else:
                # Pre-select the event's current calendar
                current_cal_id = self.event_data.source.id
                for i in range(self._calendar_combo.count()):
                    if self._calendar_combo.itemData(i) == current_cal_id:
                        self._calendar_combo.setCurrentIndex(i)
                        break
        
        self._all_day_check = QCheckBox(self.event_store.config.labels.checkbox_allday)
        self._all_day_check.stateChanged.connect(self._on_all_day_changed)
        form.addRow("", self._all_day_check)
        
        # Start time row with timezone
        start_row = QHBoxLayout()
        self._start_edit = QDateTimeEdit()
        self._start_edit.setCalendarPopup(True)
        self._start_edit.setDisplayFormat(DATETIME_FORMAT)
        self._start_edit.dateTimeChanged.connect(self._on_start_changed)
        start_row.addWidget(self._start_edit, 1)
        form.addRow(self.event_store.config.labels.field_start, start_row)
        
        # End time row with timezone
        end_row = QHBoxLayout()
        self._end_edit = QDateTimeEdit()
        self._end_edit.setCalendarPopup(True)
        self._end_edit.setDisplayFormat(DATETIME_FORMAT)
        end_row.addWidget(self._end_edit, 1)
        form.addRow(self.event_store.config.labels.field_end, end_row)
        
        # Timezone selector (shared for start and end)
        tz_row = QHBoxLayout()
        self._tz_combo = QComboBox()
        for tz in COMMON_TZ:
            self._tz_combo.addItem(tz)
        self._tz_combo.addItem(FLOATING_LABEL)
        self._tz_combo.setToolTip("Event timezone. 'Floating' means local time with no fixed timezone.")
        self._tz_combo.currentIndexChanged.connect(self._on_tz_changed)
        tz_row.addWidget(self._tz_combo, 1)
        form.addRow(self.event_store.config.labels.field_timezone, tz_row)
        
        self._location_edit = QLineEdit()
        self._location_edit.setPlaceholderText("Location (optional)")
        form.addRow(self.event_store.config.labels.field_location, self._location_edit)
        
        self._description_edit = QTextEdit()
        self._description_edit.setPlaceholderText("Description (optional)")
        # Set a reasonable minimum height for description (5 lines)
        fm = QFontMetrics(self._description_edit.font())
        min_height = fm.height() * 5 + 10
        self._description_edit.setMinimumHeight(min_height)
        form.addRow(self.event_store.config.labels.field_description, self._description_edit)
        
        content_layout.addLayout(form)
        
        self._recurrence_widget = RecurrenceWidget(labels_config=self.event_store.config.labels)
        content_layout.addWidget(self._recurrence_widget)
        
        scroll.setWidget(scroll_content)
        layout.addWidget(scroll, 1)  # stretch factor 1 - scroll area gets extra space
        
        button_layout = QHBoxLayout()
        
        if not self.is_new and not (self.event_data and self.event_data.read_only):
            self._delete_btn = QPushButton(self.event_store.config.labels.button_delete)
            self._delete_btn.setStyleSheet(
                f"background: {self.event_store.config.colors.button_delete_background}; "
                f"color: {self.event_store.config.colors.button_delete_text};"
            )
            self._delete_btn.clicked.connect(self._on_delete)
            button_layout.addWidget(self._delete_btn)

        self._clone_btn = None
        if not self.is_new:
            self._clone_btn = QPushButton(self.event_store.config.labels.button_clone)
            self._clone_btn.clicked.connect(self._on_clone)
            button_layout.addWidget(self._clone_btn)

        button_layout.addStretch()
        
        self._cancel_btn = QPushButton(self.event_store.config.labels.button_cancel)
        self._cancel_btn.clicked.connect(self.close)
        button_layout.addWidget(self._cancel_btn)
        
        if not (self.event_data and self.event_data.read_only):
            self._save_btn = QPushButton(self.event_store.config.labels.button_save)
            self._save_btn.setStyleSheet(
                f"background: {self.event_store.config.colors.button_save_background}; "
                f"color: {self.event_store.config.colors.button_save_text};"
            )
            self._save_btn.clicked.connect(self._on_save)
            self._save_btn.setDefault(True)
            button_layout.addWidget(self._save_btn)
        
        layout.addLayout(button_layout)
        
        if self.event_data and self.event_data.read_only:
            self._title_edit.setReadOnly(True)
            self._location_edit.setReadOnly(True)
            self._description_edit.setReadOnly(True)
            self._start_edit.setEnabled(False)
            self._end_edit.setEnabled(False)
            self._all_day_check.setEnabled(False)
            self._tz_combo.setEnabled(False)
            self._recurrence_widget.setEnabled(False)
    
    def _get_stored_tzid(self) -> Optional[str]:
        """Read TZID directly from the ImmutableEvent (already parsed)."""
        if self.event_data is None:
            return None
        try:
            ev = self.event_data.immutable_event if hasattr(self.event_data, 'immutable_event') else self.event_data
            return ev.tzid if hasattr(ev, 'tzid') else None
        except Exception:
            return None
    
    def _set_tz_combo(self, tzid: Optional[str]):
        """Set the timezone combo to match *tzid*.  *None* = Floating."""
        label = tzid if tzid is not None else FLOATING_LABEL
        idx = self._tz_combo.findText(label)
        if idx >= 0:
            self._tz_combo.setCurrentIndex(idx)
        else:
            self._tz_combo.addItem(label)
            self._tz_combo.setCurrentIndex(self._tz_combo.count() - 1)
    
    def _get_tzid_from_combo(self) -> Optional[str]:
        """Return the selected TZID, or None for Floating."""
        text = self._tz_combo.currentText().strip()
        if text == FLOATING_LABEL:
            return None
        return text if text else None
    
    
    def _populate_data(self):
        if self.event_data:
            stored_tzid = self._get_stored_tzid()
            self._display_tzid = stored_tzid  # init BEFORE setting combo, so _on_tz_changed has a valid old_tzid
            self._set_tz_combo(stored_tzid)
            
            self._title_edit.setText(self.event_data.summary)
            self._location_edit.setText(self.event_data.location)
            self._description_edit.setText(self.event_data.description)
            self._all_day_check.setChecked(self.event_data.all_day)
            
            # Display times in the event's own timezone
            start_dt = self.event_data.start
            end_dt = self.event_data.end
            if stored_tzid and stored_tzid != "UTC" and start_dt.tzinfo is not None:
                try:
                    tz = pytz.timezone(stored_tzid)
                    start_dt = start_dt.astimezone(tz)
                    end_dt = end_dt.astimezone(tz)
                except Exception:
                    pass
            
            self._start_edit.setDateTime(QDateTime(start_dt.replace(tzinfo=None)))
            self._end_edit.setDateTime(QDateTime(end_dt.replace(tzinfo=None)))
            self._recurrence_widget.set_recurrence(self.event_data.recurrence)
        elif self.prefill:
            # Clone — the source dialog's values, times as it displayed them
            p = self.prefill
            self._display_tzid = p.tzid  # init BEFORE setting combo, so _on_tz_changed has a valid old_tzid
            self._set_tz_combo(p.tzid)
            self._title_edit.setText(p.summary)
            self._location_edit.setText(p.location)
            self._description_edit.setText(p.description)
            self._all_day_check.setChecked(p.all_day)
            self._start_edit.setDateTime(QDateTime(p.start))
            self._end_edit.setDateTime(QDateTime(p.end))
            self._recurrence_widget.set_recurrence(p.recurrence)
        else:
            # New event — default to the configured local timezone
            try:
                local_tz = pytz.timezone(self.event_store.config.timezone)
            except Exception:
                from library.timezone_utils import get_local_timezone
                local_tz = get_local_timezone()
            
            local_tz_str = str(local_tz)
            self._display_tzid = local_tz_str  # init BEFORE setting combo, so _on_tz_changed has a valid old_tzid
            self._set_tz_combo(local_tz_str)
            
            start = self.initial_datetime
            if start.tzinfo:
                start = start.astimezone(local_tz).replace(tzinfo=None) if local_tz else start.replace(tzinfo=None)
            minutes = (start.minute // 30) * 30
            start = start.replace(minute=minutes, second=0, microsecond=0)
            end = start + timedelta(hours=1)
            self._start_edit.setDateTime(QDateTime(start))
            self._end_edit.setDateTime(QDateTime(end))
    
    def _on_all_day_changed(self, state: int):
        is_all_day = state == Qt.Checked
        fmt = DATE_FORMAT if is_all_day else DATETIME_FORMAT
        self._start_edit.setDisplayFormat(fmt)
        self._end_edit.setDisplayFormat(fmt)
    
    def _on_tz_changed(self, index: int):
        """When user changes the timezone combo, adjust displayed time."""
        if self._ignore_tz_change:
            return
        
        new_tzid = self._get_tzid_from_combo()
        if new_tzid == self._display_tzid:
            return
        old_tzid = self._display_tzid
        
        if old_tzid is None:
            # Was floating — just store the new tz, don't adjust time
            self._display_tzid = new_tzid
            return
        
        # Localize displayed times from old tz, convert to new tz
        start_naive = self._start_edit.dateTime().toPython()
        end_naive = self._end_edit.dateTime().toPython()
        
        try:
            old_tz = pytz.timezone(old_tzid)
            new_tz = pytz.timezone(new_tzid) if new_tzid else None
        except Exception:
            self._display_tzid = new_tzid
            return
        
        start_aware = old_tz.localize(start_naive)
        end_aware = old_tz.localize(end_naive)
        
        if new_tzid:
            start_naive_new = start_aware.astimezone(new_tz).replace(tzinfo=None)
            end_naive_new = end_aware.astimezone(new_tz).replace(tzinfo=None)
        else:
            # Switching to Floating — display local wall-clock time
            from library.timezone_utils import get_local_timezone
            loc = get_local_timezone()
            start_naive_new = start_aware.astimezone(loc).replace(tzinfo=None)
            end_naive_new = end_aware.astimezone(loc).replace(tzinfo=None)
        
        self._ignore_tz_change = True
        self._start_edit.setDateTime(QDateTime(start_naive_new))
        self._end_edit.setDateTime(QDateTime(end_naive_new))
        self._ignore_tz_change = False
        
        self._display_tzid = new_tzid
    
    def _on_start_changed(self, dt: QDateTime):
        if self._ignore_tz_change:
            return
        if self._end_edit.dateTime() <= dt:
            if self._all_day_check.isChecked():
                self._end_edit.setDateTime(dt.addDays(1))
            else:
                self._end_edit.setDateTime(dt.addSecs(3600))
    
    def _on_save(self):
        title = self._title_edit.text().strip()
        if not title:
            QMessageBox.warning(self, "Validation Error", "Please enter an event title.")
            self._title_edit.setFocus()
            return
        
        # Get times from UI (naive datetimes — timezone from combo)
        start_naive = self._start_edit.dateTime().toPython()
        end_naive = self._end_edit.dateTime().toPython()
        
        if end_naive <= start_naive:
            QMessageBox.warning(self, "Validation Error", "End time must be after start time.")
            return
        
        # Apply the selected timezone
        tzid = self._get_tzid_from_combo()
        if tzid:
            start_dt = ensure_tz(start_naive, tzid)
            end_dt = ensure_tz(end_naive, tzid)
        else:
            # Floating — keep naive
            start_dt = start_naive
            end_dt = end_naive
        
        recurrence = self._recurrence_widget.get_recurrence()
        
        if self.is_new:
            calendar_id = self._calendar_combo.currentData()
            if not calendar_id:
                QMessageBox.warning(self, "Error", "Please select a calendar.")
                return
            
            new_event = self.event_store.create_event(
                calendar_id=calendar_id, summary=title, start=start_dt, end=end_dt,
                description=self._description_edit.toPlainText(),
                location=self._location_edit.text().strip(),
                all_day=self._all_day_check.isChecked(), recurrence=recurrence
            )
            if new_event:
                # Save last used calendar
                self._remember_calendar(calendar_id)
                self.event_saved.emit(new_event)
                self.close()
            else:
                QMessageBox.critical(self, "Error", "Failed to create event.")
        else:
            # Get the underlying CalEvent for modification
            # (EventInstance.event is the CalEvent)
            cal_event = self.event_data.event if hasattr(self.event_data, 'event') else self.event_data
            
            # Check if calendar changed
            selected_calendar_id = self._calendar_combo.currentData()
            current_calendar_id = self.event_data.source.id
            calendar_changed = selected_calendar_id != current_calendar_id
            
            if calendar_changed:
                # Move event to new calendar (creates in new, deletes from old)
                # First update the event data
                cal_event.summary = title
                cal_event.start = start_dt
                cal_event.end = end_dt
                cal_event.description = self._description_edit.toPlainText()
                cal_event.location = self._location_edit.text().strip()
                cal_event.all_day = self._all_day_check.isChecked()
                cal_event.recurrence = recurrence
                
                moved_event = self.event_store.move_event(cal_event, selected_calendar_id)
                if moved_event:
                    # Save last used calendar for new events
                    self._remember_calendar(selected_calendar_id)
                    self.event_saved.emit(moved_event)
                    self.close()

                else:
                    QMessageBox.critical(self, "Error", "Failed to move event to new calendar.")
            else:
                # Same calendar - just update
                cal_event.summary = title
                cal_event.start = start_dt
                cal_event.end = end_dt
                cal_event.description = self._description_edit.toPlainText()
                cal_event.location = self._location_edit.text().strip()
                cal_event.all_day = self._all_day_check.isChecked()
                cal_event.recurrence = recurrence  # Apply recurrence rule
                
                if self.event_store.update_event(cal_event):
                    self.event_saved.emit(self.event_data)
                    self.close()
                else:
                    QMessageBox.critical(self, "Error", "Failed to update event.")

    def _on_clone(self):
        """Ask for a new-event window holding the values shown here.

        This dialog stays open and unchanged, so it can be cloned again or
        still be saved.  Edits typed into the fields but not saved are
        carried into the clone.  A clone of a read-only event starts on the
        calendar a new event would use.
        """
        calendar_id = None if self.event_data.read_only else self._calendar_combo.currentData()
        self.clone_requested.emit(EventPrefill(
            summary=self._title_edit.text(),
            calendar_id=calendar_id,
            all_day=self._all_day_check.isChecked(),
            tzid=self._get_tzid_from_combo(),
            start=self._start_edit.dateTime().toPython(),
            end=self._end_edit.dateTime().toPython(),
            location=self._location_edit.text(),
            description=self._description_edit.toPlainText(),
            recurrence=self._recurrence_widget.get_recurrence(),
        ))

    def _on_delete(self):
        import sys
        if self.event_data is None:
            return
        
        cal_event = self.event_data.event if hasattr(self.event_data, 'event') else self.event_data
        debug_log(Level.DEBUG, f"dialog: delete uid={self.event_data.uid} summary='{self.event_data.summary}' recurring={self.event_data.is_recurring}")
        
        if self.event_data.is_recurring:
            result = QMessageBox.question(self, "Delete Recurring Event",
                "This is a recurring event. Do you want to delete all occurrences?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Cancel)
            if result == QMessageBox.Cancel:
                return
            elif result == QMessageBox.No:
                instance_start = self.event_data.start
                debug_log(Level.DEBUG, f"dialog: deleting recurring instance at {instance_start}")
                if self.event_store.delete_recurring_instance(cal_event, instance_start):
                    debug_log(Level.DEBUG, "dialog: delete_recurring_instance OK")
                    self.event_deleted.emit(self.event_data)
                    self.close()
                else:
                    debug_log(Level.DEBUG, "dialog: delete_recurring_instance FAILED")
                return
        else:
            debug_log(Level.DEBUG, "dialog: deleting single event")
        
        ok = self.event_store.delete_event(cal_event)
        debug_log(Level.DEBUG, f"dialog: delete_event returned {ok}")
        if ok:
            self.event_deleted.emit(self.event_data)
            self.close()
        else:
            debug_log(Level.DEBUG, "dialog: delete_event FAILED")
    
    def closeEvent(self, close_event: QCloseEvent):
        # Save window geometry (encode as base64 for JSON)
        import base64
        self._dialog_state["event_dialog_geometry"] = base64.b64encode(self.saveGeometry().data()).decode('utf-8')
        self._save_dialog_state()
        self.closed.emit()
        super().closeEvent(close_event)