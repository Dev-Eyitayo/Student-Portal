from celery import Celery
from celery.signals import setup_logging, worker_process_init, worker_process_shutdown

from app.core.config import get_settings
from app.core.logging import configure_logging, shutdown_logging

settings = get_settings()

broker_url = settings.REDIS_BROKER_URL or settings.REDIS_URL

celery_app = Celery(
    "olivet",
    broker=broker_url,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "app.modules.identity.tasks",
        "app.modules.students.tasks",
        "app.modules.distribution.tasks",
        "app.modules.timetable.tasks",
        "app.modules.academic_structure.tasks",
        "app.modules.finances.tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    task_track_started=True,
    task_always_eager=settings.CELERY_TASK_ALWAYS_EAGER,
    task_store_eager_result=settings.CELERY_TASK_ALWAYS_EAGER,
    worker_hijack_root_logger=False,
    task_default_queue="default",
    broker_transport_options={"visibility_timeout": 3600},
    task_routes={
        "app.modules.identity.tasks.process_staff_bulk_import": {"queue": "bulk_imports"},
        "app.modules.identity.tasks.send_staff_invitation_email": {"queue": "notifications"},
        "app.modules.identity.tasks.send_email_verification_email": {"queue": "notifications"},
        "app.modules.identity.tasks.send_password_reset_email": {"queue": "notifications"},
        "app.modules.identity.tasks.send_password_changed_alert_email": {"queue": "notifications"},
        "app.modules.distribution.tasks.send_term_result_notifications": {"queue": "notifications"},
        "app.modules.distribution.tasks.execute_result_email_schedule": {"queue": "notifications"},
        "app.modules.distribution.tasks.dispatch_due_result_email_schedules": {"queue": "default"},
        "app.modules.students.tasks.process_student_bulk_import": {"queue": "bulk_imports"},
        "app.modules.timetable.tasks.generate_timetable_task": {"queue": "default"},
        "app.modules.academic_structure.tasks.promote_class_group_task": {"queue": "default"},
        "app.modules.finances.tasks.dispatch_overdue_fee_penalties": {"queue": "default"},
        "app.modules.finances.tasks.apply_school_overdue_penalties": {"queue": "default"},
    },
    beat_schedule={
        "dispatch-due-result-email-schedules": {
            "task": "app.modules.distribution.tasks.dispatch_due_result_email_schedules",
            "schedule": 60.0,
        },
        "dispatch-overdue-fee-penalties": {
            "task": "app.modules.finances.tasks.dispatch_overdue_fee_penalties",
            "schedule": 86400.0,
        },
    },
)

_ssl_options = {"ssl_cert_reqs": settings.REDIS_SSL_CERT_REQS}
if broker_url.startswith("rediss://"):
    celery_app.conf.broker_use_ssl = _ssl_options
if settings.CELERY_RESULT_BACKEND and settings.CELERY_RESULT_BACKEND.startswith("rediss://"):
    celery_app.conf.redis_backend_use_ssl = _ssl_options


@setup_logging.connect
def _configure_celery_logging(**_kwargs) -> None:
    configure_logging(role="celery")


@worker_process_init.connect
def _init_worker_process_logging(**_kwargs) -> None:
    configure_logging(role="celery")


@worker_process_shutdown.connect
def _shutdown_worker_process_logging(**_kwargs) -> None:
    shutdown_logging()
