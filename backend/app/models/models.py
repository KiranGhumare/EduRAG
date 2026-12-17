import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import relationship

from app.db.session import Base

# Generic Uuid maps to Postgres' native UUID type (same as before) and also works on
# SQLite, which the test suite uses.


class Course(Base):
    __tablename__ = "courses"

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    materials = relationship("Material", back_populates="course", cascade="all, delete-orphan")
    questions = relationship("Question", back_populates="course", cascade="all, delete-orphan")
    chat_messages = relationship("ChatMessage", back_populates="course",
                                 cascade="all, delete-orphan", order_by="ChatMessage.created_at")


class Material(Base):
    __tablename__ = "materials"

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    course_id = Column(Uuid, ForeignKey("courses.id"), nullable=False)
    filename = Column(String(255), nullable=False)
    source_type = Column(String(20), nullable=False)
    storage_path = Column(String(512), nullable=False)
    status = Column(String(20), default="pending")
    chunk_count = Column(Integer, default=0)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    course = relationship("Course", back_populates="materials")


class Question(Base):
    __tablename__ = "questions"

    id = Column(Uuid, primary_key=True, nullable=False, default=uuid.uuid4)
    course_id = Column(Uuid, ForeignKey("courses.id"), nullable=False)
    question_text = Column(Text, nullable=False)
    question_type = Column(Text, nullable=False)
    bloom_level = Column(Integer, nullable=False)
    difficulty = Column(String(10), nullable=False)
    # SET NULL: deleting a material keeps the questions generated from it
    source_material_id = Column(Uuid, ForeignKey("materials.id", ondelete="SET NULL"),
                                nullable=True)
    source_location = Column(String(255), nullable=True)
    source_excerpt = Column(Text, nullable=True)

    option_a = Column(Text, nullable=True)
    option_b = Column(Text, nullable=True)
    option_c = Column(Text, nullable=True)
    option_d = Column(Text, nullable=True)
    correct_answer = Column(String(1), nullable=True)
    explanation = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.now)
    chat_message_id = Column(Uuid, ForeignKey("chat_messages.id"), nullable=True)
    course = relationship("Course", back_populates="questions")
    material = relationship("Material")


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    course_id = Column(Uuid, ForeignKey("courses.id"), nullable=False)
    role = Column(String(20), nullable=False)
    content = Column(Text, nullable=False)
    message_type = Column(String(20), default="text")
    source_location = Column(String(255), nullable=True)
    source_excerpt = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now)

    course = relationship("Course", back_populates="chat_messages")
