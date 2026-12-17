from typing import Optional
from uuid import UUID
from pydantic import BaseModel, Field, field_validator
from datetime import datetime

class CourseCreate(BaseModel):
    name: str 
    description: Optional[str] = None

class CourseOut(BaseModel):
    id: UUID
    name: str
    description: Optional[str]

    class Config:
        from_attributes = True


class MaterialOut(BaseModel):
    id: UUID
    course_id: UUID
    filename: str
    source_type: str
    status: str
    chunk_count: int
    error: Optional[str] = None

    class Config:
        from_attributes = True


class GenerateQuestionsRequest(BaseModel):
    course_id: UUID
    num_questions: int = 10
    question_type: str = "mcq"
    difficulty: str = "mixed"
    topic_focus: Optional[str] = None


class QuestionOut(BaseModel):
    id: UUID
    question_text: str
    chat_message_id: Optional[UUID] = None
    question_type: str
    bloom_level: int
    difficulty: str
    source_location: Optional[str]
    source_excerpt: Optional[str]
    option_a: Optional[str]
    option_b: Optional[str]
    option_c: Optional[str]
    option_d: Optional[str]
    correct_answer: Optional[str]
    explanation: Optional[str]

    class Config:
        from_attributes = True

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)

class ChatMessageOut(BaseModel):
    id: UUID
    role: str
    content: str
    message_type: str
    created_at: datetime

    class Config:
        from_attributes = True

class ChatResponse(BaseModel):
    message: ChatMessageOut
    questions: Optional[list[QuestionOut]] = None

def _clip(value: Optional[str], limit: int) -> Optional[str]:
    if value is None:
        return None
    value = str(value).strip()
    return value[:limit] if value else None


class LLMQuestionOutput(BaseModel):
    """What the LLM returns for one generated question. Validators normalize the fields so
    an unexpected value can't violate a database constraint and fail the whole turn."""
    question_text: str
    question_type: str = "short_answer"
    bloom_level: int = 2
    difficulty: str = "medium"
    option_a: Optional[str] = None
    option_b: Optional[str] = None
    option_c: Optional[str] = None
    option_d: Optional[str] = None
    correct_answer: Optional[str] = None
    explanation: Optional[str] = None
    source_location: Optional[str] = None
    source_excerpt: Optional[str] = None

    @field_validator("question_type", mode="before")
    @classmethod
    def _type(cls, v):
        return "mcq" if str(v or "").strip().lower() in ("mcq", "multiple_choice",
                                                          "multiple choice") else "short_answer"

    @field_validator("bloom_level", mode="before")
    @classmethod
    def _bloom(cls, v):
        try:
            return min(6, max(1, int(v)))
        except (TypeError, ValueError):
            return 2

    @field_validator("difficulty", mode="before")
    @classmethod
    def _difficulty(cls, v):
        v = str(v or "").strip().lower()
        return v if v in ("easy", "medium", "hard") else "medium"

    @field_validator("correct_answer", mode="before")
    @classmethod
    def _answer(cls, v):
        v = str(v or "").strip().upper()[:1]
        return v if v in ("A", "B", "C", "D") else None

    @field_validator("source_location", mode="before")
    @classmethod
    def _location(cls, v):
        return _clip(v, 255)


class LLMChatOutput(BaseModel):
    content: str
    message_type: str = "text"
    source_location: Optional[str] = None
    source_excerpt: Optional[str] = None
    questions: Optional[list[LLMQuestionOutput]] = None

    @field_validator("message_type", mode="before")
    @classmethod
    def _message_type(cls, v):
        return "questions" if str(v or "").strip().lower() == "questions" else "text"

    @field_validator("source_location", mode="before")
    @classmethod
    def _location(cls, v):
        return _clip(v, 255)
