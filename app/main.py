import json
from typing import Literal
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from orchestrator import stream_answer
from industry_config import INDUSTRIES
from db import close_pool
from kb import router as kb_router
from auth import router as auth_router, require_user

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "https://aivoiceagent-bya9.vercel.app","https://divya-drishti-frontend-demo.vercel.app"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)  # /auth: Google sign-in for super-admins
app.include_router(kb_router)  # /kb: knowledge-base management


@app.on_event("shutdown")
async def shutdown():
    await close_pool()


class QueryRequest(BaseModel):
    question: str
    conversation: list
    origin: str
    mode: Literal["auto", "data", "docs"] = "auto"


@app.post("/ask", dependencies=[Depends(require_user)])
async def ask_question(req: QueryRequest):
    if req.origin not in INDUSTRIES:
        raise HTTPException(status_code=400, detail=f"Invalid industry: {req.origin}")

    async def event_generator():
        async for event, data in stream_answer(req.question, req.conversation, req.origin, req.mode):
            yield f"event: {event}\ndata: {json.dumps(data)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")