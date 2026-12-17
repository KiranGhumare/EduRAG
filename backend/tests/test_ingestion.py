import shutil
import subprocess

import pytest

from app.services import ingestion
from app.services.ingestion import chunk_text, chunk_transcript, format_timestamp, token_len

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def test_chunks_respect_token_limit():
    text = " ".join(f"word{i}" for i in range(3000))
    chunks = list(chunk_text(text, chunk_size=200, overlap=20))
    assert len(chunks) > 1
    assert all(token_len(c) <= 205 for c in chunks)  # small slack for join spacing


def test_format_timestamp():
    assert format_timestamp(5) == "0:05"
    assert format_timestamp(754.4) == "12:34"
    assert format_timestamp(3725) == "1:02:05"


def test_transcript_chunks_keep_time_ranges_and_overlap():
    segments = [{"start": i * 10.0, "end": i * 10.0 + 9.5, "text": f"sentence {i} " * 20}
                for i in range(30)]
    chunks = chunk_transcript(segments, chunk_size=150)
    assert chunks[0]["start"] == 0.0
    assert chunks[-1]["end"] == segments[-1]["end"]
    # consecutive chunks overlap by one segment, so their time ranges overlap too
    assert all(b["start"] <= a["end"] for a, b in zip(chunks, chunks[1:]))
    covered = " ".join(c["text"] for c in chunks)
    assert all(s["text"].strip() in covered for s in segments)


@needs_ffmpeg
def test_recording_offsets_accumulate_across_audio_pieces(tmp_path, fake_openai, monkeypatch):
    video = tmp_path / "lecture.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=7",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:d=7", "-shortest", str(video)],
                   check=True)
    monkeypatch.setattr(ingestion, "AUDIO_SEGMENT_SECONDS", 3)   # 7 s -> 3 pieces
    text = "the transaction log records every change before it is applied " * 4
    fake_openai.transcripts = [[{"start": 0.5, "end": 2.5, "text": text}] for _ in range(3)]

    captured = []
    monkeypatch.setattr(ingestion, "_store", lambda chunks: captured.extend(chunks) or len(chunks))
    count = ingestion.ingest_recording(str(video), "m1", "c1", "lecture.mp4")

    assert count >= 1
    starts = [c["payload"]["start_seconds"] for c in captured]
    ends = [c["payload"]["end_seconds"] for c in captured]
    assert min(starts) == pytest.approx(0.5, abs=0.2)
    assert max(ends) > 6           # third piece's segment ends after ~6 s, not 2.5 s
    assert all(c["payload"]["source_type"] == "video" for c in captured)
    assert "-" in captured[0]["payload"]["location"]


def test_missing_ffmpeg_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(ingestion.shutil, "which", lambda _: None)
    with pytest.raises(ingestion.IngestionError, match="ffmpeg"):
        ingestion.extract_audio_segments(str(tmp_path / "x.mp4"), str(tmp_path))
