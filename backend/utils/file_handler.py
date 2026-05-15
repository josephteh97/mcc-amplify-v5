"""
File Handling Utilities
"""

import aiofiles
from pathlib import Path
from fastapi import UploadFile
from loguru import logger

_CHUNK_SIZE = 1024 * 1024   # 1 MB — keeps peak RAM from doubling for large uploads
_PDF_MAGIC  = b"%PDF"


async def _stream_to_disk(file: UploadFile, dest: Path) -> Path:
    """Stream an UploadFile to ``dest`` in 1 MB chunks and validate the
    %PDF magic-byte header. Caller is responsible for the parent directory
    and any rollback above this single-file granularity."""
    async with aiofiles.open(dest, "wb") as out_file:
        while True:
            chunk = await file.read(_CHUNK_SIZE)
            if not chunk:
                break
            await out_file.write(chunk)
    with open(dest, "rb") as f:
        header = f.read(4)
    if header != _PDF_MAGIC:
        dest.unlink(missing_ok=True)
        raise ValueError(
            f"{file.filename!r} is not a valid PDF (got: {header!r})."
        )
    logger.info(f"Saved {file.filename} → {dest} ({dest.stat().st_size:,} bytes)")
    return dest


async def save_storey_uploads(
    files: list[UploadFile],
    job_id: str,
) -> dict[str, Path]:
    """Save a v5 storey batch under data/uploads/{job_id}/.

    Files land at their original basename so the storey-filename parser
    can recover the -NN suffix downstream. Batch size is variable —
    -00 plus any number of enlarged pages. On any failure mid-batch,
    every already-saved file is removed and the job dir cleaned up.
    """
    job_dir = Path("data/uploads") / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, Path] = {}
    try:
        for file in files:
            dest = job_dir / Path(file.filename).name
            saved[file.filename] = await _stream_to_disk(file, dest)
        return saved
    except Exception:
        for p in saved.values():
            p.unlink(missing_ok=True)
        try:
            job_dir.rmdir()
        except OSError:
            pass
        raise


async def save_upload_file(file: UploadFile, job_id: str) -> Path:
    """Stream a single upload to data/uploads/{job_id}.{ext} and validate
    its %PDF magic header. Used by the legacy single-file routes."""
    upload_dir = Path("data/uploads")
    upload_dir.mkdir(parents=True, exist_ok=True)
    ext       = Path(file.filename).suffix or ".pdf"
    file_path = upload_dir / f"{job_id}{ext}"
    try:
        return await _stream_to_disk(file, file_path)
    except ValueError:
        raise
    except Exception as e:
        logger.error(f"Failed to save upload: {e}")
        file_path.unlink(missing_ok=True)
        raise
