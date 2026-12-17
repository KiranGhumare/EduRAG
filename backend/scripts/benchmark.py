"""Measure EduRAG's latency and cost on a real course, and compare its single-call chat
design with the common two-call alternative (intent classifier + generation).

Usage (from backend/, with the same .env as the API):
    python scripts/benchmark.py --course-id <uuid> [--runs 3] [--out results.json]

It needs a course with materials already ingested. Every chat call goes through the real
handle_chat_message pipeline; the reply and any questions it creates are deleted right
afterwards, so the course's history is left as it was.
Prices are per million tokens; check OpenAI's current pricing and pass them as flags.
"""
import argparse
import json
import statistics
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import ingestion  # noqa: E402
from app.services.chat_service import embed_query, handle_chat_message  # noqa: E402
from app.services.vector_store import get_vector_store  # noqa: E402

QUERIES = [
    "What is the main idea of the first lecture?",
    "Explain the most important definition in these materials.",
    "Generate 3 medium MCQs on the key concepts",
    "Generate 2 hard short-answer questions",
    "Summarize the difference between the two main techniques discussed",
]
CLASSIFIER_PROMPT = (
    "Classify the student's message as exactly one of: question, generate_questions, "
    "grade_answer. Reply with only the label.\n\nMessage: {message}"
)
ROUTER_PROMPT = (
    "Which of these course files is the student referring to, if any? Files: {files}. "
    "Reply with the exact filename or NONE.\n\nMessage: {message}"
)


class MeteredClient:
    """Wraps the OpenAI client and records latency and token usage of every call."""

    def __init__(self, inner):
        self.inner, self.calls = inner, []
        outer = self

        class _Completions:
            def create(self, **kw):
                t = time.perf_counter()
                r = inner.chat.completions.create(**kw)
                u = getattr(r, "usage", None)
                outer.calls.append({"kind": "chat", "s": time.perf_counter() - t,
                                    "in": getattr(u, "prompt_tokens", 0),
                                    "out": getattr(u, "completion_tokens", 0)})
                return r

        class _Embeddings:
            def create(self, **kw):
                t = time.perf_counter()
                r = inner.embeddings.create(**kw)
                u = getattr(r, "usage", None)
                outer.calls.append({"kind": "embed", "s": time.perf_counter() - t,
                                    "in": getattr(u, "prompt_tokens", 0), "out": 0})
                return r

        self.chat = type("C", (), {"completions": _Completions()})()
        self.embeddings = _Embeddings()
        self.audio = inner.audio


