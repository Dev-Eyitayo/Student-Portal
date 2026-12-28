"""Centralized structured logging with request-ID correlation, PII redaction, and safe file rotation."""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import re
import sys
import threading
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from app.core.config import get_settings

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
_CURRENT_ROLE: str = "api"

_LOGGING_LOCK = threading.Lock()
_QUEUE_LISTENER: QueueListener | None = None
_ACTIVE_REAL_HANDLERS: list[logging.Handler] = []

_SENSITIVE_FIELDS = (
    "authorization",
    "password",
    "current_password",
    "new_password",
    "secret",
    "secret_key",
    "mfa_secret",
    "totp_secret",
    "otp",
    "token",
    "reset_token",
    "verification_token",
    "invitation_token",
    "verify_token",
    "access_token",
    "refresh_token",
    "api_key",
    "mail_api_key",
    "aws_secret_access_key",
    "cloudinary_api_secret",
    "magic_link",
)

_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic|Token)\s+[A-Za-z0-9\-._~+/]+=*")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_QUERY_TOKEN_RE = re.compile(
    r"(?i)([?&](?:token|reset_token|verify_token|invitation_token|access_token)=)[^&\s\"']+"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:" + "|".join(_SENSITIVE_FIELDS) + r")\b\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_JSON_SECRET_RE = re.compile(r'(?i)("(?:' + "|".join(_SENSITIVE_FIELDS) + r')"\s*:\s*)"[^"]*"')

_STANDARD_RECORD_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "request_id",
        "role",
        "message",
    }
)


def redact_text(text: str) -> str:
    """Scrub tokens, authorization headers, and secret key-value pairs from log text."""
    if not text:
        return text
    text = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    text = _JWT_RE.sub("[REDACTED_JWT]", text)
    text = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", text)
    text = _JSON_SECRET_RE.sub(r'\1"[REDACTED]"', text)
    text = _KV_SECRET_RE.sub(r"\1[REDACTED]", text)
    return text


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(s in lowered for s in _SENSITIVE_FIELDS)


def _redact_value(value: Any, _depth: int = 0) -> Any:
    if _depth > 6:
        return "[REDACTED_DEPTH]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            k: (
                "[REDACTED]"
                if isinstance(k, str) and _is_sensitive_key(k)
                else _redact_value(v, _depth + 1)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item, _depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, _depth + 1) for item in value)
    return value


class RequestIdFilter(logging.Filter):
    """Attach the active request_id ContextVar and process role to every LogRecord."""

    def __init__(self, role: str | None = None) -> None:
        super().__init__()
        self._role = role

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = request_id_var.get()
        if not hasattr(record, "role"):
            record.role = self._role or _CURRENT_ROLE
        return True


class RedactingFilter(logging.Filter):
    """Redact secrets and sensitive tokens from log messages and extra fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        redacted = redact_text(rendered)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()

        if record.exc_text:
            record.exc_text = redact_text(record.exc_text)

        for key in list(record.__dict__.keys()):
            if key in _STANDARD_RECORD_ATTRS:
                continue
            val = record.__dict__[key]
            if _is_sensitive_key(key):
                record.__dict__[key] = "[REDACTED]"
            else:
                record.__dict__[key] = _redact_value(val)
        return True


class JsonFormatter(logging.Formatter):
    """Single-line UTC JSON formatter for production and log aggregation."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "role": getattr(record, "role", _CURRENT_ROLE),
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "pid": record.process,
            "message": record.getMessage(),
        }
        for key, val in record.__dict__.items():
            if key not in _STANDARD_RECORD_ATTRS and not key.startswith("_"):
                payload[key] = val
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        elif record.exc_text:
            payload["exception"] = redact_text(record.exc_text)
        return json.dumps(payload, default=str, ensure_ascii=False)


