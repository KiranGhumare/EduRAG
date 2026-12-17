from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: str
    database_url: str
    qdrant_url: str = "http://localhost:6333"   # ":memory:" runs an in-process Qdrant (tests)
    qdrant_api_key: str = ""
    environment: str = "development"

    # Retrieval / generation
    chunk_size: int = 500
    chunk_overlap: int = 50
    qdrant_collection: str = "edurag_chunks"
    embedding_model: str = "text-embedding-3-small"
    llm_model: str = "gpt-4o-mini"
    vision_model: str = "gpt-4o-mini"
    transcription_model: str = "whisper-1"

    # Security and abuse limits for the public deployment
    cors_origins: str = "http://localhost:3000,https://edu-rag-two.vercel.app"  # comma-separated
    admin_api_key: str = ""          # if set, DELETE endpoints require header X-Admin-Key
    chat_rate_limit_per_minute: int = 20
    upload_rate_limit_per_minute: int = 5
    max_upload_mb: int = 500         # videos can be large; PDFs/images are capped lower
    max_document_mb: int = 50
    upload_dir: str = "uploads"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
