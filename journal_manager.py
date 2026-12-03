"""Запись, чтение и архивирование журналов AZRP без зависимости от Qt."""

import json
import logging
import re
from collections import deque
from datetime import datetime
from io import BytesIO
from logging.handlers import RotatingFileHandler
from pathlib import Path
from queue import Full
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile


MOTION_LOGGER_NAME = "robopro.motion"
_FIELD_SEPARATOR = " | "
_FIELD_ESCAPES = {"\\": r"\\", "|": r"\|", "\n": r"\n", "\r": r"\r", "\t": r"\t"}
_FIELD_UNESCAPES = {escape[1]: character for character, escape in _FIELD_ESCAPES.items()}
_ESCAPE_PATTERN = re.compile(r"[\\|\n\r\t\ud800-\udfff]")
_UNESCAPE_PATTERN = re.compile(r"\\(?:u([dD][89a-fA-F][0-9a-fA-F]{2})|(.))|[\\|\n\r\t]")


def _escape_field(value):
    # Одиночные суррогаты могут прийти из старого JSON или из имени файла.
    # Пишем их как ASCII-последовательности, сохраняя корректный UTF-8.
    return _ESCAPE_PATTERN.sub(
        lambda match: _FIELD_ESCAPES.get(match[0]) or f"\\u{ord(match[0]):04x}", value,
    )


def _unescape_field(value):
    def decode(match):
        if match[1] is not None:
            return chr(int(match[1], 16))
        if match[2] in _FIELD_UNESCAPES:
            return _FIELD_UNESCAPES[match[2]]
        raise ValueError("Некорректное экранирование поля журнала")

    return _UNESCAPE_PATTERN.sub(decode, value)


def _technical_tab_level(source):
    return logging.DEBUG if source == MOTION_LOGGER_NAME else logging.INFO


class _JournalHandler(logging.Handler):
    """Записывает обе ветки журнала под одним стандартным замком Handler."""

    def __init__(self, manager):
        super().__init__()
        self.manager = manager

    def emit(self, record):
        try:
            self.manager._write_record(record)
        except Exception:
            self.handleError(record)


