"""Turn uploaded course materials into embedded, citable chunks in Qdrant.

- PDFs: page-by-page text extraction (citations point to page numbers).
- Lecture recordings (video/audio): ffmpeg extracts compressed mono audio in 20-minute
  pieces (each under Whisper's 25 MB upload limit), Whisper transcribes them with segment
  timestamps, and chunks cite a time range such as "12:04-15:31".
- Diagrams/slides (images): a vision model writes a detailed description, including any
  visible text, which is embedded like any other chunk.
"""
import base64
import json
import mimetypes
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Generator, Iterable

import fitz
import tiktoken
from openai import OpenAI

from app.core.config import settings
from app.services.vector_store import get_vector_store

tokenizer = tiktoken.encoding_for_model("text-embedding-3-small")
AUDIO_SEGMENT_SECONDS = 20 * 60
_client: OpenAI | None = None


def openai_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=settings.openai_api_key)
    return _client


class IngestionError(Exception):
    """A user-facing reason the material could not be processed."""


def token_len(text: str) -> int:
    return len(tokenizer.encode(text))


def chunk_text(text: str, chunk_size: int = settings.chunk_size,
               overlap: int = settings.chunk_overlap) -> Generator[str, None, None]:
    words = text.split()
    current_chunk: list[str] = []
    current_len = 0

    for word in words:
        word_len = token_len(" " + word)  # tokens as they appear mid-sentence
        if current_len + word_len > chunk_size and current_chunk:
            yield " ".join(current_chunk)
            while current_chunk and current_len > overlap:
                removed = current_chunk.pop(0)
                current_len -= token_len(" " + removed)
        current_chunk.append(word)
        current_len += word_len

    if current_chunk:
        yield " ".join(current_chunk)


def embed(texts: list[str]) -> list[list[float]]:
    response = openai_client().embeddings.create(model=settings.embedding_model, input=texts)
    return [item.embedding for item in response.data]


def _chunk_record(text: str, material_id: str, course_id: str, filename: str,
                  source_type: str, location: str, **extra) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "text": text,
        "payload": {
            "material_id": material_id,
            "course_id": course_id,
            "filename": filename,
            "source_type": source_type,
            "location": location,
            "page_number": extra.pop("page_number", None),
            "bloom_level": None,
            "topic_tags": [],
            **extra,
        },
    }


def _store(chunks: list[dict]) -> int:
    if not chunks:
        return 0
    store = get_vector_store()
    batch_size = 100
    for i in range(0, len(chunks), batch_size):
        batch = chunks[i:i + batch_size]
        store.upsert(batch, embed([c["text"] for c in batch]))
    return len(chunks)


# ------------------------------------------------------------------------- PDFs
def ingest_pdf(file_path: str, material_id: str, course_id: str, filename: str) -> int:
    doc = fitz.open(file_path)
    chunks = []
    for page_num, page in enumerate(doc, start=1):
        page_text = page.get_text("text").strip()
        if not page_text:
            continue
        for chunk in chunk_text(page_text):
            if token_len(chunk) < 20:
                continue
            chunks.append(_chunk_record(chunk, material_id, course_id, filename, "pdf",
                                        f"page {page_num}", page_number=page_num))
    doc.close()
    return _store(chunks)


