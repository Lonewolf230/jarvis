'''
    HTTP API around the agent graph. Run: uv run uvicorn jarvis.api:api
    POST /chat streams server-sent events, each `event: <name>` + `data: <json>`:
      start {thread_id}            first event, so a new chat learns its id (also in the X-Thread-Id header)
      thinking {}                  the model is working on its next step
      status {...}                 context compaction is running or finished
      tool_call {id, name, args}   a tool is about to run: show "Searching the web..." until its tool_result arrives
      tool_result {id, name, ...}  results + sources, or a preview; error: true when the tool failed or was denied
      answer {text}                the reply to show
      interrupt {action, args}     an approval is needed: answer with POST /resume
      done {thread_id, waiting_for_approval} / error {detail}
    POST /resume answers an interrupt and streams the rest. GET /conversations/{id}/pending says whether it waits for one.
    Start: uv run python -m jarvis.api  (or: uv run uvicorn jarvis.api:api --reload)
    The endpoints are plain `def`: FastAPI runs them in a thread pool, which is what the sync graph and Postgres pool expect.
'''
import json
import re
import uuid
from typing import Iterator

from fastapi import FastAPI, HTTPException, Path, Depends, Query
from fastapi.responses import StreamingResponse
from langgraph.errors import GraphRecursionError
from langgraph.types import Command
from pydantic import BaseModel, Field

from jarvis import history
from jarvis.agent_lg import app as graph
from jarvis.config import MODE_LIST, MODEL, MODEL_CONTEXT
from jarvis.guardrails import check_input
from jarvis.logger import setup_logger

logger = setup_logger('api')
api = FastAPI(title="Jarvis")

MAX_TURNS = 20
THREAD_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"


class ChatRequest(BaseModel):
    question: str
    thread_id: str = Field(default_factory=lambda: uuid.uuid4().hex, pattern=THREAD_PATTERN)
    mode: str = "safe"
    model: str = MODEL


class ResumeRequest(BaseModel):
    thread_id: str = Field(pattern=THREAD_PATTERN)
    approve: bool
    mode: str = "safe"  # send the same mode as the chat call: the approval node runs again with it
    model: str = MODEL

def current_user() -> str:
    return "test_user"

def _config(thread_id: str, mode: str, model: str) -> dict:
    if mode not in MODE_LIST:
        raise HTTPException(422, f"mode must be one of {MODE_LIST}")
    if model not in MODEL_CONTEXT:
        raise HTTPException(422, f"model must be one of {list(MODEL_CONTEXT)}")
    return {"recursion_limit": 2 * MAX_TURNS + 1, "configurable": {"thread_id": thread_id, "mode": mode, "model": model}}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


SOURCE = re.compile(r'(?:file_id|url|path)="([^"]+)"')
RESULT_TAG = re.compile(r"<(?:document|web_result|note)\b")


def _events(m) -> list[tuple[str, dict]]:
    '''
        The client events for one message a node produced. Tool results are summarized: the sources and a count, or a short
        preview. The full text stays in the checkpointer; it would make the stream large and expose the raw <document> tags.
    '''
    if m.type == "ai":
        if m.tool_calls:
            return [("tool_call", {"id": c["id"], "name": c["name"], "args": c["args"]}) for c in m.tool_calls]
        return [("answer", {"text": m.text})] if m.text else []  # .text drops the model's reasoning blocks
    if m.type == "tool":
        sources = list(dict.fromkeys(SOURCE.findall(m.text)))
        summary = {"results": len(RESULT_TAG.findall(m.text)), "sources": sources} if sources else {"preview": m.text[:150]}
        return [("tool_result", {"id": m.tool_call_id, "name": m.name, **summary, **({"error": True} if m.status == "error" else {})})]
    return []


