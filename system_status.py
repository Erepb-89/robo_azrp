"""Независимые пользовательские статусы AZRP."""

from threading import Lock


_CATALOG = {
    "E-001": {
        "type": "error",
        "priority": "critical",
        "title": "Внутренняя ошибка устройства",
        "recommendation": "Обратитесь к Егору",
        "requires_acknowledgement": True,
    },
    "W-001": {
        "type": "warning",
        "priority": "warning",
        "title": "Не работает LED-подсветка",
        "recommendation": None,
        "requires_acknowledgement": False,
    },
}
_ERROR_PRIORITY = {"critical": 100}


def _catalog_entry(code, expected_type):
    if not isinstance(code, str):
        raise TypeError("Код события должен быть строкой")
    code = str.__str__(code)
    try:
        entry = _CATALOG[code]
    except KeyError:
        raise KeyError(f"Неизвестный код события: {code}") from None
    if entry["type"] != expected_type:
        raise ValueError(f"Код {code} не относится к типу {expected_type}")
    return code, entry


class SystemStatusManager:
    """Хранит текущий статус, одну активную ошибку и предупреждения."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._normal_status = "Ожидание"
        self._active_error = None
        self._active_warnings = {}
        self._acknowledged = False

    def set_normal_status(self, status: str) -> None:
        """Сохраняет текст обычного статуса."""
        if not isinstance(status, str):
            raise TypeError("Обычный статус должен быть строкой")
        # Храним базовый str, включая случаи передачи наследников str.
        text = str.__str__(status)
        with self._lock:
            self._normal_status = text

    def activate_error(self, code: str) -> bool:
        """Возвращает True, если ошибка заняла активный статус."""
        code, error = _catalog_entry(code, "error")
        with self._lock:
            if self._active_error is not None:
                current = _CATALOG[self._active_error]
                if _ERROR_PRIORITY[error["priority"]] <= _ERROR_PRIORITY[current["priority"]]:
                    return False
            self._active_error = code
            self._acknowledged = False
            return True

    def register_warning(self, code: str) -> bool:
        """Возвращает True только при первой регистрации кода."""
        code, _ = _catalog_entry(code, "warning")
        with self._lock:
            if code in self._active_warnings:
                return False
            self._active_warnings[code] = None
            return True

    def acknowledge(self) -> None:
        """Отмечает ознакомление с активной ошибкой."""
        with self._lock:
            if self._active_error is not None:
                self._acknowledged = True

    @staticmethod
    def get_catalog() -> dict:
        """Возвращает независимую копию каталога, индексированную по коду."""
        return {code: entry.copy() for code, entry in _CATALOG.items()}

    def get_snapshot(self) -> dict:
        """Возвращает независимый снимок для чтения и отображения."""
        with self._lock:
            code = self._active_error
            error = {"code": code, **_CATALOG[code]} if code is not None else None
            return {
                "normal_status": self._normal_status,
                "display_status": error["title"] if error is not None else self._normal_status,
                "active_error": error,
                "active_warnings": [
                    {"code": code, **_CATALOG[code]} for code in self._active_warnings
                ],
                "acknowledged": self._acknowledged,
            }
