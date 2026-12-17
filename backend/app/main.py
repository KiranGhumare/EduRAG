from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import courses, materials, questions, chat
from app.core.config import settings
from app.db.migrations import upgrade
from app.db.session import Base, engine

Base.metadata.create_all(bind=engine)
upgrade(engine)  # bring databases created by older versions up to date

app = FastAPI(
    title = "EduRAG API",
    description = "RAG-powered exam question generator from course materials",
    version = "0.1.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,  # browsers may only call the API from these
    allow_credentials=False,                  # the API uses no cookies
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "X-Admin-Key"],
)

app.include_router(courses.router, prefix="/api/v1")
app.include_router(materials.router, prefix="/api/v1")
app.include_router(questions.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")


@app.get("/health")
def health():
    return {"status": "ok"}