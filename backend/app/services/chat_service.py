"""
Chat service — handles a single turn of conversation.

For each user message:
1. Retrieve recent chat history (for conversational context)
2. Identify referenced material (if any) and retrieve relevant chunks from Qdrant
3. Build one prompt: history+retrieved chunks+user message+instructions
4. Call the LLM: it decides whether to answer, generate questions, or grade
5. Parse the response, save it, return it
"""

import json
import re
import uuid

from pydantic import ValidationError

from app.core.config import settings
from app.models.models import ChatMessage, Material, Question
from app.schemas.schemas import (
    ChatResponse,
    ChatMessageOut,
    QuestionOut,
    LLMChatOutput,
)
from app.services.ingestion import openai_client
from app.services.vector_store import get_vector_store

HISTORY_LIMIT = 10
TOP_K = 6


def embed_query(text: str) -> list[float]:
    response = openai_client().embeddings.create(
        model=settings.embedding_model,
        input=[text],
    )
    return response.data[0].embedding


# Words that appear in many filenames and say nothing about which file is meant.
GENERIC_WORDS = {
    "lecture", "lec", "notes", "note", "slides", "slide", "chapter", "ch", "week", "module",
    "unit", "part", "final", "midterm", "exam", "review", "pdf", "video", "recording",
    "the", "and", "for", "with", "intro", "introduction", "class", "course", "homework",
    "hw", "assignment", "lab", "copy", "new", "draft", "file", "doc", "document",
}
# Words that, followed by a number, name a specific file ("lecture 5", "ch3", "week 10").
NUMBERED_WORDS = {"lecture": "lecture", "lec": "lecture", "chapter": "chapter",
                  "ch": "chapter", "week": "week", "module": "module", "unit": "unit",
                  "part": "part", "homework": "homework", "hw": "homework", "lab": "lab",
                  "assignment": "assignment"}


def _tokens(text: str) -> list[str]:
    """Lowercase words and numbers; "Lecture5_BitmapIndexes" -> lecture, 5, bitmap, indexes."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)          # split camelCase
    text = re.sub(r"(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])", " ", text)
    return re.findall(r"[a-z0-9]+", text.lower())


def _numbered_refs(tokens: list[str]) -> set[tuple[str, str]]:
    return {(NUMBERED_WORDS[w], n.lstrip("0") or "0")
            for w, n in zip(tokens, tokens[1:]) if w in NUMBERED_WORDS and n.isdigit()}


def _match_score(user_message: str, filename: str) -> int:
    stem = filename.rsplit(".", 1)[0]
    name_tokens, msg_tokens = _tokens(stem), _tokens(user_message)
    score = 0
    # Full filename mentioned ("lecture5_bitmap" / "lecture 5 bitmap")
    if len(name_tokens) > 1 and " ".join(name_tokens) in " ".join(msg_tokens):
        score += 3
    # Same numbered reference ("lecture 5" vs lecture5.pdf)
    if _numbered_refs(name_tokens) & _numbered_refs(msg_tokens):
        score += 2
    # Distinctive whole words shared with the filename
    distinctive = {t for t in name_tokens
                   if len(t) > 2 and not t.isdigit() and t not in GENERIC_WORDS}
    score += len(distinctive & set(msg_tokens))
    return score


def find_referenced_material(user_message: str, materials: list[Material]) -> Material | None:
    """Return the file the student is clearly referring to, or None.

    Matches whole words only (the old substring match made "lecture_notes.pdf" match any
    message containing "notes", and "art" match inside "start"). A single shared topic word
    isn't enough evidence to restrict retrieval to one file, and ties are treated as
    ambiguous; both fall back to course-wide search."""
    scored = sorted(((_match_score(user_message, m.filename), i, m)
                     for i, m in enumerate(materials)), key=lambda x: (-x[0], x[1]))
    if not scored or scored[0][0] < 2:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][2]


def retrieve_chunks(course_id: str, query: str, material: Material | None,
                    top_k: int = TOP_K) -> list[dict]:
    store = get_vector_store()
    query_vector = embed_query(query)
    if material is not None:
        chunks = store.search(query_vector=query_vector, course_id=course_id, top_k=top_k,
                              material_id=str(material.id))
        if chunks:
            return chunks
    # No clear file reference, or that file had nothing relevant: search the whole course.
    return store.search(query_vector=query_vector, course_id=course_id, top_k=top_k)


def build_prompt(
    history: list[ChatMessage],
    chunks: list[dict],
    user_message: str,
    db,
) -> str:
    history_lines = []
    for msg in history:
        if msg.role == "user":
            history_lines.append(f"USER: {msg.content}")
        elif msg.message_type == "questions":
            # Fetch the actual questions linked to this message
            questions = db.query(Question).filter(
                Question.chat_message_id == msg.id
            ).all()
            question_text = msg.content + "\n"
            for i, q in enumerate(questions, 1):
                question_text += f"\nQ{i}: {q.question_text}"
                if q.question_type == "mcq":
                    question_text += f"\n  A) {q.option_a}"
                    question_text += f"\n  B) {q.option_b}"
                    question_text += f"\n  C) {q.option_c}"
                    question_text += f"\n  D) {q.option_d}"
                    question_text += f"\n  Correct: {q.correct_answer}"
                    question_text += f"\n  Explanation: {q.explanation}"
            history_lines.append(f"ASSISTANT: {question_text}")
        else:
            history_lines.append(f"ASSISTANT: {msg.content}")

    history_text = "\n".join(history_lines) or "(no previous messages)"

    context_text = "\n\n---\n\n".join(
        f"[Source: {c['filename']}, {c['location']}]\n{c['text']}"
        for c in chunks
    ) or "(no relevant materials found)"

    return f"""You are a helpful teaching assistant for a course...
    
