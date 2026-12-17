# EduRAG

> A conversational AI study assistant — upload your course materials (PDFs, diagrams, lecture recordings) and chat with them. Ask factual questions, generate Bloom's taxonomy-aware exam questions, and get your answers graded, all grounded in your actual course content with citations.

**Live demo:** https://edu-rag-two.vercel.app/
**Backend API docs:** https://edurag-production-1beb.up.railway.app/docs

---

## What makes this different from ChatGPT

- **Handles full lecture recordings** — ffmpeg splits the audio into 20-minute pieces, Whisper transcribes them with timestamps, and answers cite the time range (e.g. `12:04-15:31`). A 2-hour lecture doesn't fit in a chat context window; here it's indexed once.
- **Reads diagrams and slides** — uploaded images are described by a vision model (including all visible text and labels) so they're searchable like any page.
- **Works from Claude, Cursor and other AI tools** — an [MCP server](#mcp-server) exposes course search, generated questions and the tutor chat to any MCP client.
- **Persistent course library** — upload once, query forever. Your entire semester lives in the vector store.
- **Every answer is cited** — responses trace back to a specific page number in your actual materials. No hallucination without a source.
- **Three conversational modes in one chat** — ask factual questions, generate exam questions, and get your answers graded, all in the same thread.
- **Bloom's taxonomy awareness** — the system infers difficulty from your language ("hard MCQs", "simple questions") and maps it to Bloom's levels 1–6 automatically.

---

## Demo

**Factual Q&A:**
> "What is Newton's first law?"
→ Direct answer grounded in your lecture notes, with page citation.

**Question generation:**
> "Generate 5 hard MCQs on bitmap indexes"
→ 5 structured MCQs at Bloom's levels 5–6, each with options, correct answer, explanation, and source citation.

**Answer grading:**
> "My answer to question 2 is B"
→ "Correct! Bitmap indexes are ideal for low-cardinality columns because..."

---

## Tech stack

| Layer | Technology | Why |
|---|---|---|
| Frontend | Next.js 14 + Tailwind CSS | App Router, TypeScript, fast iteration |
| Backend API | FastAPI | Async, Python-native, auto-generates /docs |
| Vector store | Qdrant | Self-hostable, first-class metadata filtering |
| Relational DB | PostgreSQL | Courses, materials, questions, chat history |
| Embeddings | OpenAI text-embedding-3-small | Best cost/quality ratio, 1536 dimensions |
| LLM | GPT-4o-mini | Fast, cheap, structured JSON output |
| PDF parsing | PyMuPDF | Page-by-page text extraction with page numbers |
| Lecture recordings | ffmpeg + Whisper | Timestamped transcripts, any length (split under Whisper's 25 MB limit) |
| Diagrams | GPT-4o-mini vision | Searchable descriptions of images, including their text |
| AI tool access | MCP (Python SDK) | Course search and tutor chat for Claude Desktop, Claude Code, Cursor |
| Deployment | Railway (backend) + Vercel (frontend) + Qdrant Cloud | |

---

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                        INGESTION                            │
│                                                             │
│  PDF upload → PyMuPDF → token-aware chunks (500 tok, 50     │
│  overlap) → OpenAI embeddings → Qdrant vector store         │
│  Video/audio → ffmpeg (20-min mono pieces) → Whisper with   │
│  timestamps → time-range chunks → embeddings → Qdrant       │
│  Image → vision-model description → embeddings → Qdrant     │
│                                                             │
│  Each chunk stores: text, course_id, material_id,           │
│  page_number, location, filename                            │
└─────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────┐
│                      CHAT SERVICE                           │
│                                                             │
│  1. Fetch last 10 messages (conversation memory)            │
│  2. Heuristic material matching (whole-word filename match) │
│  3. Embed user query → cosine similarity search in Qdrant   │
│     (filtered by course_id + optional material_id)          │
│  4. One LLM call: history + chunks + query → structured     │
│     JSON response (answer / questions / grading)            │
│  5. Save ChatMessage + Questions to Postgres                │
└─────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────┐
│                       FRONTEND                              │
│                                                             │
│  Course dashboard → Course chat page                        │
│  Sidebar: upload materials, see processing status           │
│  Chat: user bubbles (right) + AI bubbles (left)             │
│  Question cards: Bloom badge + difficulty + MCQ options +   │
│  source citation + reveal answer toggle                     │
└─────────────────────────────────────────────────────────────┘
```

---

## Key technical decisions

**1. Token-based chunking, not character-based**

Embedding models have token limits (8,192 for text-embedding-3-small), not character limits. Character splitting can silently produce oversized chunks that get truncated mid-sentence, destroying semantic coherence. We count tokens via `tiktoken` before chunking, ensuring every chunk fits within the model's limit.

**2. Course-scoped vector retrieval**

Every Qdrant search filters by `course_id` as a hard constraint before running cosine similarity. This means a question about Course A never accidentally pulls chunks from Course B — critical for correctness at scale, and a prerequisite for multi-user support.

**3. Heuristic material matching over a second LLM call**

When a user says "generate questions from lecture 5", we match the message against material filenames instead of making a dedicated LLM routing call. Matching uses whole words, understands numbered references ("lecture 5", "lec05", "ch. 3"), ignores generic filename words like "notes" or "slides", and needs clear evidence: one shared topic word isn't enough, and ties count as ambiguous. Anything uncertain, or a file with nothing relevant, falls back to course-wide search. This removes an LLM call per message (`scripts/benchmark.py` measures how much it saves).

**4. One LLM call per chat turn**

Rather than separate calls for intent classification, retrieval, and generation, a single comprehensive prompt handles all three conversational modes (answer / generate / grade) based on conversation context. The LLM returns a discriminated JSON object (`message_type: "text" | "questions"`).

**5. Background ingestion with session-scoped DB sessions**

PDF ingestion runs as a FastAPI BackgroundTask with its own `SessionLocal()` database session — not the request's `Depends(get_db)` session, which closes when the HTTP response returns. This prevents a subtle "closed session" bug that would leave materials stuck in processing status indefinitely.

**6. Normalized question storage**

Generated questions are stored in a dedicated `questions` table linked to `chat_messages` via `chat_message_id`, rather than as JSON blobs inside the message content. This enables independent queries ("all MCQs for this course", "filter by Bloom level") without deserializing chat history.

---

## Data model

```
courses
  └── materials (PDFs, videos, images — ingested into Qdrant)
  └── chat_messages (conversation history, role: user/assistant)
        └── questions (generated exam questions, linked to chat_message)

Qdrant collection: examgpt_chunks
  Each point: { vector: [1536 floats], payload: { course_id, material_id,
               filename, location, page_number, text, source_type } }
```

---

## Local setup

### Prerequisites
- Python 3.12
- Node.js 18+
- Docker Desktop

### 1. Clone and start infrastructure

```bash
git clone https://github.com/YOUR_USERNAME/EduRAG.git
cd EduRAG
docker-compose up -d
```

This starts Postgres (port 5432) and Qdrant (port 6333). Lecture recordings also need `ffmpeg` installed locally (`brew install ffmpeg` / `apt install ffmpeg`).

### 2. Backend

```bash
cd backend
python -m venv venv
source venv/bin/activate    # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
# Fill in OPENAI_API_KEY

uvicorn app.main:app --reload
```

API explorer at `http://localhost:8000/docs`

### 3. Frontend

```bash
cd frontend
npm install
npm run dev
```

App at `http://localhost:3000`

### 4. Environment variables

| Variable | Description | Default |
|---|---|---|
| `OPENAI_API_KEY` | OpenAI API key (required) | — |
| `DATABASE_URL` | Postgres connection string | `postgresql://edurag:edurag@localhost:5432/edurag` |
| `QDRANT_URL` | Qdrant instance URL | `http://localhost:6333` |
| `QDRANT_API_KEY` | Qdrant API key (empty for local) | `""` |
| `CORS_ORIGINS` | Comma-separated browser origins allowed to call the API | localhost:3000 + the Vercel app |
| `ADMIN_API_KEY` | If set, DELETE endpoints require `X-Admin-Key` | empty (open) |
| `CHAT_RATE_LIMIT_PER_MINUTE` / `UPLOAD_RATE_LIMIT_PER_MINUTE` | Per-client limits on the endpoints that spend OpenAI credits | 20 / 5 |
| `MAX_UPLOAD_MB` / `MAX_DOCUMENT_MB` | Size limits for recordings / documents and images | 500 / 50 |

---

## API reference

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/v1/courses/` | Create a course |
| `GET` | `/api/v1/courses/` | List all courses |
| `POST` | `/api/v1/courses/{id}/materials/` | Upload a file (PDF, image, video, audio) |
| `DELETE` | `/api/v1/courses/{id}/materials/{material_id}` | Delete a file and its indexed chunks (admin key) |
| `GET` | `/api/v1/courses/{id}/materials/` | List materials + processing status |
| `POST` | `/api/v1/courses/{id}/chat/` | Send a chat message |
| `GET` | `/api/v1/courses/{id}/chat/` | Get conversation history |
| `GET` | `/api/v1/questions/course/{id}` | Get all generated questions for a course |

---

## Deployment

| Service | Platform | Notes |
|---|---|---|
| Frontend | Vercel | Set `NEXT_PUBLIC_API_URL` env var to Railway URL |
| Backend | Railway | Set root directory to `backend`, add the Postgres plugin. `railpack.json` (or `nixpacks.toml` on the older builder) installs ffmpeg; `.python-version` pins Python 3.12. Set `ADMIN_API_KEY` and `CORS_ORIGINS`. |
| Vector store | Qdrant Cloud | Free tier (1GB), set `QDRANT_URL` + `QDRANT_API_KEY` |

---

## MCP server

`backend/mcp_server.py` exposes EduRAG to any [Model Context Protocol](https://modelcontextprotocol.io) client, using the same services as the REST API.

| Tool | What it does |
|---|---|
| `list_courses` | Courses and how many materials are ready |
| `list_materials` | A course's files and their processing status |
| `search_course_materials` | Course-scoped semantic search; returns passages with filename + page or time-range citations |
| `get_generated_questions` | Saved exam questions, filterable by difficulty or Bloom level |
| `chat_with_course` | The full tutor: answers, question generation and grading, saved to the course history |

`search_course_materials` returns passages, not a generated answer: the client's own model reasons over them, which saves an LLM call and keeps every claim traceable. Every tool is scoped to a `course_id`, and `MCP_ALLOWED_COURSES` can restrict which courses a deployment exposes.

**Claude Desktop (local, stdio)** — add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "edurag": {
      "command": "/path/to/EduRAG/backend/venv/bin/python",
      "args": ["/path/to/EduRAG/backend/mcp_server.py"],
      "env": {"DATABASE_URL": "postgresql://edurag:edurag@localhost:5432/edurag",
              "QDRANT_URL": "http://localhost:6333", "OPENAI_API_KEY": "sk-..."}
    }
  }
}
```

**Remote (streamable HTTP)** — `MCP_API_KEY=... python mcp_server.py --http --port 8001` serves `/mcp`; clients send `Authorization: Bearer <MCP_API_KEY>`.

---

## Tests and benchmark

```bash
cd backend
pip install -r requirements-dev.txt
pytest                                            # 30 tests, no API keys or services needed
TEST_DATABASE_URL=postgresql://... pytest         # same suite against Postgres
```

The suite runs the real API with SQLite (or Postgres), an in-process Qdrant and a fake OpenAI client. It covers PDF, image and video ingestion (with real ffmpeg), cited answers, question storage edge cases, deletes removing indexed chunks, admin keys, rate limits, upload limits, CORS, and every MCP tool over a real MCP client session.

`scripts/benchmark.py --course-id <uuid>` measures retrieval latency (embedding + Qdrant, p50/p95), end-to-end chat latency and cost per turn, and compares the single-call design with an intent-classifier + generation design on the same queries. It uses your OpenAI key and cleans up the chat turns it creates.

---

## Known limitations

- Scanned/image-only PDFs are not OCR'd — status shows `no_text_found` (upload pages as images instead to have them described).
- Chat memory is limited to the last 10 messages.
- Material matching is heuristic — vague references like "the video" fall back to course-wide search.
- Switching embedding models requires re-indexing all materials.
- There are no user accounts: anyone with the URL can see and use every course. Rate limits, size limits and an admin key for deletes protect the public demo, and the in-memory rate limiter assumes a single API instance.
- Uploaded files live on the server's local disk, which is ephemeral on Railway (indexed chunks in Qdrant and Postgres records persist).
