import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from authentication import authenticate, require_admin
from pydantic import BaseModel, Field

import skills
from skills.pack_store import delete_custom_skillpack, upsert_custom_skillpack
from skills.mobile_actions import PENDING_CALENDAR_PROMPT, supports_pending_calendar, validate_mobile_actions

app = FastAPI(title="MobileAgent Gateway")
logger = logging.getLogger("uvicorn.error")


@app.middleware("http")
async def authenticate_user(request: Request, call_next):
    if request.url.path != "/health":
        try:
            principal = await run_in_threadpool(authenticate, request.headers.get("authorization"))
            request.state.principal = principal
            if request.url.path.startswith("/v1/skills") and request.method in {"POST", "PUT", "DELETE"}:
                require_admin(principal)
        except HTTPException as error:
            return JSONResponse({"detail": error.detail}, status_code=error.status_code, headers=error.headers)
    return await call_next(request)


@app.get("/v1/auth/me")
async def current_user(request: Request) -> Dict[str, Any]:
    user = request.state.principal
    return {"user_id": user.user_id, "email": user.email, "name": user.name}



class CreateTaskRequest(BaseModel):
    client_task_id: Optional[str] = None
    instruction: str
    context: Dict[str, Any] = Field(default_factory=dict)
    capabilities: Dict[str, Any] = Field(default_factory=dict)


class TaskError(BaseModel):
    code: str
    message: str


class TaskResult(BaseModel):
    type: str = "json"
    text: str


class TaskResponse(BaseModel):
    task_id: str
    status: str
    stage: str
    progress: float
    result: Optional[TaskResult] = None
    error: Optional[TaskError] = None
    created_at: int
    updated_at: int


class SkillInfo(BaseModel):
    name: str
    source: str
    editable: bool
    routing_text: Optional[str] = None
    system_prompt: str
    user_prompt_template: Optional[str] = None


class UpsertSkillRequest(BaseModel):
    name: str
    system_prompt: str
    user_prompt_template: str
    routing_description: Optional[str] = None
    routing_examples: Optional[List[str]] = None


_tasks: Dict[str, Dict[str, Any]] = {}


def _now() -> int:
    return int(time.time())


def _structured_fallback(text: str) -> Dict[str, Any]:
    return {
        "version": 1,
        "summary": text,
        "todos": [],
        "answer": None,
        "actions": [],
    }


def _validate_structured(obj: Any) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError("not an object")
    v = obj.get("version")
    if v != 1:
        raise ValueError("unsupported version")

    if "actions" not in obj or not isinstance(obj["actions"], list):
        raise ValueError("actions must be list")

    if "todos" in obj and obj["todos"] is not None and not isinstance(obj["todos"], list):
        raise ValueError("todos must be list")

    return obj


