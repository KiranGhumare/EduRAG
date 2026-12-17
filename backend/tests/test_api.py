import shutil
import subprocess

import pytest

from conftest import ADMIN, make_pdf

DB_TEXT = ("Bitmap indexes store one bit vector per distinct value and are ideal for "
           "low-cardinality columns such as gender or status flags. ") * 15
TX_TEXT = ("Write-ahead logging forces log records to stable storage before the data page "
           "is written, which guarantees atomicity and durability after a crash. ") * 15


def create_course(client, name="Databases"):
    r = client.post("/api/v1/courses/", json={"name": name})
    assert r.status_code == 201
    return r.json()["id"]


def upload(client, course_id, path, content_type="application/pdf"):
    with open(path, "rb") as f:
        return client.post(f"/api/v1/courses/{course_id}/materials/",
                           files={"file": (path.name, f, content_type)})


def materials(client, course_id):
    return client.get(f"/api/v1/courses/{course_id}/materials/").json()


def chunk_count(course_id, material_id=None):
    from app.services.vector_store import get_vector_store
    from conftest import fake_embedding
    hits = get_vector_store().search(fake_embedding("bitmap indexes logging"), course_id,
                                     top_k=100, material_id=material_id)
    return len(hits)


def test_pdf_ingestion_and_cited_answer(client, fake_openai, tmp_path):
    course = create_course(client)
    pdf = make_pdf(tmp_path / "lecture5_bitmap_indexes.pdf", [DB_TEXT, TX_TEXT])
    assert upload(client, course, pdf).status_code == 202
    m = materials(client, course)[0]
    assert m["status"] == "ready" and m["chunk_count"] >= 2

    fake_openai.next_chat_reply = {"content": "Use them for low-cardinality columns.",
                                   "message_type": "text", "source_location": "page 1"}
    r = client.post(f"/api/v1/courses/{course}/chat/",
                    json={"message": "When are bitmap indexes useful?"})
    assert r.status_code == 201
    prompt = fake_openai.prompts[-1]
    assert "low-cardinality" in prompt and "page 1" in prompt
    # The new message is sent once, not also repeated in the history section
    assert prompt.count("When are bitmap indexes useful?") == 1


def test_long_or_incomplete_questions_are_saved(client, fake_openai, tmp_path):
    course = create_course(client)
    upload(client, course, make_pdf(tmp_path / "notes.pdf", [DB_TEXT]))
    long_q = "Explain, with an example, " + "why bitmap indexes help " * 30
    fake_openai.next_chat_reply = {
        "content": "Here are 2 questions:", "message_type": "questions",
        "questions": [
            {"question_text": long_q, "question_type": "short_answer", "bloom_level": 9,
             "difficulty": "very hard", "explanation": "x", "source_location": None,
             "source_excerpt": None},
            {"question_text": "Which column suits a bitmap index?", "question_type": "MCQ",
             "bloom_level": "2", "difficulty": "easy", "option_a": "id", "option_b": "status",
             "option_c": "email", "option_d": "uuid", "correct_answer": "b",
             "explanation": "low cardinality", "source_location": "page 1 " * 60,
             "source_excerpt": "..."},
        ]}
    r = client.post(f"/api/v1/courses/{course}/chat/", json={"message": "give me 2 questions"})
    assert r.status_code == 201, r.text
    qs = r.json()["questions"]
    assert len(qs) == 2
    assert qs[0]["question_text"] == long_q and qs[0]["bloom_level"] == 6
    assert qs[0]["difficulty"] == "medium" and qs[0]["source_location"] is None
    assert qs[1]["question_type"] == "mcq" and qs[1]["correct_answer"] == "B"
    assert len(qs[1]["source_location"]) <= 255


def test_deleting_material_removes_its_chunks_and_keeps_questions(client, fake_openai, tmp_path):
    course = create_course(client)
    upload(client, course, make_pdf(tmp_path / "lecture5_bitmaps.pdf", [DB_TEXT]))
    upload(client, course, make_pdf(tmp_path / "lecture6_logging.pdf", [TX_TEXT]))
    ms = {m["filename"]: m["id"] for m in materials(client, course)}
    assert chunk_count(course, ms["lecture5_bitmaps.pdf"]) > 0

    fake_openai.next_chat_reply = {"content": "Q:", "message_type": "questions", "questions": [
        {"question_text": "What is a bitmap index?", "question_type": "short_answer",
         "bloom_level": 1, "difficulty": "easy", "explanation": "x",
         "source_location": "page 1", "source_excerpt": "x"}]}
    client.post(f"/api/v1/courses/{course}/chat/", json={"message": "quiz me on lecture 5"})

    r = client.delete(f"/api/v1/courses/{course}/materials/{ms['lecture5_bitmaps.pdf']}",
                      headers=ADMIN)
    assert r.status_code == 204
    assert chunk_count(course, ms["lecture5_bitmaps.pdf"]) == 0   # no longer retrievable
    assert chunk_count(course, ms["lecture6_logging.pdf"]) > 0    # other file untouched
    qs = client.get(f"/api/v1/questions/course/{course}").json()
    assert [q["question_text"] for q in qs] == ["What is a bitmap index?"]


