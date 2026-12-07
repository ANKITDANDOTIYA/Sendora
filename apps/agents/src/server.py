"""FastAPI server exposing the LangGraph ReAct agent."""

import json
import logging
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langsmith import traceable
from pydantic import BaseModel

from src.agent import graph
from src.llm.exceptions import AIConfigurationError, AIProvidersUnavailableError
from src.llm.provider_manager import get_provider_manager
from src.state import AgentState

logger = logging.getLogger("sendora.agents.server")

app = FastAPI(title="Sendora Agents", version="0.1.0")


class ChatRequest(BaseModel):
    message: str
    thread_id: str = "default"
    auth_token: str
    frontend_url: str | None = None


# ── Streaming endpoint ──────────────────────────────────────


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    correlation_id = uuid.uuid4().hex[:12]
    config = {
        "configurable": {
            "thread_id": req.thread_id,
            "auth_token": req.auth_token,
            "frontend_url": req.frontend_url,
            "correlation_id": correlation_id,
        }
    }
    input_state = AgentState(messages=[HumanMessage(content=req.message)])

    async def generate():
        try:
            async for event in graph.astream_events(
                input_state, config=config, version="v2"
            ):
                kind = event["event"]

                if kind == "on_chat_model_stream":
                    chunk = event["data"]["chunk"]
                    if isinstance(chunk.content, str) and chunk.content:
                        yield f"data: {json.dumps({'type': 'token', 'content': chunk.content})}\n\n"

                elif kind == "on_tool_start":
                    yield f"data: {json.dumps({'type': 'tool_start', 'name': event['name']})}\n\n"

                elif kind == "on_tool_end":
                    output = str(event["data"].get("output", ""))
                    payload = {"type": "tool_end", "name": event["name"], "output": output}
                    yield f"data: {json.dumps(payload)}\n\n"

        except AIProvidersUnavailableError as e:
            logger.error(
                "chat_stream_providers_unavailable correlation_id=%s error=%s",
                correlation_id,
                e,
            )
            err_msg = "AI services are temporarily unavailable. Please try again shortly."
            yield f"data: {json.dumps({'type': 'error', 'content': err_msg})}\n\n"
        except AIConfigurationError as e:
            logger.error("chat_stream_config_error correlation_id=%s error=%s", correlation_id, e)
            err_msg = "AI service configuration error. Contact support."
            yield f"data: {json.dumps({'type': 'error', 'content': err_msg})}\n\n"
        except Exception as e:
            logger.error("chat_stream_error correlation_id=%s error=%s", correlation_id, e)
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)})}\n\n"

        yield "data: [DONE]\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Non-streaming endpoint (kept for backward compat) ───────


class Step(BaseModel):
    type: str  # "human" | "assistant" | "tool"
    content: str
    tool_calls: list[dict] | None = None
    tool_name: str | None = None


class ChatResponse(BaseModel):
    reply: str
    steps: list[Step]


@app.post("/chat", response_model=ChatResponse)
@traceable(name="chat_endpoint")
async def chat(req: ChatRequest) -> ChatResponse:
    correlation_id = uuid.uuid4().hex[:12]
    config = {
        "configurable": {
            "thread_id": req.thread_id,
            "auth_token": req.auth_token,
            "frontend_url": req.frontend_url,
            "correlation_id": correlation_id,
        }
    }
    try:
        result = await graph.ainvoke(
            AgentState(messages=[HumanMessage(content=req.message)]),
            config=config,
        )
    except AIProvidersUnavailableError as e:
        logger.error("chat_providers_unavailable correlation_id=%s error=%s", correlation_id, e)
        raise HTTPException(
            status_code=503,
            detail="AI services are temporarily unavailable. Please try again shortly.",
        ) from e
    except AIConfigurationError as e:
        logger.error("chat_config_error correlation_id=%s error=%s", correlation_id, e)
        raise HTTPException(
            status_code=503,
            detail="AI service configuration error. Contact support.",
        ) from e

    steps: list[Step] = []
    reply = ""
    for msg in result["messages"]:
        if isinstance(msg, HumanMessage):
            steps.append(Step(type="human", content=str(msg.content)))
        elif isinstance(msg, AIMessage):
            step = Step(type="assistant", content=str(msg.content))
            if msg.tool_calls:
                step.tool_calls = [
                    {"name": tc["name"], "args": tc["args"]} for tc in msg.tool_calls
                ]
            steps.append(step)
            if msg.content:
                reply = str(msg.content)
        elif isinstance(msg, ToolMessage):
            steps.append(Step(type="tool", content=str(msg.content), tool_name=msg.name))

    return ChatResponse(reply=reply, steps=steps)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/health/llm")
async def llm_health():
    """Expose centralized AI provider circuit-breaker and configuration state (no secrets)."""
    return {
        "status": "ok",
        "llm": get_provider_manager().get_health_snapshot(),
    }