CONVERSATION HISTORY:
{history_text}

RELEVANT COURSE MATERIAL:
{context_text}

STUDENT'S NEW MESSAGE:
{user_message}

INSTRUCTIONS:
Decide which of these the student is doing, and respond accordingly:

1. ASKING A FACTUAL QUESTION (e.g. "What is Newton's first law?")
   -> Answer directly and clearly, using ONLY the course material above.
   -> Set message_type to "text".
   -> Include source_location and source_excerpt from the chunk you used.

2. REQUESTING GENERATED QUESTIONS (e.g. "Generate 5 hard MCQs on thermodynamics")
   -> Determine Bloom's Taxonomy level(s) from any difficulty words used:
      "easy"/"simple" -> Bloom 1-2, "medium" -> Bloom 3-4, "hard"/"difficult" -> Bloom 5-6.
      If no difficulty is mentioned, use a mixed spread.
   -> Set message_type to "questions".
   -> content should be a short intro like "Here are 5 questions on thermodynamics:"
   -> Include a "questions" array.

3. ANSWERING A PREVIOUSLY GENERATED QUESTION (e.g. "my answer is B")
   -> Look at the conversation history to find the question being answered.
   -> Grade it: say whether it's correct, and explain why.
   -> Set message_type to "text".

RULES:
- Never invent information not present in the course material.
- If the course material doesn't cover the topic, say so honestly.
- Keep "content" conversational and concise.

Return ONLY a JSON object with this EXACT structure (no markdown fences, no preamble):

{{
  "content": "...",
  "message_type": "text" or "questions",
  "source_location": "..." or null,
  "source_excerpt": "..." or null,
  "questions": null OR [
    {{
      "question_text": "...",
      "question_type": "mcq" or "short_answer",
      "bloom_level": <integer 1-6>,
      "difficulty": "easy" or "medium" or "hard",
      "option_a": "..." or null,
      "option_b": "..." or null,
      "option_c": "..." or null,
      "option_d": "..." or null,
      "correct_answer": "A" or "B" or "C" or "D" or null,
      "explanation": "...",
      "source_location": "...",
      "source_excerpt": "..."
    }}
  ]
}}

For "text" responses (modes 1 and 3), "questions" must be null.
For "questions" responses (mode 2), "option_a"-"option_d" and "correct_answer" are null for short_answer questions."""


def handle_chat_message(course_id: str, user_message: str, db,
                        exclude_message_id=None) -> ChatResponse:
    # Step 1: recent history (without the message being answered: it's added separately
    # as STUDENT'S NEW MESSAGE, and including it twice confused the mode detection)
    course_uuid = uuid.UUID(str(course_id))
    query = db.query(ChatMessage).filter(ChatMessage.course_id == course_uuid)
    if exclude_message_id is not None:
        query = query.filter(ChatMessage.id != exclude_message_id)
    history = (
        query.order_by(ChatMessage.created_at.desc())
        .limit(HISTORY_LIMIT)
        .all()
    )
    history = list(reversed(history))

    # Step 2: identify referenced material, then retrieve chunks
    materials = (
        db.query(Material)
        .filter(Material.course_id == course_uuid, Material.status == "ready")
        .all()
    )
    referenced_material = find_referenced_material(user_message, materials)

    chunks = retrieve_chunks(str(course_id), user_message, referenced_material)

    # Step 3: build prompt
    prompt = build_prompt(history, chunks, user_message, db)

    # Step 4: call the LLM
    response = openai_client().chat.completions.create(
        model=settings.llm_model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.5,
        response_format={"type": "json_object"},
    )
    raw_text = response.choices[0].message.content

    # Step 5: parse, save, return
    try:
        raw = json.loads(raw_text)
        parsed = LLMChatOutput(**raw)
    except (json.JSONDecodeError, ValidationError):
        parsed = LLMChatOutput(
            content="Sorry, I had trouble processing that. Could you rephrase?",
            message_type="text",
        )

    assistant_message = ChatMessage(
        id=uuid.uuid4(),
        course_id=course_uuid,
        role="assistant",
        content=parsed.content,
        message_type=parsed.message_type,
        source_location=parsed.source_location,
        source_excerpt=parsed.source_excerpt,
    )
    db.add(assistant_message)

    # The reply and its questions are committed together, so a failure can't leave a
    # reply without its questions.
    saved_questions = []
    if parsed.message_type == "questions" and parsed.questions:
        material_id = referenced_material.id if referenced_material else (
            uuid.UUID(chunks[0]["material_id"]) if chunks and chunks[0]["material_id"] else None
        )
        for q in parsed.questions:
            question = Question(
                course_id=course_uuid,
                chat_message_id=assistant_message.id,
                source_material_id=material_id,
                question_text=q.question_text,
                question_type=q.question_type,
                bloom_level=q.bloom_level,
                difficulty=q.difficulty,
                option_a=q.option_a,
                option_b=q.option_b,
                option_c=q.option_c,
                option_d=q.option_d,
                correct_answer=q.correct_answer,
                explanation=q.explanation,
                source_location=q.source_location,
                source_excerpt=q.source_excerpt,
            )
            db.add(question)
            saved_questions.append(question)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(assistant_message)
    for q in saved_questions:
        db.refresh(q)

    return ChatResponse(
        message=ChatMessageOut.model_validate(assistant_message),
        questions=[QuestionOut.model_validate(q) for q in saved_questions] or None,
    )