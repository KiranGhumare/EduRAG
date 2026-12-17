"""Test setup: SQLite instead of Postgres, an in-process Qdrant, and a fake OpenAI client,
so the whole API (ingestion, retrieval, chat, deletes) runs offline and for free."""
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

TMP = tempfile.mkdtemp(prefix="edurag-tests-")
os.environ.update({
    "OPENAI_API_KEY": "test-key",
    # set TEST_DATABASE_URL to run against Postgres instead of SQLite
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL", f"sqlite:///{TMP}/test.db"),
    "QDRANT_URL": ":memory:",
    "UPLOAD_DIR": f"{TMP}/uploads",
    "ADMIN_API_KEY": "admin-secret",
    "CHAT_RATE_LIMIT_PER_MINUTE": "1000",
    "UPLOAD_RATE_LIMIT_PER_MINUTE": "1000",
    "MAX_DOCUMENT_MB": "1",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DIM = 1536


def fake_embedding(text: str) -> list[float]:
    """Bag-of-words hashed into 1536 dims: texts sharing words get similar vectors, so
    retrieval behaves sensibly without calling OpenAI."""
    vec = [0.0] * DIM
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class FakeOpenAI:
    def __init__(self):
        self.prompts: list[str] = []
        self.next_chat_reply: dict = {"content": "ok", "message_type": "text"}
        self.transcripts: list[list[dict]] = []   # one list of segments per audio piece
        self.embeddings = SimpleNamespace(create=self._embed)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(
            with_raw_response=SimpleNamespace(create=self._transcribe)))

    def _embed(self, model, input):
        return SimpleNamespace(data=[SimpleNamespace(embedding=fake_embedding(t))
                                     for t in input])

    def _chat(self, model, messages, **kwargs):
        content = messages[0]["content"]
        if isinstance(content, list):  # vision request
            text = "Diagram of a B-tree: root node 50, children 20 and 80. " * 5
        else:
            self.prompts.append(content)
            text = json.dumps(self.next_chat_reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])

    def _transcribe(self, model, file, **kwargs):
        segments = self.transcripts.pop(0) if self.transcripts else []
        return SimpleNamespace(text=json.dumps({"segments": segments}))


@pytest.fixture()
def fake_openai(monkeypatch):
    from app.services import ingestion
    fake = FakeOpenAI()
    monkeypatch.setattr(ingestion, "_client", fake)
    return fake


@pytest.fixture()
def client(fake_openai):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


ADMIN = {"X-Admin-Key": "admin-secret"}


def make_pdf(path: Path, pages: list[str]) -> Path:
    import fitz
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(40, 40, 560, 800), text, fontsize=10)
    doc.save(str(path))
    doc.close()
    return path
