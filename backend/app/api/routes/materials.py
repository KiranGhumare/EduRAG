import os
import uuid
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import require_admin, upload_limiter
from app.db.session import SessionLocal, get_db
from app.models.models import Course, Material, Question
from app.schemas.schemas import MaterialOut
from app.services.ingestion import INGESTERS, IngestionError
from app.services.vector_store import get_vector_store

router = APIRouter(prefix="/courses/{course_id}/materials", tags=["materials"])

UPLOAD_DIR = Path(settings.upload_dir)
UPLOAD_DIR.mkdir(exist_ok=True)

ALLOWED_TYPES = {
    "application/pdf": "pdf",
    "image/png": "diagram",
    "image/jpeg": "diagram",
    "image/jpg": "diagram",
    "image/webp": "diagram",
    "video/mp4": "video",
    "video/quicktime": "video",
    "video/webm": "video",
    "audio/mpeg": "audio",
    "audio/mp4": "audio",
    "audio/x-m4a": "audio",
    "audio/wav": "audio",
    "audio/x-wav": "audio",
}
# Browsers sometimes send a generic or empty content type; fall back to the extension.
EXTENSION_TYPES = {
    ".pdf": "pdf", ".png": "diagram", ".jpg": "diagram", ".jpeg": "diagram",
    ".webp": "diagram", ".mp4": "video", ".mov": "video", ".webm": "video",
    ".mp3": "audio", ".m4a": "audio", ".wav": "audio",
}


def process_material(material_id: str, file_path: str, source_type: str,
                     course_id: str, filename: str):
    """Background task with its own DB session, independent of the request's session."""
    db = SessionLocal()
    material = None
    try:
        material = db.query(Material).filter(Material.id == uuid.UUID(material_id)).first()
        if not material:
            return
        material.status = "processing"
        db.commit()

        chunk_count = INGESTERS[source_type](file_path, material_id, course_id, filename)

        material.status = "ready" if chunk_count > 0 else "no_text_found"
        material.chunk_count = chunk_count
        db.commit()
    except Exception as e:  # report the failure on the material instead of losing it
        print(f"INGESTION ERROR for material {material_id}: {e}")
        db.rollback()
        if material is not None:
            material.status = "error"
            material.error = str(e) if isinstance(e, IngestionError) else "processing failed"
            db.commit()
    finally:
        db.close()


def _source_type(file: UploadFile) -> str:
    source_type = ALLOWED_TYPES.get(file.content_type or "")
    if not source_type:
        source_type = EXTENSION_TYPES.get(Path(file.filename or "").suffix.lower())
    if not source_type:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {file.content_type}. "
                   "Allowed: PDF, PNG/JPEG/WebP images, MP4/MOV/WebM video, MP3/M4A/WAV audio",
        )
    return source_type


def _save_upload(file: UploadFile, path: str, max_bytes: int) -> None:
    """Stream to disk, aborting as soon as the size limit is exceeded."""
    written = 0
    try:
        with open(path, "wb") as out:
            while chunk := file.file.read(1024 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(status_code=413,
                                        detail=f"File too large (limit {max_bytes // 2**20} MB)")
                out.write(chunk)
    except HTTPException:
        os.remove(path)
        raise


# Sync handler on purpose: FastAPI runs it in a worker thread, so the blocking file copy
# and database calls don't stall the event loop for other requests.
@router.post("/", response_model=MaterialOut, status_code=202,
             dependencies=[Depends(upload_limiter)])
def upload_material(
    course_id: UUID,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    source_type = _source_type(file)
    limit_mb = settings.max_upload_mb if source_type in ("video", "audio") \
        else settings.max_document_mb

    material_id = str(uuid.uuid4())
    storage_path = str(UPLOAD_DIR / f"{material_id}{Path(file.filename or '').suffix}")
    _save_upload(file, storage_path, limit_mb * 2**20)

    material = Material(
        id=uuid.UUID(material_id),
        course_id=course_id,
        filename=file.filename,
        source_type=source_type,
        storage_path=storage_path,
        status="pending",
    )
    db.add(material)
    db.commit()
    db.refresh(material)

    background_tasks.add_task(
        process_material,
        material_id=material_id,
        file_path=storage_path,
        source_type=source_type,
        course_id=str(course_id),
        filename=file.filename,
    )
    return material


@router.get("/", response_model=list[MaterialOut])
def list_materials(course_id: UUID, db: Session = Depends(get_db)):
    return (
        db.query(Material)
        .filter(Material.course_id == course_id)
        .order_by(Material.created_at.desc())
        .all()
    )


@router.delete("/{material_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_material(course_id: UUID, material_id: UUID, db: Session = Depends(get_db)):
    material = db.query(Material).filter(
        Material.id == material_id,
        Material.course_id == course_id,
    ).first()
    if not material:
        raise HTTPException(status_code=404, detail="Material not found")

    # Remove its chunks so answers can no longer cite a deleted file.
    get_vector_store().delete_by_material(str(material_id))
    # Keep questions generated from it, but detach them (works on old schemas too).
    db.query(Question).filter(Question.source_material_id == material_id).update(
        {Question.source_material_id: None}, synchronize_session=False)
    if os.path.exists(material.storage_path):
        os.remove(material.storage_path)
    db.delete(material)
    db.commit()