def test_deleting_course_removes_all_chunks(client, tmp_path):
    course = create_course(client)
    upload(client, course, make_pdf(tmp_path / "a.pdf", [DB_TEXT]))
    assert chunk_count(course) > 0
    assert client.delete(f"/api/v1/courses/{course}", headers=ADMIN).status_code == 204
    assert chunk_count(course) == 0


def test_deletes_require_admin_key(client):
    course = create_course(client)
    assert client.delete(f"/api/v1/courses/{course}").status_code == 403
    assert client.delete(f"/api/v1/courses/{course}",
                         headers={"X-Admin-Key": "wrong"}).status_code == 403


def test_upload_validation(client, tmp_path):
    course = create_course(client)
    big = tmp_path / "big.pdf"
    big.write_bytes(b"%PDF-1.4\n" + b"0" * (2 * 2**20))   # over the 1 MB test limit
    assert upload(client, course, big).status_code == 413
    exe = tmp_path / "malware.exe"
    exe.write_bytes(b"MZ")
    assert upload(client, course, exe, "application/octet-stream").status_code == 400


def test_image_upload_is_described_and_indexed(client, tmp_path):
    from PIL import Image
    course = create_course(client)
    img = tmp_path / "btree_diagram.png"
    Image.new("RGB", (32, 32), "white").save(img)
    assert upload(client, course, img, "image/png").status_code == 202
    m = materials(client, course)[0]
    assert m["status"] == "ready" and m["source_type"] == "diagram"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_video_upload_is_transcribed_with_timestamps(client, fake_openai, tmp_path):
    course = create_course(client)
    video = tmp_path / "lecture7.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=300:duration=4", str(video)], check=True)
    fake_openai.transcripts = [[
        {"start": 1.0, "end": 3.5,
         "text": "Two-phase locking has a growing phase and a shrinking phase " * 3}]]
    assert upload(client, course, video, "video/mp4").status_code == 202
    m = materials(client, course)[0]
    assert m["status"] == "ready" and m["source_type"] == "video", m

    fake_openai.next_chat_reply = {"content": "ok", "message_type": "text"}
    client.post(f"/api/v1/courses/{course}/chat/", json={"message": "what is two-phase locking"})
    assert "[Source: lecture7.mp4, 0:01-0:04]" in fake_openai.prompts[-1]


def test_failed_processing_reports_reason(client, tmp_path, monkeypatch):
    from app.services import ingestion
    monkeypatch.setattr(ingestion.shutil, "which", lambda _: None)
    course = create_course(client)
    video = tmp_path / "talk.mp4"
    video.write_bytes(b"not really a video")
    upload(client, course, video, "video/mp4")
    m = materials(client, course)[0]
    assert m["status"] == "error" and "ffmpeg" in m["error"]


def test_chat_rate_limit(client, monkeypatch):
    from app.core import security
    monkeypatch.setattr(security.chat_limiter, "limit", 2)
    monkeypatch.setattr(security.chat_limiter, "hits", security.defaultdict(security.deque))
    course = create_course(client)
    codes = [client.post(f"/api/v1/courses/{course}/chat/", json={"message": "hi"},
                         headers={"X-Forwarded-For": "1.2.3.4"}).status_code for _ in range(3)]
    assert codes == [201, 201, 429]
    # a different client is not affected
    assert client.post(f"/api/v1/courses/{course}/chat/", json={"message": "hi"},
                       headers={"X-Forwarded-For": "5.6.7.8"}).status_code == 201


def test_cors_only_allows_configured_origins(client):
    ok = client.get("/health", headers={"Origin": "https://edu-rag-two.vercel.app"})
    assert ok.headers.get("access-control-allow-origin") == "https://edu-rag-two.vercel.app"
    bad = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers


def test_benchmark_script_runs(client, fake_openai, tmp_path, monkeypatch):
    """Smoke test: the benchmark runs end to end (with the fake client) and writes results."""
    import json
    import sys
    sys.path.insert(0, "scripts")
    import benchmark
    course = create_course(client)
    upload(client, course, make_pdf(tmp_path / "lecture1.pdf", [DB_TEXT]))
    out = tmp_path / "bench.json"
    monkeypatch.setattr(sys, "argv", ["benchmark.py", "--course-id", course, "--runs", "1",
                                      "--out", str(out)])
    benchmark.main()
    data = json.loads(out.read_text())
    assert data["n_turns"] == len(benchmark.QUERIES)
    assert data["retrieval"]["p50_ms"] >= 0
    # the benchmark rolls back its chat turns
    assert client.get(f"/api/v1/courses/{course}/chat/").json() == []
