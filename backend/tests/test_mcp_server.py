"""Drive the MCP server with a real MCP client session (in memory) over the same data the
REST API created."""
import json

import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from conftest import make_pdf
from test_api import DB_TEXT, TX_TEXT, create_course, upload


def call(tool, args):
    import mcp_server

    async def run():
        async with create_connected_server_and_client_session(mcp_server.mcp._mcp_server) as s:
            result = await s.call_tool(tool, args)
            return result
    return anyio.run(run)


def payload(result):
    assert not result.isError, result.content
    if result.structuredContent is not None:
        data = result.structuredContent
        return data.get("result", data)
    items = [json.loads(c.text) for c in result.content]
    return items[0] if len(items) == 1 and isinstance(items[0], dict) else items


def test_tools_are_listed():
    import mcp_server

    async def run():
        async with create_connected_server_and_client_session(mcp_server.mcp._mcp_server) as s:
            return {t.name for t in (await s.list_tools()).tools}
    assert anyio.run(run) == {"list_courses", "list_materials", "search_course_materials",
                              "get_generated_questions", "chat_with_course"}


def test_search_returns_cited_passages_scoped_to_course(client, fake_openai, tmp_path):
    db_course = create_course(client, "Databases")
    other = create_course(client, "Other course")
    upload(client, db_course, make_pdf(tmp_path / "lecture5_bitmaps.pdf", [DB_TEXT, TX_TEXT]))
    upload(client, other, make_pdf(tmp_path / "secret.pdf", [DB_TEXT]))

    courses = payload(call("list_courses", {}))
    assert any(c["course_id"] == db_course and c["materials_ready"] == 1 for c in courses)

    hits = payload(call("search_course_materials",
                        {"course_id": db_course, "query": "bitmap index cardinality"}))
    assert hits and all(h["filename"] == "lecture5_bitmaps.pdf" for h in hits)
    assert hits[0]["location"] == "page 1"

    one_file = payload(call("search_course_materials",
                            {"course_id": db_course, "query": "logging", "material": "lecture 5"}))
    assert all(h["filename"] == "lecture5_bitmaps.pdf" for h in one_file)


def test_chat_and_questions_through_mcp(client, fake_openai, tmp_path):
    course = create_course(client)
    upload(client, course, make_pdf(tmp_path / "notes.pdf", [DB_TEXT]))
    fake_openai.next_chat_reply = {"content": "Here you go:", "message_type": "questions",
                                   "questions": [{"question_text": "Define a bitmap index.",
                                                  "question_type": "short_answer",
                                                  "bloom_level": 1, "difficulty": "easy",
                                                  "explanation": "x", "source_location": "page 1",
                                                  "source_excerpt": "x"}]}
    reply = payload(call("chat_with_course", {"course_id": course, "message": "1 easy question"}))
    assert reply["questions"][0]["question_text"] == "Define a bitmap index."

    qs = payload(call("get_generated_questions", {"course_id": course, "difficulty": "easy"}))
    assert [q["question"] for q in qs] == ["Define a bitmap index."]


def test_bad_course_id_is_a_tool_error():
    result = call("list_materials", {"course_id": "not-a-uuid"})
    assert result.isError and "valid course id" in result.content[0].text


def test_http_transport_requires_bearer_token(monkeypatch):
    import mcp_server
    from starlette.testclient import TestClient

    monkeypatch.setenv("MCP_API_KEY", "s3cret")
    app = mcp_server.http_app()
    with TestClient(app) as c:
        assert c.post("/mcp", json={}).status_code == 401
        r = c.post("/mcp", headers={"Authorization": "Bearer s3cret",
                                    "Accept": "application/json, text/event-stream"},
                   json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1"}}})
        assert r.status_code == 200 and "EduRAG" in r.text
