#!/usr/bin/env python3
"""
Kubux Calendar - A PySide6 desktop calendar for CalDAV (Nextcloud) and ICS subscriptions.
"""

from library.log import silence_unattended_output  # first: closes stdout+stderr when detached
silence_unattended_output()

import sys
import argparse
from pathlib import Path

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon

from backend.config import Config
from library.log import set_level, Level
from gui.main_window import MainWindow


def parse_args():
    parser = argparse.ArgumentParser(
        description="Kubux Calendar - A desktop calendar for Nextcloud and ICS subscriptions"
    )
    parser.add_argument(
        "-c", "--config",
        type=Path,
        help="Path to configuration file (default: auto-detect)"
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Force debug output to stderr (only when started from a terminal)"
    )
    return parser.parse_args()


def main():
    args = parse_args()
    
    # Enable high DPI scaling
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    
    # Create application.  Qt takes the instance part of the X window class
    # (WM_CLASS) from argv[0], which the installed wrapper makes the path of
    # this script; "kubux-calendar" matches StartupWMClass in
    # kubux-calendar.desktop, so taskbars find the entry and its icon.
    app = QApplication(["kubux-calendar"] + sys.argv[1:])
    app.setApplicationName("Kubux Calendar")
    # The window's own icon (_NET_WM_ICON), from the icon theme, for window
    # managers and task switchers that do not look at .desktop files.
    app.setWindowIcon(QIcon.fromTheme("kubux-calendar"))
    
    # Load configuration
    try:
        config = Config.load(args.config)
    except FileNotFoundError as e:
        print(f"Error: {e}")
        print(f"\nPlease create a configuration file at:")
        print(f"  {Config.get_default_config_path()}")
        print("\nExample configuration:")
        print("""
[General]
password_program = /usr/bin/pass
# Calendar the event editor pre-selects (id, <account>/<calendar>, or name):
# default_calendar = Nextcloud.Primary/beruflich

[Nextcloud.Primary]
url = https://nextcloud.example.com
username = your_username
password_key = nextcloud/password

[Subscription.Example]
url = https://example.com/calendar.ics
name = Example Calendar
color = #4285f4
""")
        sys.exit(1)
    except Exception as e:
        print(f"Error loading configuration: {e}")
        sys.exit(1)
    
    # Set log level: CLI --debug overrides config
    if args.debug:
        set_level(Level.DEBUG)
    else:
        level_map = {"debug": Level.DEBUG, "info": Level.INFO,
                     "warn": Level.WARN, "error": Level.ERROR,
                     "silent": Level.SILENT}
        set_level(level_map.get(config.log_level, Level.WARN))
    
    # Create and show main window
    window = MainWindow(config)
    window.show()
    
    # Run event loop
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
