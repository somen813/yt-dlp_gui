import sys
import os
import logging
from logging.handlers import TimedRotatingFileHandler

from PySide6.QtWidgets import QApplication
from core.paths import LOGS_DIR, get_app_version
from core.updater import migrate_legacy_directories
from ui.main_window import MainWindow

__version__ = get_app_version()

def setup_logging():
    log_dir = str(LOGS_DIR)
    os.makedirs(log_dir, exist_ok=True)

    log_format = '%(asctime)s [%(levelname)s] %(name)s: %(message)s'
    handlers = []

    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(errors="replace")
        except Exception:
            pass
        handlers.append(logging.StreamHandler(sys.stdout))

    log_file = os.path.join(log_dir, "app.log")
    try:
        file_handler = TimedRotatingFileHandler(
            log_file,
            when="midnight",
            interval=1,
            backupCount=14,
            encoding="utf-8",
            delay=True,
        )
        file_handler.setFormatter(logging.Formatter(log_format))
        handlers.append(file_handler)
    except Exception:
        pass

    logging.basicConfig(
        level=logging.INFO,
        format=log_format,
        handlers=handlers,
        force=True,
    )

def main():
    setup_logging()
    migrate_legacy_directories()
    logging.info(f"yt-dlp GUI v{__version__} を起動しています...")
    
    app = QApplication(sys.argv)
    app.setApplicationName(f"yt-dlp GUI v{__version__}")
    
    window = MainWindow()
    window.show()
    
    sys.exit(app.exec())

if __name__ == "__main__":
    main()