class PlainFormatter(logging.Formatter):
    """Readable single-line formatter for local development with CRLF injection escaping."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s | %(levelname)-8s | %(role)s | %(request_id)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    def format(self, record: logging.LogRecord) -> str:
        orig_msg = record.msg
        orig_args = record.args
        orig_req_id = getattr(record, "request_id", "-")
        orig_role = getattr(record, "role", _CURRENT_ROLE)
        try:
            rendered = record.getMessage()
            safe_msg = rendered.replace("\r", "\\r").replace("\n", "\\n")
            record.msg = safe_msg
            record.args = ()
            record.request_id = str(orig_req_id).replace("\r", "").replace("\n", "")
            record.role = str(orig_role).replace("\r", "").replace("\n", "")
            formatted = super().format(record)
            return redact_text(formatted)
        finally:
            record.msg = orig_msg
            record.args = orig_args
            record.request_id = orig_req_id
            record.role = orig_role


class SecureRotatingFileHandler(RotatingFileHandler):
    """Process-safe RotatingFileHandler with atomic 0o640 permissions and flock rollover."""

    def _open(self):  # type: ignore[override]
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
        fd = os.open(self.baseFilename, flags, 0o640)
        try:
            os.fchmod(fd, 0o640)
        except OSError:
            pass
        return os.fdopen(fd, self.mode, encoding=self.encoding or "utf-8")

    def _reopen_if_rotated(self) -> None:
        if self.stream is None:
            return
        try:
            stream_ino = os.fstat(self.stream.fileno()).st_ino
            disk_ino = os.stat(self.baseFilename).st_ino
            if stream_ino != disk_ino:
                self.stream.close()
                self.stream = self._open()
        except FileNotFoundError:
            self.stream.close()
            self.stream = self._open()
        except OSError:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        self._reopen_if_rotated()
        super().emit(record)

    def doRollover(self) -> None:
        if fcntl is None:
            super().doRollover()
            return
        lock_path = f"{self.baseFilename}.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o640)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Re-check size under lock in case another process/container already rotated
            try:
                if (
                    self.maxBytes > 0
                    and os.path.exists(self.baseFilename)
                    and os.path.getsize(self.baseFilename) < self.maxBytes
                ):
                    if self.stream is not None:
                        self.stream.close()
                    self.stream = self._open()
                    return
            except OSError:
                pass
            super().doRollover()
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


class SafeQueueHandler(QueueHandler):
    """QueueHandler that preserves structured exc_text and drops cleanly on queue.Full."""

    _exc_formatter = logging.Formatter()

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        record.msg = redact_text(msg)
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = redact_text(self._exc_formatter.formatException(record.exc_info))
        record.exc_info = None
        return record

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            # Drop excess log records rather than blocking async workers or spamming stderr
            pass


def _build_formatter(log_format: str) -> logging.Formatter:
    return JsonFormatter() if log_format == "json" else PlainFormatter()


def _configure_sub_loggers(sql_echo: bool) -> None:
    logging.getLogger("uvicorn").setLevel(logging.INFO)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO if sql_echo else logging.WARNING)
    for noisy in ("httpx", "httpcore", "passlib", "multipart", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _close_handlers(handlers: list[logging.Handler]) -> None:
    for h in handlers:
        try:
            h.flush()
        except Exception:
            pass
        try:
            h.close()
        except Exception:
            pass


def _build_console_handler(level: int, formatter: logging.Formatter) -> logging.Handler:
    req_filter = RequestIdFilter()
    redact_filter = RedactingFilter()
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)
    console_handler.addFilter(req_filter)
    console_handler.addFilter(redact_filter)
    return console_handler


def shutdown_logging() -> None:
    """Stop the active QueueListener, close handlers, and leave a safe console fallback."""
    global _QUEUE_LISTENER, _ACTIVE_REAL_HANDLERS
    with _LOGGING_LOCK:
        if _QUEUE_LISTENER is not None:
            try:
                _QUEUE_LISTENER.stop()
            except Exception:
                pass
            _QUEUE_LISTENER = None

        if _ACTIVE_REAL_HANDLERS:
            _close_handlers(_ACTIVE_REAL_HANDLERS)
            _ACTIVE_REAL_HANDLERS = []

        root = logging.getLogger()
        for h in list(root.handlers):
            if isinstance(h, QueueHandler):
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass

        if not root.handlers:
            fallback = _build_console_handler(root.level or logging.INFO, PlainFormatter())
            root.addHandler(fallback)


def _reset_logging_after_fork() -> None:
    """Reset inherited QueueListener/file descriptors in forked child processes."""
    global _QUEUE_LISTENER, _ACTIVE_REAL_HANDLERS
    _QUEUE_LISTENER = None
    _close_handlers(_ACTIVE_REAL_HANDLERS)
    _ACTIVE_REAL_HANDLERS = []
    root = logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h, QueueHandler):
            root.removeHandler(h)
    if not root.handlers:
        root.addHandler(_build_console_handler(root.level or logging.INFO, PlainFormatter()))


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_logging_after_fork)


def is_queue_listener_active() -> bool:
    return _QUEUE_LISTENER is not None


def configure_logging(
    *,
    role: str = "api",
    log_dir: str | Path | None = None,
    log_file_name: str | None = None,
    enable_file_logging: bool | None = None,
    log_level: str | None = None,
    log_format: str | None = None,
    max_bytes: int | None = None,
    backup_count: int | None = None,
) -> Path | None:
    """Configure root logging with QueueHandler/QueueListener, correlation, and redaction.

    Returns the active log file Path when file logging is enabled, otherwise None.
    """
    global _QUEUE_LISTENER, _ACTIVE_REAL_HANDLERS, _CURRENT_ROLE
    settings = get_settings()

    safe_role = re.sub(r"[^a-zA-Z0-9_-]", "", role) or "app"
    _CURRENT_ROLE = safe_role

    level_name = (log_level or settings.LOG_LEVEL).upper()
    level = getattr(logging, level_name, logging.INFO)
    fmt_name = log_format or settings.LOG_FORMAT or "plain"
    formatter = _build_formatter(fmt_name)

    is_testing = settings.ENVIRONMENT in ("testing", "test") or os.getenv("TESTING") == "1"
    use_file = (
        enable_file_logging
        if enable_file_logging is not None
        else (settings.LOG_TO_FILE and not is_testing)
    )

    with _LOGGING_LOCK:
        if _QUEUE_LISTENER is not None:
            try:
                _QUEUE_LISTENER.stop()
            except Exception:
                pass
            _QUEUE_LISTENER = None

        if _ACTIVE_REAL_HANDLERS:
            _close_handlers(_ACTIVE_REAL_HANDLERS)
            _ACTIVE_REAL_HANDLERS = []

        root = logging.getLogger()
        root.setLevel(level)

        # Preserve pytest LogCaptureHandler in test runs
        preserved_handlers = [h for h in root.handlers if type(h).__name__ == "LogCaptureHandler"]
        for h in list(root.handlers):
            if h not in preserved_handlers:
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass

        req_filter = RequestIdFilter(role=safe_role)
        redact_filter = RedactingFilter()

        console_handler = _build_console_handler(level, formatter)
        real_handlers: list[logging.Handler] = [console_handler]
        active_log_path: Path | None = None

        if use_file:
            target_dir = Path(log_dir or settings.LOG_DIR).resolve()
            file_name = (log_file_name or settings.LOG_FILE_NAME).strip()
            candidate_path = target_dir / file_name
            try:
                target_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
                file_handler = SecureRotatingFileHandler(
                    candidate_path,
                    maxBytes=max_bytes if max_bytes is not None else settings.LOG_MAX_BYTES,
                    backupCount=(
                        backup_count if backup_count is not None else settings.LOG_BACKUP_COUNT
                    ),
                    encoding="utf-8",
                )
                file_handler.setLevel(level)
                file_handler.setFormatter(formatter)
                file_handler.addFilter(req_filter)
                file_handler.addFilter(redact_filter)
                real_handlers.append(file_handler)
                active_log_path = candidate_path
            except OSError as exc:
                console_handler.handle(
                    logging.LogRecord(
                        name=__name__,
                        level=logging.WARNING,
                        pathname=__file__,
                        lineno=0,
                        msg=f"File logging disabled (cannot open {candidate_path}): {exc}",
                        args=(),
                        exc_info=None,
                    )
                )

        if is_testing and not use_file:
            # Keep synchronous handlers under pytest so caplog sees records immediately
            for h in real_handlers:
                root.addHandler(h)
        else:
            log_queue: queue.Queue[logging.LogRecord] = queue.Queue(maxsize=10_000)
            q_handler = SafeQueueHandler(log_queue)
            q_handler.setLevel(level)
            q_handler.addFilter(req_filter)
            q_handler.addFilter(redact_filter)
            root.addHandler(q_handler)

            _ACTIVE_REAL_HANDLERS = real_handlers
            _QUEUE_LISTENER = QueueListener(log_queue, *real_handlers, respect_handler_level=True)
            _QUEUE_LISTENER.start()

        _configure_sub_loggers(settings.SQL_ECHO)
        return active_log_path


atexit.register(shutdown_logging)
