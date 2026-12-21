import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from kathayati import init_db
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from os_tms.core.config import settings
from os_tms.core.database import Base, engine
from os_tms.core.errors import (
    http_exception_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from os_tms.models import (  # noqa: F401 - register models with metadata
    Activity,
    AuditLog,
    SubTask,
    SubTaskUpdateRequest,
    Task,
    TaskBlockRequest,
    TaskCreationRequest,
    TaskUpdateRequest,
)
from os_tms.routers import activities, audit_logs, dashboard, sub_tasks, tasks


def _ensure_subtask_weightage_check() -> None:
    if engine.url.drivername.startswith("sqlite"):
        return
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE sub_tasks ADD CONSTRAINT IF NOT EXISTS "
                    "ck_subtask_weightage_range CHECK "
                    "(weightage_priority >= 0 AND weightage_priority <= 100)"
                )
            )
    except SQLAlchemyError:
        pass


def _initialize_database_with_retry() -> None:
    last_error: Exception | None = None
    for attempt in range(1, settings.db_init_max_retries + 1):
        try:
            Base.metadata.create_all(bind=engine)
            _ensure_subtask_weightage_check()
            return
        except OperationalError as exc:
            last_error = exc
            if attempt < settings.db_init_max_retries:
                print(
                    f"[startup-warning] TMS database init attempt {attempt}/"
                    f"{settings.db_init_max_retries} failed; retrying in "
                    f"{settings.db_init_retry_delay_seconds}s"
                )
                time.sleep(settings.db_init_retry_delay_seconds)

    raise RuntimeError(
        "TMS database initialization failed after retries. Check TMS_DATABASE_URL."
    ) from last_error


@asynccontextmanager
async def _lifespan(_application: FastAPI):
    if settings.app_env != "test":
        _initialize_database_with_retry()
        init_db()
    yield


def create_app() -> FastAPI:
    application = FastAPI(title="TMS Module", lifespan=_lifespan)

    allowed_origins = [
        origin.strip() for origin in settings.allowed_origins.split(",") if origin.strip()
    ]
    if not allowed_origins and settings.app_env != "production":
        allowed_origins = ["http://localhost:3000", "http://localhost:5173"]

    application.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID"],
    )

    @application.middleware("http")
    async def attach_request_id(request: Request, call_next):
        request_id = request.headers.get("x-request-id", str(uuid.uuid4()))
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["x-request-id"] = request_id
        return response

    application.add_exception_handler(StarletteHTTPException, http_exception_handler)
    application.add_exception_handler(RequestValidationError, validation_exception_handler)
    application.add_exception_handler(Exception, unhandled_exception_handler)

    @application.get("/tms/health", tags=["tms"])
    def health() -> dict[str, str]:
        return {"status": "ok", "module": "tms"}

    application.include_router(tasks.router, prefix="/tms")
    application.include_router(sub_tasks.router, prefix="/tms")
    application.include_router(activities.router, prefix="/tms")
    application.include_router(audit_logs.router, prefix="/tms")
    application.include_router(dashboard.router, prefix="/tms")

    return application


app = create_app()
