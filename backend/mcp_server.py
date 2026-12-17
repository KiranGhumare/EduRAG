"""EduRAG MCP server: lets any MCP client (Claude Desktop, Claude Code, Cursor, VS Code)
search a course's materials with citations, browse generated questions, and chat with a
course, using the same services as the REST API.

Run locally for Claude Desktop (stdio):
    python mcp_server.py
Run as a remote server (streamable HTTP at /mcp, bearer-token protected):
    MCP_API_KEY=... python mcp_server.py --http --port 8001

Design notes
- search_course_materials returns retrieved chunks with citations rather than a generated
  answer: the client's own model does the reasoning, which saves an LLM call per question
  and keeps every claim traceable to a page or timestamp.
- Every tool takes a course_id and retrieval is filtered by it in Qdrant, the same
  isolation the web app relies on. MCP_ALLOWED_COURSES optionally limits which courses a
  deployment exposes at all.
"""
import argparse
import os
import secrets
import uuid
from typing import Literal

from mcp.server.fastmcp import FastMCP

from app.db.session import SessionLocal
from app.models.models import ChatMessage, Course, Material, Question
from app.services.chat_service import (find_referenced_material, handle_chat_message,
                                       retrieve_chunks)

ALLOWED_COURSES = {c.strip() for c in os.environ.get("MCP_ALLOWED_COURSES", "").split(",")
                   if c.strip()}

mcp = FastMCP(
    "EduRAG",
    instructions=(
        "EduRAG holds students' course materials (PDF pages, lecture-recording transcripts "
        "with timestamps, and diagram descriptions). Call list_courses first, then "
        "search_course_materials to ground answers in the student's own materials. Always "
        "cite the filename and location (page or time range) of the passages you use."
    ),
)


def _course(db, course_id: str) -> Course:
    try:
        cid = uuid.UUID(course_id)
    except ValueError:
        raise ValueError(f"'{course_id}' is not a valid course id; call list_courses") from None
    if ALLOWED_COURSES and course_id not in ALLOWED_COURSES:
        raise ValueError("This course is not available on this server")
    course = db.query(Course).filter(Course.id == cid).first()
    if course is None:
        raise ValueError(f"No course with id {course_id}; call list_courses")
    return course


@mcp.tool()
def list_courses() -> list[dict]:
    """List the courses available, with how many materials each has ready for search."""
    db = SessionLocal()
    try:
        courses = db.query(Course).order_by(Course.created_at.desc()).all()
        return [
            {"course_id": str(c.id), "name": c.name, "description": c.description,
             "materials_ready": sum(1 for m in c.materials if m.status == "ready")}
            for c in courses if not ALLOWED_COURSES or str(c.id) in ALLOWED_COURSES
        ]
    finally:
        db.close()


@mcp.tool()
def list_materials(course_id: str) -> list[dict]:
    """List a course's uploaded materials (PDFs, lecture recordings, diagrams) and whether
    each is ready to search."""
    db = SessionLocal()
    try:
        course = _course(db, course_id)
        return [
            {"material_id": str(m.id), "filename": m.filename, "type": m.source_type,
             "status": m.status, "chunks": m.chunk_count}
            for m in sorted(course.materials, key=lambda m: m.created_at, reverse=True)
        ]
    finally:
        db.close()


@mcp.tool()
def search_course_materials(course_id: str, query: str, material: str | None = None,
                            top_k: int = 6) -> list[dict]:
    """Semantic search over one course's materials. Returns the most relevant passages
    with citations (filename plus page number or lecture time range).

    Args:
        course_id: from list_courses.
        query: what to look for, in natural language.
        material: optional filename or reference like "lecture 5" to search one file.
        top_k: number of passages to return (1-20).
    """
    db = SessionLocal()
    try:
        _course(db, course_id)
        ready = db.query(Material).filter(Material.course_id == uuid.UUID(course_id),
                                          Material.status == "ready").all()
        target = None
        if material:
            target = next((m for m in ready if m.filename == material or str(m.id) == material),
                          None) or find_referenced_material(material, ready)
        chunks = retrieve_chunks(course_id, query, target, top_k=max(1, min(top_k, 20)))
        return [
            {"text": c["text"], "filename": c["filename"], "location": c["location"],
             "type": c["source_type"], "score": round(c["score"], 3)}
            for c in chunks
        ]
    finally:
        db.close()


@mcp.tool()
def get_generated_questions(course_id: str, difficulty: Literal["easy", "medium", "hard"] | None = None,
                            bloom_level: int | None = None, limit: int = 20) -> list[dict]:
    """Exam questions previously generated for a course, newest first, optionally filtered
    by difficulty or Bloom's taxonomy level (1 = remember ... 6 = create)."""
    db = SessionLocal()
    try:
        _course(db, course_id)
        q = db.query(Question).filter(Question.course_id == uuid.UUID(course_id))
        if difficulty:
            q = q.filter(Question.difficulty == difficulty)
        if bloom_level:
            q = q.filter(Question.bloom_level == bloom_level)
        rows = q.order_by(Question.created_at.desc()).limit(max(1, min(limit, 100))).all()
        return [
            {"question": r.question_text, "type": r.question_type, "bloom_level": r.bloom_level,
             "difficulty": r.difficulty,
             "options": {k: v for k, v in (("A", r.option_a), ("B", r.option_b),
                                           ("C", r.option_c), ("D", r.option_d)) if v} or None,
             "correct_answer": r.correct_answer, "explanation": r.explanation,
             "source": r.source_location}
            for r in rows
        ]
    finally:
        db.close()


@mcp.tool()
def chat_with_course(course_id: str, message: str) -> dict:
    """Send a message to the course's EduRAG tutor, exactly like the web chat: it answers
    from the materials, generates Bloom's-level exam questions ("5 hard MCQs on lecture 3"),
    or grades an answer to a question it generated earlier. The exchange is saved to the
    course's chat history."""
    db = SessionLocal()
    try:
        _course(db, course_id)
        user = ChatMessage(course_id=uuid.UUID(course_id), role="user", content=message,
                           message_type="text")
        db.add(user)
        db.commit()
        result = handle_chat_message(course_id, message, db, exclude_message_id=user.id)
        return result.model_dump(mode="json")
    finally:
        db.close()


def http_app():
    """Streamable-HTTP app with bearer-token auth for remote deployment."""
    from starlette.responses import JSONResponse

    token = os.environ.get("MCP_API_KEY", "")
    if not token:
        raise SystemExit("Set MCP_API_KEY before exposing the MCP server over HTTP")
    inner = mcp.streamable_http_app()

    async def app(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            given = headers.get(b"authorization", b"").decode()
            if not secrets.compare_digest(given, f"Bearer {token}"):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await inner(scope, receive, send)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--http", action="store_true", help="serve streamable HTTP at /mcp")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8001)))
    args = parser.parse_args()
    if args.http:
        import uvicorn
        uvicorn.run(http_app(), host=args.host, port=args.port)
    else:
        mcp.run()  # stdio
