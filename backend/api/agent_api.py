from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from backend.services import research_agent_service


router = APIRouter(prefix="/api/agent", tags=["agent"])


class AgentMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    plan_mode: bool = False


class AgentConfirmRequest(BaseModel):
    approved: bool


class AgentDocumentRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    content_base64: str = Field(min_length=1)


@router.get("/sessions")
def list_sessions(limit: int = 30) -> dict:
    return {"items": research_agent_service.list_sessions(limit)}


@router.post("/sessions")
def create_session(payload: AgentMessageRequest) -> dict:
    return research_agent_service.create_session(payload.message, payload.plan_mode)


@router.get("/sessions/{session_id}")
def get_session(session_id: str, after: int = -1) -> dict:
    return research_agent_service.get_session(session_id, after)


@router.post("/sessions/{session_id}/messages")
def send_message(session_id: str, payload: AgentMessageRequest) -> dict:
    return research_agent_service.send_message(session_id, payload.message, payload.plan_mode)


@router.post("/sessions/{session_id}/confirm")
def confirm(session_id: str, payload: AgentConfirmRequest) -> dict:
    return research_agent_service.confirm(session_id, payload.approved)


@router.get("/documents")
def list_documents() -> dict:
    return research_agent_service.list_documents()


@router.post("/documents")
def upload_document(payload: AgentDocumentRequest) -> dict:
    return research_agent_service.save_document(payload.filename, payload.content_base64)


@router.delete("/sessions/{session_id}")
def delete_session(session_id: str) -> dict:
    return research_agent_service.delete_session(session_id)


@router.post("/sessions/{session_id}/stop")
def stop(session_id: str) -> dict:
    return research_agent_service.stop(session_id)