async def _ollama_generate(messages: List[Dict[str, str]]) -> str:
    ollama_base_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    model = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b")

    payload = {
        "model": model,
        "stream": False,
        "messages": messages,
        "options": {
            "temperature": 0.2,
        },
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.post(f"{ollama_base_url}/api/chat", json=payload)
        r.raise_for_status()
        data = r.json()

    return (
        (data.get("message") or {}).get("content")
        or data.get("response")
        or ""
    )


async def _vertex_generate(messages: List[Dict[str, str]]) -> str:
    from google import genai
    from google.genai import types

    model = os.environ["VERTEX_MODEL"]
    client = genai.Client(
        vertexai=True,
        project=os.environ["GOOGLE_CLOUD_PROJECT"],
        location=os.environ["GOOGLE_CLOUD_LOCATION"],
        http_options=types.HttpOptions(api_version="v1", timeout=60_000),
    )
    async with client.aio as async_client:
        response = await async_client.models.generate_content(
            model=model,
            contents=messages[1]["content"],
            config=types.GenerateContentConfig(
                system_instruction=messages[0]["content"],
                response_mime_type="application/json",
                temperature=0.2,
            ),
        )
    if not response.text:
        raise ValueError("Model returned no text")
    return response.text


async def _generate_structured(
    provider: str, instruction: str, context: Dict[str, Any]
) -> Dict[str, Any]:
    skill_name = (context.get("capabilities") or {}).get("skill")
    skill = skills.get_skill(skill_name or "general_v1")

    messages = skill.build_messages(instruction=instruction, context=context)
    if skill.name == "mobile_actions_v1" and supports_pending_calendar(context.get("capabilities")):
        messages[0]["content"] += PENDING_CALENDAR_PROMPT
    if provider == "ollama":
        content = await _ollama_generate(messages)
    elif provider == "vertex":
        content = await _vertex_generate(messages)
    else:
        raise ValueError("Unknown model provider")

    try:
        parsed = json.loads(content)
        validated = _validate_structured(parsed)
        if skill.name == "mobile_actions_v1":
            return validate_mobile_actions(validated, context.get("capabilities"), context.get("timezone"), instruction)
        return validated
    except ValueError:
        if provider == "vertex" or skill.name == "mobile_actions_v1":
            raise
        return _structured_fallback(content.strip() or "(empty)")


async def _run_task(task_id: str) -> None:
    task = _tasks[task_id]
    provider = os.environ.get("MODEL_PROVIDER", "ollama")
    started = time.monotonic()

    task.update({"status": "RUNNING", "stage": "LLM", "progress": 0.2, "updated_at": _now()})

    try:
        ctx = dict(task.get("context") or {})
        ctx["capabilities"] = task.get("capabilities") or {}
        structured = await _generate_structured(
            provider=provider,
            instruction=task.get("instruction", ""),
            context=ctx,
        )
        task.update(
            {
                "status": "SUCCEEDED",
                "stage": "DONE",
                "progress": 1.0,
                "result": {"type": "json", "text": json.dumps(structured, ensure_ascii=False)},
                "updated_at": _now(),
            }
        )
    except Exception as e:
        task.update(
            {
                "status": "FAILED",
                "stage": "DONE",
                "progress": 1.0,
                "result": None,
                "error": {"code": "LLM_ERROR", "message": "Model request failed"},
                "updated_at": _now(),
            }
        )

        logger.warning("task_id=%s error_type=%s", task_id, type(e).__name__)
    finally:
        logger.info(
            "task_id=%s status=%s duration_ms=%d",
            task_id,
            task["status"],
            (time.monotonic() - started) * 1000,
        )


@app.get("/health")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/tasks")
async def create_task(req: CreateTaskRequest, request: Request) -> TaskResponse:
    task_id = f"t_{uuid.uuid4().hex}"
    now = _now()

    _tasks[task_id] = {
        "task_id": task_id,
        "owner_id": request.state.principal.user_id,
        "status": "PENDING",
        "stage": "QUEUED",
        "progress": 0.0,
        "result": None,
        "error": None,
        "created_at": now,
        "updated_at": now,
        "instruction": req.instruction,
        "context": req.context,
        "capabilities": req.capabilities,
    }

    asyncio.create_task(_run_task(task_id))

    return TaskResponse(**_tasks[task_id])


@app.get("/v1/tasks/{task_id}")
async def get_task(task_id: str, request: Request) -> TaskResponse:
    task = _tasks.get(task_id)
    if not task or task.get("owner_id") != request.state.principal.user_id:
        raise HTTPException(status_code=404, detail="Task not found")

    return TaskResponse(**task)


@app.get("/v1/skills")
async def list_skills() -> Dict[str, Any]:
    return {"skills": skills.list_skill_infos()}


@app.post("/v1/skills")
async def create_skill(req: UpsertSkillRequest) -> SkillInfo:
    existing = skills.try_get_skill(req.name)
    if existing is not None and not existing.editable:
        raise HTTPException(status_code=400, detail="skill is not editable")
    try:
        skill = upsert_custom_skillpack(
            req.name,
            req.system_prompt,
            req.user_prompt_template,
            routing_description=req.routing_description,
            routing_examples=req.routing_examples,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SkillInfo(
        name=skill.name,
        source=skill.source,
        editable=skill.editable,
        routing_text=skill.routing_text,
        system_prompt=skill.system_prompt,
        user_prompt_template=skill.user_prompt_template,
    )


@app.put("/v1/skills/{name}")
async def update_skill(name: str, req: UpsertSkillRequest) -> SkillInfo:
    if name != req.name:
        raise HTTPException(status_code=400, detail="name mismatch")
    existing = skills.try_get_skill(name)
    if existing is not None and not existing.editable:
        raise HTTPException(status_code=400, detail="skill is not editable")
    try:
        skill = upsert_custom_skillpack(
            req.name,
            req.system_prompt,
            req.user_prompt_template,
            routing_description=req.routing_description,
            routing_examples=req.routing_examples,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SkillInfo(
        name=skill.name,
        source=skill.source,
        editable=skill.editable,
        routing_text=skill.routing_text,
        system_prompt=skill.system_prompt,
        user_prompt_template=skill.user_prompt_template,
    )


@app.delete("/v1/skills/{name}")
async def remove_skill(name: str) -> Dict[str, Any]:
    existing = skills.try_get_skill(name)
    if existing is None:
        raise HTTPException(status_code=404, detail="skill not found")
    if not existing.editable:
        raise HTTPException(status_code=400, detail="skill is not editable")
    try:
        ok = delete_custom_skillpack(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"deleted": ok}
