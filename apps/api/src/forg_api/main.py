from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from forg_api.api.v1.router import api_router
from forg_api.core.config import get_settings
from forg_api.storage.database import Database

settings = get_settings()
database = Database(settings.database_path)

app = FastAPI(
    title="FORG API",
    description="Service foundation for the FORG engineering workspace.",
    version="0.1.0",
)


@app.on_event("startup")
def initialize_database() -> None:
    database.initialize()


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.include_router(api_router, prefix="/api/v1")