def _stream(payload, config: dict) -> Iterator[str]:
    thread_id = config["configurable"]["thread_id"]
    waiting = False
    answer = None  # the last reply without tool calls: what the user reads as the answer
    yield _sse("start", {"thread_id": thread_id})
    try:
        # shortcut: "updates" gives whole messages per node, not tokens; upgrade with stream_mode "messages" for a typing effect
        for kind, chunk in graph.stream(payload, config, stream_mode=["updates", "custom", "tasks"]):
            if kind == "tasks":  # a task event with "input" is a node starting, one with "result" is it ending
                if chunk["name"] == "agent" and "input" in chunk:
                    yield _sse("thinking", {})
            elif kind == "custom":  # written by the compact node
                yield _sse("status", chunk)
            elif "__interrupt__" in chunk:
                waiting = True
                yield _sse("interrupt", chunk["__interrupt__"][0].value)
            else:
                for node, update in chunk.items():
                    if node != "compact":  # its messages are clipped or removed old ones, not news
                        for m in (update or {}).get("messages", []):
                            for name, data in _events(m):
                                answer = data["text"] if name == "answer" else answer
                                yield _sse(name, data)
        if answer and not waiting:
            try:  # the answer was already streamed, so a failed save must not turn the response into an error
                cfg = config["configurable"]
                history.add_message(thread_id, "assistant", answer, {"model": cfg["model"], "mode": cfg["mode"]})
            except Exception:
                logger.exception("Could not save the answer")
        yield _sse("done", {"thread_id": thread_id, "waiting_for_approval": waiting})
    except GraphRecursionError:
        yield _sse("error", {"detail": "Stopped: too many tool calls."})
    except Exception:
        logger.exception("Stream failed")
        yield _sse("error", {"detail": "internal error"})  # the details stay in the log


def _response(payload, config: dict) -> StreamingResponse:
    return StreamingResponse(_stream(payload, config), media_type="text/event-stream", headers={"X-Thread-Id": config["configurable"]["thread_id"]})


@api.get("/health")
def health() -> dict:
    return {"ok": True}


@api.post("/chat")
def chat(req: ChatRequest, user_id: str = Depends(current_user)) -> StreamingResponse:
    config = _config(req.thread_id, req.mode, req.model)
    if blocked := check_input(req.question):  # the same gate the CLI uses: a blocked message never reaches the model
        raise HTTPException(400, blocked)
    if not history.claim(req.thread_id, user_id, req.question):
        raise HTTPException(404, "thread not found")  # 404, not 403: another user's thread id must not be confirmed
    history.add_message(req.thread_id, "user", req.question, {"model": req.model, "mode": req.mode})
    # shortcut: two requests on one thread at the same time are not guarded; upgrade with a per-thread lock (Redis)
    return _response({"messages": [("user", req.question)]}, config)


@api.post("/resume")
def resume(req: ResumeRequest, user_id: str = Depends(current_user)) -> StreamingResponse:
    config = _config(req.thread_id, req.mode, req.model)
    if not history.owns(req.thread_id, user_id):
        raise HTTPException(404, "thread not found")
    if _pending(config) is None:
        raise HTTPException(409, "this thread is not waiting for an approval")
    return _response(Command(resume="yes" if req.approve else "no"), config)


def _pending(config: dict) -> dict | None:
    '''
        The tool call the thread is paused on ({"action", "args"}), or None. Only one call is paused at a time.
    '''
    return next((i.value for t in graph.get_state(config).tasks for i in t.interrupts), None)


@api.get("/conversations/{thread_id}/pending")
def pending(thread_id: str = Path(pattern=THREAD_PATTERN), user_id: str = Depends(current_user)) -> dict:
    '''
        Is this thread waiting for an approval? A client that reloads while the agent is paused calls this to bring back the
        Approve / Deny buttons, then answers with POST /resume. The chat history is in /conversations/{id}/messages.
    '''
    if not history.owns(thread_id, user_id):
        raise HTTPException(404, "thread not found")
    return {"pending": _pending({"configurable": {"thread_id": thread_id}})}


def _page(fetch, *args, page: int, page_size: int) -> dict:
    items, total = fetch(*args, page, page_size)
    # a page past the end is an empty list, not an error; `pages` tells the client where the end is
    return {"items": items, "total": total, "page": page, "page_size": page_size, "pages": -(-total // page_size)}


@api.get("/conversations")
def conversations(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), user_id: str = Depends(current_user)) -> dict:
    return _page(history.list_conversations, user_id, page=page, page_size=page_size)


@api.get("/conversations/{thread_id}/messages")
def conversation_messages(thread_id: str = Path(pattern=THREAD_PATTERN), page: int = Query(1, ge=1), page_size: int = Query(30, ge=1, le=100),
                          user_id: str = Depends(current_user)) -> dict:
    '''
        Oldest first: page 1 is the start of the chat, and `pages` is the last page, where the newest messages are.
    '''
    if not history.owns(thread_id, user_id):
        raise HTTPException(404, "thread not found")
    return _page(history.list_messages, thread_id, page=page, page_size=page_size)


if __name__ == "__main__":
    import uvicorn

    # localhost only: there is no auth yet, so nothing outside this machine should reach it. No reload, because the graph and Postgres pool are built at import.
    uvicorn.run(api, host="127.0.0.1", port=8000)
