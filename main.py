import logging
import sys
import threading
from queue import Queue
from PyQt5 import QtWidgets
from PyQt5.QtCore import QDir

# AZRP: конфигурация журналов перенесена в JournalManager.
# from config import ROBOT_IP, LOG_PATH
from config import (
    ARCHIVE_DIR, JOURNAL_BACKUP_COUNT, JOURNAL_GUI_QUEUE_SIZE, JOURNAL_HISTORY_LIMIT,
    JOURNAL_MAX_BYTES, LOG_PATH, OPERATOR_LOG_PATH, ROBOT_IP,
)
from command_handler import CommandHandler
# from utils import setup_logging  # Старые обработчики заменены JournalManager.
from journal_manager import JournalManager
from robot_controller import RobotController
from system_status import SystemStatusManager
from ui_form_wp_gen import MainWindow
from commands import Command, CmdType
from ui.main_window import MainOperWindow

from heartbeat import Heartbeat
from watchdog_manager import WatchdogManager


class MainAppClass:
    def __init__(self):
        # AZRP: историю читаем до запуска обработчиков и рабочих потоков.
        # Поэтому записи этой сессии поступают в GUI только через очередь.
        # self.gui_log_queue = Queue(maxsize=2000)
        # self.logger = setup_logging(LOG_PATH, gui_queue=self.gui_log_queue)
        self.gui_log_queue = Queue(maxsize=JOURNAL_GUI_QUEUE_SIZE)
        self.journal = JournalManager(
            LOG_PATH, OPERATOR_LOG_PATH, ARCHIVE_DIR, self.gui_log_queue,
            max_bytes=JOURNAL_MAX_BYTES, backup_count=JOURNAL_BACKUP_COUNT,
        )
        journal_history = self.journal.load_history(JOURNAL_HISTORY_LIMIT)
        self.logger = self.journal.setup_logging()
        self.intentional_exit = False

        self.heartbit = Heartbeat(names=['rc', 'handler', 'signals', 'cycle',
                                         'modbus TCP', 'modbus RTU'], ttl_sec=10.0)

        self.cmd_queue = Queue(maxsize=1000)

        self.system_status_manager = SystemStatusManager()
        self.RobotController = RobotController(ROBOT_IP,
                                               self.cmd_queue,
                                               self.logger,
                                               heartbeat_cb=self.heartbit.beat,
                                               status_manager=self.system_status_manager,
                                               journal_manager=self.journal)
        self.ControllerThread = threading.Thread(
            target=self.RobotController.run,
            name="RobotControllerThread", daemon=True)
        self.ControllerThread.start()

        self.rc_ready = threading.Event()
        self.CommandHandler = CommandHandler(self.RobotController,
                                             self.cmd_queue,
                                             self.logger,
                                             heartbeat_cb=self.heartbit.beat)
        self.CommandHandlerThread = threading.Thread(target=self.CommandHandler.start,
                                                     name="CommandHandlerThread", daemon=True)
        self.CommandHandlerThread.start()

        self.watchdog = WatchdogManager(self.heartbit, interval_sec=5.0,
                                        logger=self.logger)
        self.watchdog.start()

        self.App = QtWidgets.QApplication([])

        self.Form = MainWindow(
            self.RobotController,
            self.cmd_queue,
            self.CommandHandler,
            heartbeat=self.heartbit,
            cmd_log_queue=self.gui_log_queue
        )
        self.Form.closeEvent = self.on_close
        self.Form.show()

        # Открываем файл стилей (если положили его в папку ui)
        QDir.setSearchPaths("azrp", [str("ui")])
        with open("ui/style.qss", "r", encoding="utf-8") as file:
            qss_styles = file.read()

        # Менеджер создан до RobotController для регистрации ошибок запуска.
        # self.system_status_manager = SystemStatusManager()
        self.OperForm = MainOperWindow(
            self.RobotController,
            self.cmd_queue,
            self.CommandHandler,
            heartbeat=self.heartbit,
            cmd_log_queue=self.gui_log_queue,
            journal_manager=self.journal,
            status_manager=self.system_status_manager,
        )

        # Применяем стили ко всему приложению
        self.OperForm.setStyleSheet(qss_styles)
        self.OperForm.load_journal_history(journal_history)

        self.OperForm.closeEvent = self.on_close
        self.OperForm.showFullScreen()
        # self.OperForm.show()

        self.watchdog.set_ready()
        self.logger.info("READY=1 sent")

    def hide_form(self, event):
        self.Form.hide()
        event.ignore()

    def on_close(self, event):
        self.watchdog.stop()
        self.intentional_exit = True
        try:
            self.cmd_queue.put_nowait(
                Command(CmdType.SHUTDOWN, {}, source="APP"))
        except Exception as e:
            print(e)
        self.CommandHandler.stop()
        self.RobotController.stop()

        event.accept()

    def run(self):
        self.App.exec_()


def main():
    try:
        app = MainAppClass()
        code = app.run()
        return 0
    except Exception:
        logging.exception("FATAL: unhandled exception")
        return 1


if __name__ == "__main__":
    sys.exit(main())