def cleanup(db, reply):
    """Remove the reply and questions a benchmark turn saved."""
    from app.models.models import ChatMessage, Question
    question_ids = [q.id for q in (reply.questions or [])]
    if question_ids:
        db.query(Question).filter(Question.id.in_(question_ids)).delete(synchronize_session=False)
    db.query(ChatMessage).filter(ChatMessage.id == reply.message.id).delete(
        synchronize_session=False)
    db.commit()


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def cost(calls, price_in, price_out, price_embed):
    total = 0.0
    for c in calls:
        if c["kind"] == "embed":
            total += c["in"] * price_embed / 1e6
        else:
            total += c["in"] * price_in / 1e6 + c["out"] * price_out / 1e6
    return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--course-id", required=True)
    ap.add_argument("--runs", type=int, default=3, help="repetitions of each query")
    ap.add_argument("--price-in", type=float, default=0.15, help="$ per 1M chat input tokens")
    ap.add_argument("--price-out", type=float, default=0.60, help="$ per 1M chat output tokens")
    ap.add_argument("--price-embed", type=float, default=0.02, help="$ per 1M embedding tokens")
    ap.add_argument("--out", default="benchmark_results.json")
    a = ap.parse_args()

    metered = MeteredClient(ingestion.openai_client())
    ingestion._client = metered
    store = get_vector_store()
    db = SessionLocal()
    course_uuid = uuid.UUID(a.course_id)
    from app.models.models import Material
    files = [m.filename for m in db.query(Material).filter(Material.course_id == course_uuid,
                                                          Material.status == "ready")]
    if not files:
        raise SystemExit("That course has no ready materials to search")

    retrieval, embed_t, qdrant_t, single, two_call, routing = [], [], [], [], [], []
    for _ in range(a.runs):
        for q in QUERIES:
            # 1) retrieval: embedding + Qdrant search
            t0 = time.perf_counter()
            vec = embed_query(q)
            t1 = time.perf_counter()
            store.search(vec, a.course_id, top_k=6)
            t2 = time.perf_counter()
            embed_t.append(t1 - t0)
            qdrant_t.append(t2 - t1)
            retrieval.append(t2 - t0)

            # 2) the real single-call chat turn, cleaned up afterwards
            metered.calls.clear()
            t0 = time.perf_counter()
            reply = handle_chat_message(a.course_id, q, db)
            elapsed = time.perf_counter() - t0
            cleanup(db, reply)
            calls = list(metered.calls)
            single.append({"s": elapsed, "calls": calls})

            # 3) the alternative design: a separate intent-classification call first
            metered.calls.clear()
            t0 = time.perf_counter()
            metered.chat.completions.create(
                model=settings.llm_model, temperature=0,
                messages=[{"role": "user", "content": CLASSIFIER_PROMPT.format(message=q)}])
            classifier = time.perf_counter() - t0
            two_call.append({"s": elapsed + classifier, "calls": calls + list(metered.calls)})

            # 4) what an LLM file-routing call would add (EduRAG matches filenames instead)
            metered.calls.clear()
            t0 = time.perf_counter()
            metered.chat.completions.create(
                model=settings.llm_model, temperature=0,
                messages=[{"role": "user",
                           "content": ROUTER_PROMPT.format(files=", ".join(files), message=q)}])
            routing.append({"s": time.perf_counter() - t0, "calls": list(metered.calls)})
    db.close()

    def summary(rows):
        secs = [r["s"] for r in rows]
        costs = [cost(r["calls"], a.price_in, a.price_out, a.price_embed) for r in rows]
        return {"p50_s": round(statistics.median(secs), 3), "p95_s": round(pct(secs, 0.95), 3),
                "mean_cost_usd": round(statistics.mean(costs), 6)}

    s1, s2, rt = summary(single), summary(two_call), summary(routing)
    results = {
        "n_turns": len(single),
        "retrieval": {"p50_ms": round(statistics.median(retrieval) * 1000, 1),
                      "p95_ms": round(pct(retrieval, 0.95) * 1000, 1),
                      "embedding_p50_ms": round(statistics.median(embed_t) * 1000, 1),
                      "qdrant_p50_ms": round(statistics.median(qdrant_t) * 1000, 1)},
        "single_call_turn": s1,
        "two_call_turn": s2,
        "llm_router_call_avoided": rt,
        "single_vs_two_call": {
            "latency_saved_p50_pct": round(100 * (1 - s1["p50_s"] / s2["p50_s"]), 1),
            "cost_saved_pct": round(100 * (1 - s1["mean_cost_usd"] / s2["mean_cost_usd"]), 1)
            if s2["mean_cost_usd"] else None},
        "prices_per_million_tokens": {"in": a.price_in, "out": a.price_out,
                                      "embed": a.price_embed},
    }
    Path(a.out).write_text(json.dumps(results, indent=2))
    r = results
    print(f"Turns measured: {r['n_turns']}")
    print(f"Retrieval (embed + Qdrant): p50 {r['retrieval']['p50_ms']} ms, "
          f"p95 {r['retrieval']['p95_ms']} ms (Qdrant alone p50 {r['retrieval']['qdrant_p50_ms']} ms)")
    print(f"Chat turn, single call: p50 {s1['p50_s']} s, p95 {s1['p95_s']} s, "
          f"${s1['mean_cost_usd']:.5f}/turn")
    print(f"Chat turn, two calls:   p50 {s2['p50_s']} s, p95 {s2['p95_s']} s, "
          f"${s2['mean_cost_usd']:.5f}/turn")
    print(f"Single call saves {r['single_vs_two_call']['latency_saved_p50_pct']}% latency (p50) "
          f"and {r['single_vs_two_call']['cost_saved_pct']}% cost per turn")
    print(f"Filename matching avoids an LLM routing call of p50 {rt['p50_s']} s, "
          f"${rt['mean_cost_usd']:.5f}")
    print(f"Saved to {a.out}")


if __name__ == "__main__":
    main()
