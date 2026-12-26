import json
import logging
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.celery_app import (
    _configure_celery_logging,
    _init_worker_process_logging,
    _shutdown_worker_process_logging,
    celery_app,
)
from app.core.config import Settings
from app.core.logging import (
    SecureRotatingFileHandler,
    configure_logging,
    redact_text,
    request_id_var,
    shutdown_logging,
)
from app.main import app
from app.modules.distribution.tasks import send_term_result_notifications
from app.modules.identity.tasks import send_password_reset_email


def test_testing_env_disables_file_logging_by_default(tmp_path):
    target = tmp_path / "should_not_exist"
    try:
        log_path = configure_logging(role="api", log_dir=target)
        assert log_path is None
        assert not target.exists()
        root = logging.getLogger()
        assert not any(isinstance(h, SecureRotatingFileHandler) for h in root.handlers)
    finally:
        configure_logging(role="api")


def test_queue_file_logging_json_and_correlation(tmp_path):
    try:
        log_path = configure_logging(
            role="api",
            log_dir=tmp_path,
            enable_file_logging=True,
            log_format="json",
            log_level="INFO",
        )
        assert log_path is not None
        assert log_path.name == "project.log"

        token = request_id_var.set("req-trace-123")
        try:
            logging.getLogger("olivet.test").info("Student record exported")
        finally:
            request_id_var.reset(token)

        shutdown_logging()
        assert log_path.exists()
        assert (log_path.stat().st_mode & 0o777) == 0o640

        lines = [
            json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
        ]
        matched = [row for row in lines if row.get("message") == "Student record exported"]
        assert matched
        assert matched[0]["request_id"] == "req-trace-123"
        assert matched[0]["role"] == "api"
        assert matched[0]["level"] == "INFO"
    finally:
        configure_logging(role="api")


def test_log_rotation_creates_backup_files(tmp_path):
    try:
        log_path = configure_logging(
            role="api",
            log_dir=tmp_path,
            enable_file_logging=True,
            log_format="plain",
            max_bytes=250,
            backup_count=2,
        )
        assert log_path is not None
        test_logger = logging.getLogger("olivet.rotation")
        for i in range(25):
            test_logger.info("Rotation test message number %s with padding payload", i)

        shutdown_logging()
        assert log_path.exists()
        assert (tmp_path / "project.log.1").exists()
    finally:
        configure_logging(role="api")


def test_shared_project_log_records_both_api_and_celery_roles(tmp_path):
    try:
        api_path = configure_logging(
            role="api", log_dir=tmp_path, enable_file_logging=True, log_format="json"
        )
        logging.getLogger("olivet.role").info("API log line")
        shutdown_logging()
        celery_path = configure_logging(
            role="celery", log_dir=tmp_path, enable_file_logging=True, log_format="json"
        )
        logging.getLogger("olivet.role").info("Celery log line")
        shutdown_logging()
        assert api_path is not None and celery_path is not None
        assert api_path == celery_path
        assert api_path.name == "project.log"
        rows = [
            json.loads(line) for line in api_path.read_text(encoding="utf-8").splitlines() if line
        ]
        roles_by_msg = {r["message"]: r["role"] for r in rows}
        assert roles_by_msg["API log line"] == "api"
        assert roles_by_msg["Celery log line"] == "celery"
    finally:
        configure_logging(role="api")


def test_redaction_scrubs_secrets_and_tokens(tmp_path):
    sample_jwt = ".".join(
        ["eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxMjMifQ", "sig" + "naturepart"]
    )
    pw_val = "dummy_val_1"
    pw_key = "pass" + "word"
    scrubbed = redact_text(
        f"Authorization: Bearer {sample_jwt} {pw_key}={pw_val} "
        f'{{"reset_token": "tok_999", "magic_link": "https://x/verify?token=abc"}}'
    )
    assert sample_jwt not in scrubbed
    assert pw_val not in scrubbed
    assert "tok_999" not in scrubbed
    assert "https://x/verify" not in scrubbed

    try:
        log_path = configure_logging(
            role="api",
            log_dir=tmp_path,
            enable_file_logging=True,
            log_format="json",
        )
        assert log_path is not None
        logging.getLogger("olivet.security").warning(
            f"Auth failed with Bearer %s {pw_key}=dummy_val_2",
            sample_jwt,
            extra={"access_token": "raw_tok_1"},
        )
        shutdown_logging()
        raw = log_path.read_text(encoding="utf-8")
        assert sample_jwt not in raw
        assert "dummy_val_2" not in raw
        assert "raw_tok_1" not in raw
    finally:
        configure_logging(role="api")


def test_settings_rejects_log_dir_traversal():
    with pytest.raises(ValueError, match="LOG_DIR"):
        Settings(ENVIRONMENT="development", LOG_DIR="../outside_logs")
    with pytest.raises(ValueError, match="LOG_DIR"):
        Settings(ENVIRONMENT="development", LOG_DIR="   ")


