"""
api/images.py — Chest X-ray image upload, retrieval, and management.
"""

from typing import List, Optional
from datetime import datetime
import uuid
import os
import io
import logging

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status
from pydantic import BaseModel
from PIL import Image as PILImage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.tables import Image, Project, Prediction, Annotation, User
from core.database import get_async_session
from core.auth import current_active_user, optional_current_user
from services.dicom_service import dicom_to_png_preview, is_dicom_file
from services import storage_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/images", tags=["images"])

STORAGE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "storage"))


# ── Schemas ───────────────────────────────────────────────────────────────────
class ImageResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    storage_path: str
    url: str
    original_name: Optional[str] = None
    width_px: Optional[int] = None
    height_px: Optional[int] = None
    status: str = "pending"
    uploaded_at: Optional[datetime] = None
    confidence: Optional[float] = None
    has_annotation: bool = False

    class Config:
        from_attributes = True


# ── Helpers ───────────────────────────────────────────────────────────────────
def build_image_url(storage_path: str) -> str:
    """Returns accessible URL for the storage path. If DICOM, returns web preview PNG URL."""
    if storage_path.startswith("http://") or storage_path.startswith("https://"):
        return storage_path
    normalized = storage_path.replace("\\", "/").lstrip("/")

    if normalized.lower().endswith((".dcm", ".dicom")):
        return storage_service.get_public_url(f"{normalized}.preview.png")

    return storage_service.get_public_url(normalized)


# ── Routes ────────────────────────────────────────────────────────────────────
@router.get("/detail/{image_id}", response_model=ImageResponse)
async def get_image_detail(
    image_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    current_user: User = Depends(current_active_user),
):
    """
    Get detailed information for a single image.
    """
    stmt = (
        select(Image)
        .join(Project, Project.id == Image.project_id)
        .where(Image.id == image_id, Project.owner_id == current_user.id)
    )
    res = await session.execute(stmt)
    img = res.scalar_one_or_none()
    if not img:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found")

    pred_stmt = select(Prediction).where(Prediction.image_id == img.id).order_by(Prediction.created_at.desc())
    pred_res = await session.execute(pred_stmt)
    pred = pred_res.scalars().first()

    ann_stmt = select(Annotation).where(Annotation.image_id == img.id)
    ann_res = await session.execute(ann_stmt)
    has_ann = ann_res.scalars().first() is not None

    return ImageResponse(
        id=img.id,
        project_id=img.project_id,
        storage_path=img.storage_path,
        url=build_image_url(img.storage_path),
        original_name=img.original_name,
        width_px=img.width_px,
        height_px=img.height_px,
        status=img.status,
        uploaded_at=img.uploaded_at,
        confidence=round(pred.confidence * 100, 1) if pred else None,
        has_annotation=has_ann,
    )


@router.get("/{project_id}", response_model=List[ImageResponse])
async def list_images_for_project(
    project_id: uuid.UUID,
    session: AsyncSession = Depends(get_async_session),
    current_user: Optional[User] = Depends(optional_current_user),
):
    """
    List all chest X-ray images for a specific project/cohort.
    """
    if not current_user:
        return []

    stmt = (
        select(Image)
        .join(Project, Project.id == Image.project_id)
        .where(Image.project_id == project_id, Project.owner_id == current_user.id)
        .order_by(Image.uploaded_at.desc())
    )
    result = await session.execute(stmt)
    images = result.scalars().all()
    if not images:
        return []

    image_ids = [img.id for img in images]

    # Batch fetch latest predictions and annotations to avoid N+1 WAN round-trips
    pred_stmt = (
        select(Prediction)
        .where(Prediction.image_id.in_(image_ids))
        .order_by(Prediction.created_at.desc())
    )
    pred_res = await session.execute(pred_stmt)
    pred_map = {}
    for p in pred_res.scalars().all():
        if p.image_id not in pred_map:
            pred_map[p.image_id] = p

    ann_stmt = select(Annotation.image_id).where(Annotation.image_id.in_(image_ids)).distinct()
    ann_res = await session.execute(ann_stmt)
    ann_set = set(ann_res.scalars().all())

    response = []
    for img in images:
        pred = pred_map.get(img.id)
        has_ann = img.id in ann_set

        response.append(
            ImageResponse(
                id=img.id,
                project_id=img.project_id,
                storage_path=img.storage_path,
                url=build_image_url(img.storage_path),
                original_name=img.original_name,
                width_px=img.width_px,
                height_px=img.height_px,
                status=img.status,
                uploaded_at=img.uploaded_at,
                confidence=round(pred.confidence * 100, 1) if pred else None,
                has_annotation=has_ann,
            )
        )
    return response


@router.post("/upload", response_model=ImageResponse, status_code=status.HTTP_201_CREATED)
async def upload_image(
    project_id: uuid.UUID = Form(...),
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_async_session),
    current_user: User = Depends(current_active_user),
):
    """
    Upload a raw chest X-ray radiograph (PNG/JPG/DICOM).
    Stores file in storage/raw-images/{project_id}/ and inserts DB record.
    """
    # Verify project exists
    proj_stmt = select(Project).where(Project.id == project_id, Project.owner_id == current_user.id)
    proj_res = await session.execute(proj_stmt)
    project = proj_res.scalar_one_or_none()
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project {project_id} not found",
        )

    # Read file content
    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty")

    filename = file.filename or "radiograph.dcm"
    ext = os.path.splitext(filename)[1].lower()

    # Verify DICOM format (Enforce DICOM-only pipeline for Deep Learning U-Net model)
    is_dcm = is_dicom_file(filename, contents)
    preview_bytes: Optional[bytes] = None
    width, height = None, None

    if is_dcm:
        try:
            preview_bytes, width, height, dcm_meta = dicom_to_png_preview(contents)
        except Exception as e:
            logger.error("Failed to parse DICOM: %s", e)
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid DICOM file or corrupted pixel data: {e}",
            )
    else:
        # Fallback for standard PNG/JPG if uploaded in tests/demo
        try:
            with PILImage.open(io.BytesIO(contents)) as pil_img:
                width, height = pil_img.size
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"File is not a valid DICOM radiograph (.dcm / .dicom): {e}",
            )

    # Generate destination path
    safe_name = f"{uuid.uuid4().hex[:12]}_{os.path.basename(filename)}"
    relative_path = f"raw-images/{project_id}/{safe_name}"

    # Write raw file (DICOM / image) to persistent Supabase Storage
    content_type = file.content_type or ("application/dicom" if is_dcm else "image/png")
    storage_service.upload_bytes(relative_path, contents, content_type)

    # If DICOM, also save high-resolution 8-bit PNG canvas preview
    if preview_bytes:
        storage_service.upload_bytes(f"{relative_path}.preview.png", preview_bytes, "image/png")

    # Insert DB record
    image_record = Image(
        project_id=project_id,
        storage_path=relative_path,
        original_name=file.filename or safe_name,
        width_px=width,
        height_px=height,
        status="pending",
        uploaded_by=current_user.id,
    )
    session.add(image_record)
    await session.commit()
    await session.refresh(image_record)

    logger.info("Uploaded image %s (%dx%d) for project %s", image_record.id, width or 0, height or 0, project_id)

    return ImageResponse(
        id=image_record.id,
        project_id=image_record.project_id,
        storage_path=image_record.storage_path,
        url=build_image_url(image_record.storage_path),
        original_name=image_record.original_name,
        width_px=image_record.width_px,
        height_px=image_record.height_px,
        status=image_record.status,
        uploaded_at=image_record.uploaded_at,
        confidence=None,
        has_annotation=False,
    )
