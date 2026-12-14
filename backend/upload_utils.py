from io import BytesIO
import logging
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)


def safe_remove_upload(web_path: Optional[str], upload_root: str = "static/uploads") -> bool:
    """Safely remove a file located strictly inside upload_root."""
    if not web_path or not isinstance(web_path, str):
        return False
    cleaned = web_path.strip().lstrip("/\\")
    if not cleaned:
        return False

    root_resolved = Path(upload_root).resolve()
    candidate = Path(cleaned).resolve()
    try:
        if not candidate.is_relative_to(root_resolved) or candidate == root_resolved:
            logger.warning("Refused to delete path outside %s: %s", upload_root, web_path)
            return False
    except ValueError:
        return False

    if not candidate.exists() or not candidate.is_file():
        return False

    try:
        candidate.unlink()
        return True
    except OSError as exc:
        logger.warning("Failed to remove upload %s: %s", candidate, exc)
        return False


def save_optimized_image(
    content: bytes,
    dest_path: str,
    max_width: int = 1920,
    quality: int = 85,
    optimize_threshold_bytes: int = 500 * 1024,
) -> str:
    """Write image bytes to dest_path, resizing/optimizing large raster images when beneficial."""
    target = Path(dest_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    ext = target.suffix.lower()

    if ext in {".png", ".jpg", ".jpeg", ".webp"} and len(content) > optimize_threshold_bytes:
        try:
            with Image.open(BytesIO(content)) as img:
                img = ImageOps.exif_transpose(img)
                if img.width > max_width:
                    ratio = max_width / float(img.width)
                    new_height = max(1, int(round(img.height * ratio)))
                    img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)

                out = BytesIO()
                if ext == ".png":
                    img.save(out, format="PNG", optimize=True)
                elif ext == ".webp":
                    img.save(out, format="WEBP", quality=quality, method=4)
                else:
                    if img.mode in ("RGBA", "LA", "P"):
                        img = img.convert("RGB")
                    img.save(out, format="JPEG", quality=quality, optimize=True)

                optimized = out.getvalue()
                if optimized and (len(optimized) < len(content) or img.width <= max_width):
                    target.write_bytes(optimized)
                    return str(target)
        except Exception as exc:
            logger.warning("Image optimization fallback for %s: %s", dest_path, exc)

    target.write_bytes(content)
    return str(target)