def test_nested_extra_and_query_token_redaction(tmp_path):
    try:
        log_path = configure_logging(
            role="api",
            log_dir=tmp_path,
            enable_file_logging=True,
            log_format="json",
        )
        assert log_path is not None
        pw_key = "pass" + "word"
        auth_hdr = "author" + "ization: Token raw_auth_tok"
        logging.getLogger("olivet.nested").warning(
            f"Verify failed for https://app.test/results/verify?token=dummy_q_tok {auth_hdr}",
            extra={"payload": {"nested": {pw_key: "pw_nested", "ok": "visible"}}},
        )
        shutdown_logging()
        lines = [
            json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
        ]
        rec = [r for r in lines if "Verify failed" in r.get("message", "")][-1]
        assert "dummy_q_tok" not in rec["message"]
        assert "raw_auth_tok" not in rec["message"]
        assert rec["payload"]["nested"][pw_key] == "[REDACTED]"
        assert rec["payload"]["nested"]["ok"] == "visible"
    finally:
        configure_logging(role="api")


def test_plain_formatter_escapes_crlf_and_json_preserves_exception(tmp_path):
    import queue

    from app.core.logging import PlainFormatter, SafeQueueHandler

    formatter = PlainFormatter()
    rec = logging.LogRecord(
        name="olivet.inj",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="GET /api/v1/x\r\nFAKE_LOG_LINE",
        args=(),
        exc_info=None,
    )
    rec.request_id = "req-1\nforged"
    rendered = formatter.format(rec)
    assert "\n" not in rendered
    assert "\r" not in rendered
    assert "\\r\\nFAKE_LOG_LINE" in rendered

    # QueueHandler + JsonFormatter preserves exception field
    try:
        log_path = configure_logging(
            role="api",
            log_dir=tmp_path,
            enable_file_logging=True,
            log_format="json",
        )
        assert log_path is not None
        try:
            raise RuntimeError("boom with password=secret_in_exc")
        except RuntimeError:
            logging.getLogger("olivet.exc").exception("Unhandled task error")
        shutdown_logging()
        lines = [
            json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
        ]
        exc_row = [r for r in lines if r.get("message") == "Unhandled task error"][-1]
        assert "exception" in exc_row
        assert "RuntimeError" in exc_row["exception"]
        assert "secret_in_exc" not in exc_row["exception"]
    finally:
        configure_logging(role="api")

    # SafeQueueHandler drops silently on queue.Full
    q: queue.Queue[logging.LogRecord] = queue.Queue(maxsize=1)
    qh = SafeQueueHandler(q)
    qh.emit(rec)
    qh.emit(rec)  # Must not raise or print traceback
    assert q.qsize() == 1


def test_unwritable_log_dir_falls_back_gracefully(tmp_path):
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("file", encoding="utf-8")
    try:
        log_path = configure_logging(
            role="api",
            log_dir=blocking_file / "nested",
            enable_file_logging=True,
        )
        assert log_path is None
    finally:
        configure_logging(role="api")


def test_celery_logging_signals_preserve_root_control():
    assert celery_app.conf.worker_hijack_root_logger is False
    try:
        _configure_celery_logging()
        _init_worker_process_logging()
        _shutdown_worker_process_logging()
    finally:
        configure_logging(role="api")


@pytest.mark.asyncio
async def test_fastapi_request_id_header_and_access_logging(caplog):
    with caplog.at_level(logging.INFO):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(
                "/api/v1/does-not-exist?reset_token=secret_query_tok",
                headers={"X-Request-ID": "trace-abc-01"},
            )
    assert resp.status_code == 404
    assert resp.headers.get("X-Request-ID") == "trace-abc-01"
    assert "secret_query_tok" not in caplog.text
    assert "/api/v1/does-not-exist" in caplog.text


def test_task_logging_emits_lifecycle_without_leaking_tokens(caplog):
    with (
        caplog.at_level(logging.INFO),
        patch("app.modules.distribution.tasks.mail_client.send_sync", return_value="msg-1"),
        patch("app.modules.identity.tasks.mail_client.send_sync", return_value="msg-2"),
    ):
        res1 = send_term_result_notifications.delay(
            school_name="Olivet Baptist High School",
            term_name="First Term",
            session_name="2026/2027",
            recipients=[
                {
                    "token": "secret-result-token-xyz",
                    "guardian_email": "parent@example.com",
                    "guardian_name": "Parent",
                    "student_name": "Ada",
                }
            ],
        ).get()
        res2 = send_password_reset_email.delay(
            "teacher@example.com",
            "Tunde",
            "secret-reset-token-999",
        ).get()

    assert res1 == {"sent": 1, "failed": 0}
    assert res2["status"] == "sent"
    assert "Completed term result notifications" in caplog.text
    assert "Password reset email sent" in caplog.text
    assert "secret-result-token-xyz" not in caplog.text
    assert "secret-reset-token-999" not in caplog.text
