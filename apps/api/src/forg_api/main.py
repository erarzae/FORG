import asyncio

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from forg_api.api.v1.router import api_router
from forg_api.core.config import get_settings
from forg_api.core.http import RequestGuard
from forg_api.execution.recovery import ExecutionRecovery
from forg_api.storage import backup
from forg_api.storage.database import Database, connection_scope

settings = get_settings()
database = Database(settings.database_path)

# Outside of development, nothing describes the API to visitors.
_documented = settings.environment != "production"

app = FastAPI(
    docs_url="/docs" if _documented else None,
    redoc_url="/redoc" if _documented else None,
    openapi_url="/openapi.json" if _documented else None,
    title="FORG API",
    description="Service foundation for the FORG engineering workspace.",
    version="0.1.0",
)


@app.on_event("startup")
def initialize_database() -> None:
    database.initialize()


@app.on_event("startup")
async def start_recovery() -> None:
    app.state.recovery = asyncio.create_task(
        ExecutionRecovery(settings, database).run_forever()
    )
    app.state.backups = asyncio.create_task(backup.run_forever(settings))


@app.on_event("shutdown")
async def stop_recovery() -> None:
    app.state.recovery.cancel()
    app.state.backups.cancel()


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

# Added last, so it is the first to see a request.
app.add_middleware(
    RequestGuard, max_upload_bytes=settings.repository_upload_max_bytes
)

app.include_router(api_router, prefix="/api/v1")


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    """For the process supervisor: whether this process answers and can read its database.

    It needs no sign-in, and the web app does not pass it on.
    """
    with connection_scope(database) as connection:
        connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()
    return {"status": "ok"}
