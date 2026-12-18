import sys
import os
import logging

from PySide6.QtWidgets import QApplication
from core.paths import LOGS_DIR, get_app_version
from core.updater import migrate_legacy_directories
from ui.main_window import MainWindow

__version__ = get_app_version()

def setup_logging():
    log_dir = str(LOGS_DIR)
    os.makedirs(log_dir, exist_ok=True)
    
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        handlers=[
            logging.StreamHandler(sys.stdout)
        ]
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