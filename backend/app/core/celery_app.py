from celery import Celery
from kombu import Exchange, Queue

from .config import settings

celery_app = Celery(
    "finance_platform",
    # RabbitMQ as the task queue: durable delivery and ack semantics matter
    # for the month-end close chain (a dropped step shouldn't be silent).
    # Redis stays as the result backend — cheap to poll for task status and
    # already running for the pub/sub relay/rate limiter.
    broker=settings.RABBITMQ_URL,
    backend=settings.REDIS_URL,
)

# Application-level retry/DLQ (bounded retries with backoff, then a DB row
# in dead_letter_tasks — see app/workers/tasks.py) is what's actually
# inspectable/requeueable via the API. This queue-level dead-letter-exchange
# wiring is the RabbitMQ-side backstop for the case the application-level
# path can't cover: a message RabbitMQ itself drops (TTL expiry, queue
# overflow) rather than one the task body explicitly fails on. Messages
# dead-lettered this way land in "finance.dead_letter", inspectable via the
# RabbitMQ management UI (see docker-compose.yml's rabbitmq service).
default_exchange = Exchange("finance", type="direct")
dead_letter_exchange = Exchange("finance.dlx", type="direct")

celery_app.conf.task_queues = (
    Queue(
        "close_workflow",
        default_exchange,
        routing_key="close_workflow",
        queue_arguments={
            "x-dead-letter-exchange": dead_letter_exchange.name,
            "x-dead-letter-routing-key": "dead_letter",
        },
    ),
    Queue(
        "webhook_events",
        default_exchange,
        routing_key="webhook_events",
        queue_arguments={
            "x-dead-letter-exchange": dead_letter_exchange.name,
            "x-dead-letter-routing-key": "dead_letter",
        },
    ),
    Queue("dead_letter", dead_letter_exchange, routing_key="dead_letter"),
)
celery_app.conf.task_default_queue = "close_workflow"
celery_app.conf.task_routes = {
    "app.workers.tasks.run_company_close_task": {"queue": "close_workflow"},
    "app.workers.tasks.process_webhook_event_task": {"queue": "webhook_events"},
}

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    # Month-end close runs a chain of financial-agent calls per company; give
    # a single task room to run without a worker reaping it as "stuck".
    task_time_limit=15 * 60,
    task_soft_time_limit=10 * 60,
    # A worker killed mid-task (deploy, OOM) redelivers the message instead
    # of silently dropping it — paired with the bounded application-level
    # retry/DLQ above so redelivery can't loop forever.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
)

celery_app.autodiscover_tasks(["app.workers"])
