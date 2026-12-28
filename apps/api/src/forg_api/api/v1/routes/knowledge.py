from fastapi import APIRouter

from forg_api.core.config import get_settings
from forg_api.knowledge.pinecone import PineconeKnowledge, PineconeStatus

router = APIRouter()


def _knowledge() -> PineconeKnowledge:
    return PineconeKnowledge(get_settings())


@router.get("/knowledge/connection-status", response_model=PineconeStatus)
async def connection_status() -> PineconeStatus:
    """Report optional Pinecone connectivity without exposing credentials or errors."""
    return _knowledge().status()


@router.get("/knowledge/index-status", response_model=PineconeStatus)
async def index_status() -> PineconeStatus:
    """Report configured index presence and schema compatibility."""
    return _knowledge().status()