class JournalManager:
    def __init__(self, log_path, operator_log_path, archive_dir, gui_queue,
                 *, max_bytes, backup_count):
        self.log_path = Path(log_path)
        self.operator_log_path = Path(operator_log_path)
        self.archive_dir = Path(archive_dir)
        self.gui_queue = gui_queue
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        self._dropped_gui_records = 0
        self._file_level = logging.INFO
        self._handler = _JournalHandler(self)
        self._handler.addFilter(self._allows_file_record)
        self._message_formatter = logging.Formatter()
        self.logger = logging.getLogger("robopro")

    def setup_logging(self, level=logging.INFO):
        """Подключает обработчики один раз за запуск приложения."""
        if self._handler in self.logger.handlers:
            return self.logger
        if any(isinstance(handler, _JournalHandler) for handler in self.logger.handlers):
            raise RuntimeError("Журнал robopro уже настроен другим экземпляром JournalManager")

        self.archive_dir.mkdir(parents=True, exist_ok=True)
        technical_file = self._file_handler(self.log_path)
        try:
            self._operator_file = self._file_handler(self.operator_log_path)
        except OSError:
            technical_file.close()
            raise
        self._technical_file = technical_file
        self._console = logging.StreamHandler()
        self._console.setLevel(level)
        self._console.addFilter(
            lambda record: record.name != MOTION_LOGGER_NAME or record.levelno >= logging.WARNING
        )
        self._console.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(threadName)s %(name)s: %(message)s"
        ))
        self.logger.setLevel(level)
        self.logger.propagate = False

        # AZRP: техническому журналу движения доступен DEBUG при обычном пороге INFO.
        motion_logger = self.logger.getChild("motion")
        self._previous_motion_level = motion_logger.level
        motion_logger.setLevel(logging.DEBUG)
        self._file_level = level
        # self._handler.setLevel(level)  # Общий порог заменён фильтром _allows_file_record().
        self._handler.setLevel(min(level, logging.DEBUG))
        self.logger.addHandler(self._handler)
        self.logger.addHandler(self._console)
        return self.logger

    def _allows_file_record(self, record):
        minimum = logging.DEBUG if record.name == MOTION_LOGGER_NAME else self._file_level
        return record.levelno >= minimum

    def close(self):
        if self._handler not in self.logger.handlers:
            return
        self.logger.removeHandler(self._handler)
        self.logger.removeHandler(self._console)
        self.logger.getChild("motion").setLevel(self._previous_motion_level)
        with self._handler.lock:
            for handler in (self._technical_file, self._operator_file, self._console, self._handler):
                handler.close()

    def _file_handler(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        return RotatingFileHandler(
            path, maxBytes=self._max_bytes, backupCount=self._backup_count,
            encoding="utf-8", errors="backslashreplace",
        )

    def log_process(self, text, source="operator"):
        self.logger.getChild(source).info(
            "%s", text, extra={"journal_kind": "process", "journal_source": source}
        )

    def log_alert(self, code, text, severity="warning", source="system"):
        level = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR,
                 "critical": logging.CRITICAL}.get(severity.lower())
        if level is None:
            raise ValueError(f"Неизвестный уровень события: {severity}")
        self.logger.getChild(source).log(
            level, "%s", text, extra={
                "journal_kind": "alert", "journal_source": source, "journal_code": str(code)
            },
        )

    @property
    def dropped_gui_records(self):
        with self._handler.lock:
            return self._dropped_gui_records

    def _write_record(self, record):
        timestamp = datetime.fromtimestamp(record.created).astimezone()
        # AZRP: формат даты для обоих файлов задаётся в _format_entry().
        # encoded_time = timestamp.isoformat(timespec="milliseconds")
        text = self._message_formatter.format(record)
        kind = getattr(record, "journal_kind", "technical")
        entry = {
            "timestamp": timestamp,
            "kind": kind,
            "level": record.levelname,
            "source": getattr(record, "journal_source", record.name),
            "code": getattr(record, "journal_code", ""),
            "text": text,
        }

        # AZRP: запись табличного формата и JSON заменена общим _format_entry().
        # Прежние файлы по-прежнему читаются в _segment_entries().
        # Табуляция отмечает продолжение записи, включая строки traceback.
        # Поля потока и логгера в JSON допускают любые имена без неоднозначных разделителей.
        # header = "\t".join((
        #     encoded_time, record.levelname, json.dumps(record.threadName, ensure_ascii=False),
        #     json.dumps(record.name, ensure_ascii=False),
        # ))
        # message = text.replace("\r\n", "\n").replace("\r", r"\r").replace("\n", "\n\t")
        # self._write_line(self._technical_file, f"{header}\t{message}")
        #
        # if kind in ("process", "alert"):
        #     self._write_line(self._operator_file, json.dumps(
        #         {**entry, "timestamp": encoded_time}, ensure_ascii=False,
        #     ))

        thread_name = record.threadName if record.threadName is not None else "-"
        file_entry = {**entry, "thread": thread_name}
        technical_entry = {**file_entry, "kind": "technical", "source": record.name}
        self._write_line(self._technical_file, self._format_entry(technical_entry))

        if kind in ("process", "alert"):
            self._write_line(self._operator_file, self._format_entry(file_entry))
            entry["logger_name"] = record.name

        # AZRP: _technical_tab_level() также пропускает DEBUG источника robopro.motion.
        # if record.levelno >= logging.INFO and self.gui_queue is not None:
        if self.gui_queue is not None and record.levelno >= _technical_tab_level(record.name):
            try:
                self.gui_queue.put_nowait(entry)
            except Full:
                self._dropped_gui_records += 1

    @staticmethod
    def _write_line(handler, text):
        handler.handle(logging.LogRecord("robopro", logging.INFO, "", 0, text, (), None))

    # AZRP: поштучный пропуск повреждений заменён проверкой целых сегментов
    # в load_history() и _segment_entries(). За повреждённым сегментом история обрывается.
    # def load_history(self, limit):
    #     """Вызывается при запуске до подключения обработчиков и запуска производителей."""
    #     history = {"technical": [], "process": [], "alert": []}
    #     if limit <= 0:
    #         return history
    #
    #     for path in self._segments(self.log_path):
    #         for entry in self._technical_entries(path):
    #             history["technical"].append(entry)
    #             if len(history["technical"]) == limit:
    #                 break
    #         if len(history["technical"]) == limit:
    #             break
    #
    #     for path in self._segments(self.operator_log_path):
    #         for line in self._reverse_lines(path):
    #             try:
    #                 entry = json.loads(line)
    #                 kind = entry["kind"]
    #                 if kind not in ("process", "alert") or len(history[kind]) == limit:
    #                     continue
    #                 if not all(isinstance(entry[key], str)
    #                            for key in ("timestamp", "level", "source", "code", "text")):
    #                     continue
    #                 entry["timestamp"] = datetime.fromisoformat(entry["timestamp"])
    #             except (KeyError, TypeError, ValueError, RecursionError):
    #                 continue
    #             history[kind].append(entry)
    #             if len(history["process"]) == len(history["alert"]) == limit:
    #                 break
    #         if len(history["process"]) == len(history["alert"]) == limit:
    #             break
    #
    #     for entries in history.values():
    #         entries.reverse()
    #     return history

    def load_history(self, limit):
        """Восстанавливает историю до подключения обработчиков записи."""
        history = {"technical": [], "process": [], "alert": []}
        if limit <= 0:
            return history

        for base, categories in (
            (self.log_path, ("technical",)),
            (self.operator_log_path, ("process", "alert")),
        ):
            technical = base == self.log_path
            for path in self._segments(base):
                pending = {kind: deque(maxlen=limit - len(history[kind])) for kind in categories}
                try:
                    with path.open("rb") as stream:
                        for entry in self._segment_entries(stream, technical=technical):
                            # AZRP: фильтр вкладки применяем здесь. Архив включает и
                            # технические записи, которые не выводятся в интерфейсе.
                            # pending[entry["kind"]].append(entry)
                            if technical and (
                                self._level_number(entry["level"]) < _technical_tab_level(entry["source"])
                            ):
                                continue
                            pending[entry["kind"]].append(entry)
                except (OSError, ValueError, RecursionError):
                    # Отсутствующий файл штатно завершает цепочку. Ошибки чтения и
                    # формата также отсекают сегмент без добавления его записей.
                    break

                for kind in categories:
                    history[kind].extend(reversed(pending[kind]))
                if all(len(history[kind]) == limit for kind in categories):
                    break

        for entries in history.values():
            entries.reverse()
        return history

    def _segments(self, path):
        yield path
        for number in range(1, self._backup_count + 1):
            yield path.with_name(f"{path.name}.{number}")

    # AZRP: обратный поиск отдельных строк заменён потоковой проверкой всего
    # сегмента в _segment_entries(), общей для чтения истории и архива.
    # @staticmethod
    # def _reverse_lines(path):
    #     try:
    #         stream = path.open("rb")
    #     except FileNotFoundError:
    #         return
    #     with stream:
    #         position = stream.seek(0, 2)
    #         partial = b""
    #         while position:
    #             size = min(65536, position)
    #             position -= size
    #             stream.seek(position)
    #             partial, *lines = (stream.read(size) + partial).split(b"\n")
    #             yield from (line.removesuffix(b"\r") for line in reversed(lines))
    #         if partial:
    #             yield partial.removesuffix(b"\r")
    #
    # def _technical_entries(self, path):
    #     continuation = []
    #     for raw in self._reverse_lines(path):
    #         if not raw:
    #             continue
    #         if raw.startswith(b"\t"):
    #             continuation.append(raw[1:].decode("utf-8", errors="replace"))
    #             continue
    #         tail, continuation = continuation, []
    #         try:
    #             stamp, level, thread, source, text = raw.decode("utf-8").split("\t", 4)
    #             timestamp = datetime.fromisoformat(stamp)
    #             source = json.loads(source)
    #             if not isinstance(source, str) or not isinstance(json.loads(thread), str):
    #                 continue
    #             number = logging.getLevelName(level)
    #             if isinstance(number, int) and number < logging.INFO:
    #                 continue
    #         except (TypeError, ValueError):
    #             continue
    #         yield {
    #             "timestamp": timestamp, "kind": "technical", "level": level, "source": source,
    #             "code": "", "text": "\n".join((text, *reversed(tail))),
    #         }

    @staticmethod
    def _validated_timestamp(stamp):
        timestamp = datetime.fromisoformat(stamp)
        if timestamp.tzinfo is None or timestamp.isoformat(timespec="milliseconds") != stamp:
            raise ValueError("Некорректное время записи")
        return timestamp

    @staticmethod
    def _level_number(level):
        number = logging.getLevelName(level)
        if isinstance(number, int):
            return number
        if level.startswith("Level "):
            return int(level[6:])
        raise ValueError("Некорректный уровень записи")

    @staticmethod
    def _reject_json_constant(value):
        raise ValueError(f"Недопустимая константа JSON: {value}")

    # AZRP: чтение одного формата на ветку заменено общим разбором в
    # _segment_entries(). Старые записи обрабатываются вместе с новыми.
    # def _segment_entries(self, stream, *, technical):
    #     lines = (raw.decode("utf-8").removesuffix("\n").removesuffix("\r") for raw in stream)
    #     if technical:
    #         yield from self._technical_entries(lines)
    #         return
    #
    #     for line in lines:
    #         entry = json.loads(line, parse_constant=self._reject_json_constant)
    #         if not isinstance(entry, dict) or not all(
    #             isinstance(entry.get(field), str)
    #             for field in ("timestamp", "kind", "level", "source", "code", "text")
    #         ):
    #             raise ValueError("Некорректная структура операторской записи")
    #         if entry["kind"] not in ("process", "alert"):
    #             raise ValueError("Неизвестный тип операторской записи")
    #         self._level_number(entry["level"])
    #         entry["timestamp"] = self._validated_timestamp(entry["timestamp"])
    #         yield entry
    #
    # def _technical_entries(self, lines):
    #     entry = None
    #     continuation = []
    #     for line in lines:
    #         if line.startswith("\t"):
    #             if entry is None:
    #                 raise ValueError("Продолжение технической записи без заголовка")
    #             continuation.append(line[1:])
    #             continue
    #
    #         if (
    #             entry is not None
    #             and self._level_number(entry["level"]) >= _technical_tab_level(entry["source"])
    #         ):
    #             entry["text"] = "\n".join((entry["text"], *continuation))
    #             yield entry
    #
    #         stamp, level, thread, source, text = line.split("\t", 4)
    #         logger_name = json.loads(source)
    #         if not isinstance(logger_name, str) or not isinstance(json.loads(thread), str):
    #             raise ValueError("Некорректное имя потока или логгера")
    #         entry = {
    #             "timestamp": self._validated_timestamp(stamp), "kind": "technical",
    #             "level": level, "source": logger_name, "code": "", "text": text,
    #         }
    #         continuation = []
    #
    #     if (
    #         entry is not None
    #         and self._level_number(entry["level"]) >= _technical_tab_level(entry["source"])
    #     ):
    #         entry["text"] = "\n".join((entry["text"], *continuation))
    #         yield entry

    @staticmethod
    def _format_entry(entry):
        code = entry["code"]
        escaped_code = r"\-" if code == "-" else _escape_field(code or "-")
        return _FIELD_SEPARATOR.join((
            entry["timestamp"].isoformat(sep=" ", timespec="milliseconds"),
            _escape_field(entry["level"]), entry["kind"], escaped_code,
            _escape_field(entry["source"]), _escape_field(entry["thread"]),
            _escape_field(entry["text"]),
        ))

    def _parse_entry(self, line):
        stamp, level, kind, code, source, thread, message = line.split(_FIELD_SEPARATOR, 6)
        if stamp[10:11] != " ":
            raise ValueError("Некорректное время записи")
        level = _unescape_field(level)
        self._level_number(level)
        if code == "-":
            code = ""
        elif code == r"\-":
            code = "-"
        else:
            code = _unescape_field(code)
        return {
            "timestamp": self._validated_timestamp(stamp.replace(" ", "T", 1)),
            "kind": kind, "level": level, "code": code,
            "source": _unescape_field(source), "thread": _unescape_field(thread),
            "text": _unescape_field(message),
        }

    def _segment_entries(self, stream, *, technical):
        lines = (raw.decode("utf-8").removesuffix("\n").removesuffix("\r") for raw in stream)
        if technical:
            yield from self._technical_entries(lines)
            return

        for line in lines:
            if line.lstrip().startswith("{"):
                entry = self._legacy_operator_entry(line)
            else:
                entry = self._parse_entry(line)
            if entry["kind"] not in ("process", "alert"):
                raise ValueError("Неизвестный тип операторской записи")
            yield entry

    def _legacy_operator_entry(self, line):
        entry = json.loads(line, parse_constant=self._reject_json_constant)
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(field), str)
            for field in ("timestamp", "kind", "level", "source", "code", "text")
        ):
            raise ValueError("Некорректная структура операторской записи")
        self._level_number(entry["level"])
        entry["timestamp"] = self._validated_timestamp(entry["timestamp"])
        if not isinstance(entry.get("thread"), str):
            entry["thread"] = "-"
        return entry

    def _technical_entries(self, lines):
        legacy_entry = None
        continuation = []
        for line in lines:
            if line.startswith("\t"):
                if legacy_entry is None:
                    raise ValueError("Продолжение технической записи без заголовка")
                continuation.append(line[1:])
                continue

            if legacy_entry is not None:
                legacy_entry["text"] = "\n".join((legacy_entry["text"], *continuation))
                yield legacy_entry
                legacy_entry = None
                continuation.clear()

            # В старом формате между датой и временем была T.
            if line[10:11] == " ":
                entry = self._parse_entry(line)
                if entry["kind"] != "technical":
                    raise ValueError("Неизвестный тип технической записи")
                yield entry
            else:
                legacy_entry = self._legacy_technical_header(line)

        if legacy_entry is not None:
            legacy_entry["text"] = "\n".join((legacy_entry["text"], *continuation))
            yield legacy_entry

    def _legacy_technical_header(self, line):
        stamp, level, thread, source, text = line.split("\t", 4)
        logger_name = json.loads(source)
        thread_name = json.loads(thread)
        if not isinstance(logger_name, str) or not isinstance(thread_name, str):
            raise ValueError("Некорректное имя потока или логгера")
        self._level_number(level)
        return {
            "timestamp": self._validated_timestamp(stamp), "kind": "technical",
            "level": level, "source": logger_name, "thread": thread_name, "code": "", "text": text,
        }

    def create_archive(self, *, with_status=False):
        """Снимает копию обеих веток под общим замком и сжимает её после освобождения."""
        with self._handler.lock:
            timestamp = datetime.now()
            snapshot = tuple(self._snapshot(path) for path in (self.log_path, self.operator_log_path))

        # AZRP: проверяем снятые сегменты вне замка записи.
        branches = {}
        incomplete = False
        for name, (segments, snapshot_incomplete) in zip(("robopro.log", "operator.log"), snapshot):
            technical = name == "robopro.log"
            valid = []
            for segment in segments:
                try:
                    for _ in self._segment_entries(BytesIO(segment), technical=technical):
                        pass
                except (ValueError, RecursionError):
                    incomplete = True
                    break
                valid.append(segment)
            if valid:
                branches[name] = valid
            incomplete |= snapshot_incomplete

        if not branches:
            raise ValueError("Нет доступных корректных журналов для сохранения.")

        target = self.archive_dir / f"manual_save_{timestamp:%Y-%m-%d_%H-%M-%S}.zip"
        with NamedTemporaryFile(dir=self.archive_dir, suffix=".tmp", delete=False) as temporary:
            temporary_path = Path(temporary.name)
        try:
            with ZipFile(temporary_path, "w", compression=ZIP_DEFLATED) as archive:
                # AZRP: вместо всех снятых файлов используем проверенную цепочку.
                # for name, segments in zip(("robopro.log", "operator.log"), snapshot):
                for name, segments in branches.items():
                    technical = name == "robopro.log"
                    with archive.open(name, "w") as output:
                        # for segment in segments:
                        # AZRP: вместо побайтового копирования приводим оба старых
                        # формата к общему _format_entry() после проверки сегментов.
                        # for segment in reversed(segments):
                        #     if segment:
                        #         output.write(segment)
                        #         if not segment.endswith(b"\n"):
                        #             output.write(b"\n")
                        for segment in reversed(segments):
                            for entry in self._segment_entries(BytesIO(segment), technical=technical):
                                output.write((self._format_entry(entry) + "\n").encode("utf-8"))

            with self._handler.lock:
                if target.exists():
                    raise FileExistsError(f"Архив с таким именем уже существует: {target.name}")
                temporary_path.replace(target)
        finally:
            temporary_path.unlink(missing_ok=True)
        # AZRP: GUI дополнительно запрашивает признак неполной истории.
        # return target
        return (target, incomplete) if with_status else target

    # AZRP: _snapshot() начинает с актуального файла и сохраняет границу
    # отсутствующего или недоступного сегмента для проверки непрерывности в create_archive().
    # def _snapshot(self, path):
    #     segments = []
    #     for segment in reversed(tuple(self._segments(path))):
    #         try:
    #             segments.append(segment.read_bytes())
    #         except FileNotFoundError:
    #             continue
    #     return segments

    def _snapshot(self, path):
        segments = []
        remaining = self._segments(path)
        for segment in remaining:
            try:
                segments.append(segment.read_bytes())
            except FileNotFoundError:
                # Отсутствие хвоста при обычной ротации штатно. Если за пропуском
                # остались более старые файлы, архив содержит лишь часть истории.
                try:
                    return segments, any(older.exists() for older in remaining)
                except OSError:
                    return segments, True
            except OSError:
                return segments, True
        return segments, False
