"""M6 local knowledge base and vector search endpoints."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from assistant.services.knowledge import KnowledgeBase, KnowledgeError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KnowledgeDocumentCreate(StrictModel):
    source: str = Field(min_length=1, max_length=1000)
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=2_000_000)
    content_type: str = Field(default="text/plain", max_length=120)
    metadata: dict[str, Any] = Field(default_factory=dict, max_length=32)


class KnowledgeSearch(StrictModel):
    query: str = Field(min_length=1, max_length=4000)
    limit: int = Field(default=5, ge=1, le=20)
    min_score: float = Field(default=0.05, ge=0, le=1)


def build_router(require_token) -> APIRouter:
    router = APIRouter(prefix="/v1/knowledge", tags=["knowledge"], dependencies=[Depends(require_token)])

    @router.get("/documents")
    async def list_documents(request: Request, limit: int = Query(default=100, ge=1, le=500),
                             offset: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
        return await asyncio.to_thread(request.app.state.knowledge_base.list_documents, limit=limit, offset=offset)

    @router.post("/documents", status_code=201)
    async def ingest_document(payload: KnowledgeDocumentCreate, request: Request,
                              key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict[str, Any]:
        body = payload.model_dump()
        def operation():
            return request.app.state.knowledge_base.ingest_text(**body), 201
        try:
            response, _, _ = await asyncio.to_thread(request.app.state.idempotency.execute,
                key, "POST:/v1/knowledge/documents", body, operation)
            return response
        except KnowledgeError as exc:
            raise HTTPException(422, {"code": "invalid_knowledge_document", "message": str(exc)}) from exc

    @router.post("/search")
    async def search(payload: KnowledgeSearch, request: Request) -> dict[str, Any]:
        try:
            matches = await asyncio.to_thread(request.app.state.knowledge_base.search, payload.query,
                                              limit=payload.limit, min_score=payload.min_score)
            return {"query": payload.query, "matches": matches}
        except KnowledgeError as exc:
            raise HTTPException(422, {"code": "invalid_search", "message": str(exc)}) from exc

    @router.get("/stats")
    async def stats(request: Request) -> dict[str, int]:
        return await asyncio.to_thread(request.app.state.knowledge_base.stats)

    @router.delete("/documents/{document_id}", status_code=204)
    async def delete_document(document_id: str, request: Request) -> None:
        deleted = await asyncio.to_thread(request.app.state.knowledge_base.delete_document, document_id)
        if not deleted:
            raise HTTPException(404, "Knowledge document not found")

    return router