# ------------------------------------------------------------- lecture recordings
def format_timestamp(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _run(cmd: list[str]) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise IngestionError(f"{cmd[0]} failed: {result.stderr.strip()[-300:]}")
    return result.stdout


def extract_audio_segments(file_path: str, out_dir: str) -> list[tuple[str, float]]:
    """Split the recording into compressed mono MP3 pieces. Returns (path, start_offset)."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise IngestionError("ffmpeg is not installed on the server")
    pattern = str(Path(out_dir) / "part_%03d.mp3")
    _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", file_path,
          "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k",
          "-f", "segment", "-segment_time", str(AUDIO_SEGMENT_SECONDS),
          "-reset_timestamps", "1", pattern])
    parts = sorted(Path(out_dir).glob("part_*.mp3"))
    if not parts:
        raise IngestionError("no audio track found")
    segments, offset = [], 0.0
    for part in parts:
        segments.append((str(part), offset))
        duration = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                         "-of", "default=noprint_wrappers=1:nokey=1", str(part)])
        offset += float(duration.strip() or 0)
    return segments


def transcribe(audio_path: str) -> list[dict]:
    """Whisper transcription with segment timestamps: [{start, end, text}, ...]."""
    with open(audio_path, "rb") as f:
        raw = openai_client().audio.transcriptions.with_raw_response.create(
            model=settings.transcription_model,
            file=f,
            response_format="verbose_json",
            timestamp_granularities=["segment"],
        )
    data = json.loads(raw.text)
    return [{"start": s["start"], "end": s["end"], "text": s["text"].strip()}
            for s in data.get("segments", []) if s.get("text", "").strip()]


def chunk_transcript(segments: Iterable[dict], chunk_size: int = settings.chunk_size,
                     overlap_segments: int = 1) -> list[dict]:
    """Group consecutive transcript segments into ~chunk_size-token chunks that keep their
    start/end times. The last segment of a chunk is repeated at the start of the next one
    so a sentence cut at the boundary still has context."""
    segments = list(segments)
    chunks, current, current_len = [], [], 0
    for seg in segments:
        seg_len = token_len(" " + seg["text"])
        if current and current_len + seg_len > chunk_size:
            chunks.append(current)
            current = current[-overlap_segments:] if overlap_segments else []
            current_len = sum(token_len(" " + s["text"]) for s in current)
        current.append(seg)
        current_len += seg_len
    if current:
        chunks.append(current)
    return [{"text": " ".join(s["text"] for s in group),
             "start": group[0]["start"], "end": group[-1]["end"]} for group in chunks]


def ingest_recording(file_path: str, material_id: str, course_id: str, filename: str,
                     source_type: str = "video") -> int:
    with tempfile.TemporaryDirectory() as tmp:
        segments = []
        for audio_path, offset in extract_audio_segments(file_path, tmp):
            for seg in transcribe(audio_path):
                segments.append({"start": seg["start"] + offset,
                                 "end": seg["end"] + offset, "text": seg["text"]})
    chunks = []
    for c in chunk_transcript(segments):
        if token_len(c["text"]) < 20:
            continue
        location = f"{format_timestamp(c['start'])}-{format_timestamp(c['end'])}"
        chunks.append(_chunk_record(c["text"], material_id, course_id, filename, source_type,
                                    location, start_seconds=round(c["start"], 1),
                                    end_seconds=round(c["end"], 1)))
    return _store(chunks)


# ------------------------------------------------------------------- diagrams
DIAGRAM_PROMPT = (
    "This image is from a university course (a diagram, slide, chart, or handwritten "
    "notes). Describe it so a student could answer exam questions about it without "
    "seeing it: transcribe all visible text and labels exactly, explain what each part "
    "shows and how the parts relate, and include any formulas, values, or axis labels."
)


def describe_image(file_path: str) -> str:
    mime = mimetypes.guess_type(file_path)[0] or "image/png"
    data = base64.b64encode(Path(file_path).read_bytes()).decode()
    response = openai_client().chat.completions.create(
        model=settings.vision_model,
        messages=[{"role": "user", "content": [
            {"type": "text", "text": DIAGRAM_PROMPT},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}},
        ]}],
        temperature=0,
    )
    return (response.choices[0].message.content or "").strip()


def ingest_image(file_path: str, material_id: str, course_id: str, filename: str) -> int:
    description = describe_image(file_path)
    chunks = [_chunk_record(text, material_id, course_id, filename, "diagram", "image")
              for text in chunk_text(description) if token_len(text) >= 20]
    return _store(chunks)


INGESTERS = {
    "pdf": ingest_pdf,
    "diagram": ingest_image,
    "video": lambda *a: ingest_recording(*a, source_type="video"),
    "audio": lambda *a: ingest_recording(*a, source_type="audio"),
}
