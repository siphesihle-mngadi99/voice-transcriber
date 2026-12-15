import os
import re
import hmac
import hashlib
import uuid
import asyncio
import json
import queue
import threading
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, Dict, Any, List
from contextlib import asynccontextmanager
from fastapi import (
    FastAPI,
    UploadFile,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.responses import (
    StreamingResponse,
    FileResponse,
    JSONResponse,
    HTMLResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from voice_transcriber.config import (
    UPLOAD_DIR,
    PROCESSED_DIR,
    STATIC_DIR,
    LOG_FILE,
    SUPPORTED_EXTENSIONS,
    DEFAULT_MODEL_SIZE,
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_MB,
)
from voice_transcriber.core.database import (
    init_db,
    create_recording,
    get_recording,
    list_recordings,
    get_segments,
    update_speaker_name,
    delete_recording,
    update_recording_status,
    recover_interrupted_recordings,
)
from voice_transcriber.core.transcriber import transcribe_recording
from voice_transcriber.core.summarizer import (
    summarize_recording,
    detect_llm_status,
    save_llm_config,
)
from voice_transcriber.core.export import (
    export_markdown,
    export_srt,
    export_vtt,
    export_txt,
    export_json,
    export_pdf,
)

# Configure rotating log file so hidden background runs are always diagnosable
logger = logging.getLogger("voicescribe")
if not logger.handlers:
    logger.setLevel(logging.INFO)
    _file_handler = RotatingFileHandler(str(LOG_FILE), maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_file_handler)

ALLOWED_WHISPER_MODELS = {"tiny", "base", "small"}
SESSION_COOKIE_NAME = "vs_session"
AUTH_EXEMPT_API_PATHS = {"/api/auth/status", "/api/auth/login", "/api/auth/logout"}

# Single-worker FIFO queue so Whisper never runs two CPU-starving jobs concurrently
_JOB_QUEUE: "queue.Queue[Dict[str, Any]]" = queue.Queue()
_WORKER_STARTED = False
_WORKER_LOCK = threading.Lock()


def _get_access_code() -> str:
    return os.getenv("APP_ACCESS_CODE", "").strip()


def _expected_session_token(code: str) -> str:
    return hmac.new(code.encode("utf-8"), b"voicescribe-session-v1", hashlib.sha256).hexdigest()


def _is_authenticated(request: Request) -> bool:
    code = _get_access_code()
    if not code:
        return True
    header_code = request.headers.get("x-access-code", "").strip()
    if header_code and hmac.compare_digest(header_code, code):
        return True
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME, "")
    expected = _expected_session_token(code)
    return bool(cookie_val) and hmac.compare_digest(cookie_val, expected)


def _transcription_worker():
    """Dedicated single background thread processing transcription jobs sequentially."""
    while True:
        job = _JOB_QUEUE.get()
        rec_id = job["recording_id"]
        try:
            def on_progress(percent: float, message: str):
                broadcast_event(
                    rec_id,
                    {
                        "recording_id": rec_id,
                        "progress": percent,
                        "message": message,
                    },
                )

            logger.info("Starting transcription job %s (model=%s, diarize=%s)", rec_id, job["model_name"], job["enable_diarization"])
            transcribe_recording(
                recording_id=rec_id,
                original_file_path=Path(job["file_path"]),
                model_name=job["model_name"],
                enable_diarization=job["enable_diarization"],
                progress_callback=on_progress,
            )
            logger.info("Completed transcription job %s", rec_id)
        except Exception as e:
            logger.error("Transcription job %s failed: %s", rec_id, e)
            broadcast_event(
                rec_id,
                {
                    "recording_id": rec_id,
                    "progress": -1,
                    "message": f"Error: {str(e)}",
                },
            )
        finally:
            _JOB_QUEUE.task_done()


def ensure_worker_started():
    global _WORKER_STARTED
    with _WORKER_LOCK:
        if not _WORKER_STARTED:
            t = threading.Thread(target=_transcription_worker, name="voicescribe-worker", daemon=True)
            t.start()
            _WORKER_STARTED = True


def enqueue_transcription(recording_id: str, file_path: Path, model_name: str, enable_diarization: bool):
    ensure_worker_started()
    update_recording_status(recording_id, status="queued", progress=1.0, clear_error=True)
    _JOB_QUEUE.put({
        "recording_id": recording_id,
        "file_path": str(file_path),
        "model_name": model_name,
        "enable_diarization": enable_diarization,
    })


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _MAIN_LOOP
    try:
        _MAIN_LOOP = asyncio.get_running_loop()
    except RuntimeError:
        pass
    init_db()
    recovered = recover_interrupted_recordings()
    if recovered:
        logger.warning("Recovered %d interrupted recording(s) from previous run", recovered)
    ensure_worker_started()
    yield


app = FastAPI(
    title="VoiceScribe",
    description="Local-First Long-Form Audio Transcriber & Note Synthesizer",
    version="2.0.0",
    lifespan=lifespan,
)

# Enable CORS for local network and mobile access
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def auth_gate_middleware(request: Request, call_next):
    path = request.url.path
    if request.method != "OPTIONS" and path.startswith("/api/") and path not in AUTH_EXEMPT_API_PATHS:
        if not _is_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "Passcode required"})
    return await call_next(request)

# Real-time event subscribers: {recording_id: [asyncio.Queue]}
_EVENT_LISTENERS: Dict[str, List[asyncio.Queue]] = {}
_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None


def broadcast_event(recording_id: str, payload: Dict[str, Any]):
    """Pushes a live progress update to all connected SSE clients in a thread-safe manner."""
    if recording_id in _EVENT_LISTENERS:
        for queue in _EVENT_LISTENERS[recording_id]:
            if _MAIN_LOOP and _MAIN_LOOP.is_running():
                _MAIN_LOOP.call_soon_threadsafe(queue.put_nowait, payload)
            else:
                try:
                    queue.put_nowait(payload)
                except Exception:
                    pass


class SpeakerUpdateModel(BaseModel):
    speaker_tag: str
    display_name: str


class LLMConfigModel(BaseModel):
    provider: Optional[str] = "auto"
    groq_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    ollama_host: Optional[str] = None
    ollama_model: Optional[str] = None


class SummarizeRequestModel(BaseModel):
    provider: Optional[str] = None
    api_key: Optional[str] = None


class LoginRequestModel(BaseModel):
    passcode: str


class RetryRequestModel(BaseModel):
    model_name: Optional[str] = DEFAULT_MODEL_SIZE
    enable_diarization: Optional[bool] = True


# Mount static directory for frontend
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/api/auth/status")
async def auth_status(request: Request):
    code = _get_access_code()
    return {
        "auth_required": bool(code),
        "authenticated": _is_authenticated(request),
    }


@app.post("/api/auth/login")
async def auth_login(req: LoginRequestModel, request: Request, response: Response):
    code = _get_access_code()
    if not code:
        return {"status": "ok", "authenticated": True}
    if not hmac.compare_digest(req.passcode.strip(), code):
        raise HTTPException(status_code=401, detail="Invalid passcode")
    token = _expected_session_token(code)
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=60 * 60 * 24 * 30,
    )
    return {"status": "ok", "authenticated": True}


@app.post("/api/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"status": "ok", "authenticated": False}


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html not found")
    return HTMLResponse(content=index_file.read_text(encoding="utf-8"))


@app.get("/manifest.json")
async def get_manifest():
    manifest_file = STATIC_DIR / "manifest.json"
    if manifest_file.exists():
        return FileResponse(manifest_file, media_type="application/manifest+json")
    raise HTTPException(status_code=404)


@app.get("/favicon.ico")
async def get_favicon():
    favicon_file = STATIC_DIR / "assets" / "favicon.ico"
    if favicon_file.exists():
        return FileResponse(favicon_file, media_type="image/x-icon")
    raise HTTPException(status_code=404)


@app.post("/api/upload")
async def upload_audio(
    file: UploadFile = File(...),
    model_name: Optional[str] = Form(DEFAULT_MODEL_SIZE),
    enable_diarization: Optional[bool] = Form(True),
):
    """Ingests any long-form audio recording, stores it on disk with size limits,
    and enqueues it on the dedicated single-worker transcription queue.
    """
    orig_filename = Path(file.filename or "recording.wav").name
    ext = Path(orig_filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported format '{ext}'. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
        )

    chosen_model = (model_name or DEFAULT_MODEL_SIZE).strip().lower()
    if chosen_model not in ALLOWED_WHISPER_MODELS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported Whisper model '{chosen_model}'. Allowed: {', '.join(sorted(ALLOWED_WHISPER_MODELS))}",
        )

    recording_id = str(uuid.uuid4())
    saved_filename = f"{recording_id}{ext}"
    saved_path = UPLOAD_DIR / saved_filename

    # Stream file to disk in 1MB chunks with strict MAX_UPLOAD_BYTES cap
    total_bytes = 0
    try:
        with open(saved_path, "wb") as buffer:
            while chunk := await file.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds maximum allowed size of {MAX_UPLOAD_MB} MB.",
                    )
                buffer.write(chunk)
    except HTTPException:
        saved_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        saved_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"File write failed: {exc}")

    if total_bytes == 0:
        saved_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Uploaded audio file is empty.")

    # Register in database and enqueue on sequential worker
    create_recording(
        rec_id=recording_id,
        filename=orig_filename,
        file_path=str(saved_path),
        title=Path(orig_filename).stem.replace("_", " ").title(),
    )
    enqueue_transcription(
        recording_id=recording_id,
        file_path=saved_path,
        model_name=chosen_model,
        enable_diarization=bool(enable_diarization),
    )

    return {
        "status": "queued",
        "recording_id": recording_id,
        "filename": orig_filename,
    }


@app.post("/api/recordings/{rec_id}/retry")
def retry_recording(rec_id: str, req: Optional[RetryRequestModel] = None):
    """Re-queues a failed or interrupted recording from its saved original audio file."""
    rec = get_recording(rec_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")
    if rec.get("status") in ("queued", "preprocessing", "normalizing", "transcribing", "diarizing"):
        return {"status": rec["status"], "recording_id": rec_id}

    orig_path = Path(rec.get("file_path") or "")
    if not orig_path.exists():
        raise HTTPException(status_code=404, detail="Original audio file no longer exists on disk")

    chosen_model = ((req.model_name if req else None) or DEFAULT_MODEL_SIZE).strip().lower()
    if chosen_model not in ALLOWED_WHISPER_MODELS:
        chosen_model = DEFAULT_MODEL_SIZE
    enable_diarization = True if (req is None or req.enable_diarization is None) else bool(req.enable_diarization)

    enqueue_transcription(
        recording_id=rec_id,
        file_path=orig_path,
        model_name=chosen_model,
        enable_diarization=enable_diarization,
    )
    return {"status": "queued", "recording_id": rec_id}


@app.get("/api/recordings")
def get_all_recordings():
    """Lists all past sessions and their current status."""
    return list_recordings()


@app.get("/api/recordings/{rec_id}")
def get_recording_detail(rec_id: str):
    """Returns recording metadata along with all transcribed segments and generated summary."""
    rec = get_recording(rec_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")

    segments = get_segments(rec_id)
    summary_data = None
    if rec.get("summary_json"):
        try:
            summary_data = json.loads(rec["summary_json"])
        except Exception:
            pass

    return {
        "recording": rec,
        "segments": segments,
        "summary": summary_data,
    }


@app.get("/api/llm/status")
def get_llm_status():
    """Detects available LLM providers (Ollama, Groq, Gemini)."""
    return detect_llm_status()


@app.post("/api/llm/config")
def update_llm_config(cfg: LLMConfigModel):
    """Saves LLM API keys and model configuration."""
    update_data = {k: v for k, v in cfg.model_dump().items() if v is not None}
    try:
        save_llm_config(update_data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "saved", "config": detect_llm_status()}


@app.post("/api/recordings/{rec_id}/summarize")
def generate_summary(rec_id: str, req: Optional[SummarizeRequestModel] = None):
    """Generates structured executive brief notes for a recording using the configured LLM."""
    rec = get_recording(rec_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")

    provider = req.provider if req else None
    api_key = req.api_key if req else None
    try:
        notes = summarize_recording(rec_id, provider=provider, api_key=api_key)
        return notes
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))



@app.get("/api/recordings/{rec_id}/events")
async def stream_events(rec_id: str):
    """Server-Sent Events (SSE) endpoint for real-time transcription progress."""
    global _MAIN_LOOP
    if _MAIN_LOOP is None:
        try:
            _MAIN_LOOP = asyncio.get_running_loop()
        except RuntimeError:
            pass

    queue = asyncio.Queue()
    if rec_id not in _EVENT_LISTENERS:
        _EVENT_LISTENERS[rec_id] = []
    _EVENT_LISTENERS[rec_id].append(queue)

    async def event_generator():
        try:
            # Emit current state immediately
            rec = get_recording(rec_id)
            if rec:
                init_data = {
                    "recording_id": rec_id,
                    "status": rec["status"],
                    "progress": rec["progress"],
                    "message": f"Status: {rec['status']}",
                }
                yield f"data: {json.dumps(init_data)}\n\n"

            while True:
                # Wait for next event or timeout to send heartbeat
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"data: {json.dumps(payload)}\n\n"
                    if payload.get("progress", 0) >= 100 or payload.get("progress", 0) < 0:
                        break
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            if rec_id in _EVENT_LISTENERS:
                if queue in _EVENT_LISTENERS[rec_id]:
                    _EVENT_LISTENERS[rec_id].remove(queue)
                if not _EVENT_LISTENERS[rec_id]:
                    del _EVENT_LISTENERS[rec_id]

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/recordings/{rec_id}/speakers")
def rename_speaker(rec_id: str, data: SpeakerUpdateModel):
    """Updates the friendly display name for a speaker across all segments."""
    rec = get_recording(rec_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")

    update_speaker_name(rec_id, data.speaker_tag, data.display_name)
    return {"status": "updated", "speaker_tag": data.speaker_tag, "display_name": data.display_name}


@app.get("/api/audio/{rec_id}")
async def stream_audio(rec_id: str, request: Request):
    """Streams audio with full HTTP Range request support for instant seeking."""
    rec = get_recording(rec_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")

    # Prefer normalized 16kHz WAV if available, otherwise original file
    file_path = None
    if rec.get("processed_path") and Path(rec["processed_path"]).exists():
        file_path = Path(rec["processed_path"])
    elif rec.get("file_path") and Path(rec["file_path"]).exists():
        file_path = Path(rec["file_path"])

    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="Audio file not found on disk")

    file_size = file_path.stat().st_size
    range_header = request.headers.get("range")

    mime_map = {
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".aac": "audio/aac",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".webm": "audio/webm",
        ".flac": "audio/flac",
        ".wma": "audio/x-ms-wma",
    }
    content_type = mime_map.get(file_path.suffix.lower(), "application/octet-stream")

    if range_header:
        # Parse range header: "bytes=start-end", "bytes=start-", or "bytes=-suffix"
        range_value = range_header.strip().lower().replace("bytes=", "")
        parts = range_value.split("-")
        try:
            if parts[0] == "":
                # Suffix byte range: bytes=-500 -> last 500 bytes
                suffix = int(parts[1])
                start = max(0, file_size - suffix)
                end = file_size - 1
            elif len(parts) > 1 and parts[1]:
                start = int(parts[0])
                end = min(int(parts[1]), file_size - 1)
            else:
                start = int(parts[0])
                end = file_size - 1
        except (ValueError, IndexError):
            return Response(status_code=400, content="Invalid range header")

        if start >= file_size or start > end:
            headers = {"Content-Range": f"bytes */{file_size}"}
            return Response(status_code=416, headers=headers)

        chunk_size = (end - start) + 1

        def iter_file():
            with open(file_path, "rb") as f:
                f.seek(start)
                bytes_left = chunk_size
                while bytes_left > 0:
                    read_len = min(65536, bytes_left)
                    data = f.read(read_len)
                    if not data:
                        break
                    bytes_left -= len(data)
                    yield data

        headers = {
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(chunk_size),
            "Content-Type": content_type,
        }
        return StreamingResponse(iter_file(), status_code=206, headers=headers)
    else:
        def iter_full():
            with open(file_path, "rb") as f:
                while chunk := f.read(65536):
                    yield chunk

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            "Content-Type": content_type,
        }
        return StreamingResponse(iter_full(), status_code=200, headers=headers)


@app.get("/api/recordings/{rec_id}/export")
def export_file(rec_id: str, format: str = "md"):
    """Exports the transcript as Markdown, SRT, VTT, TXT, or JSON."""
    rec = get_recording(rec_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")

    segments = get_segments(rec_id)
    raw_stem = Path(rec.get("filename", "recording")).stem
    base_name = re.sub(r'[^A-Za-z0-9._ -]+', '_', raw_stem).strip(" ._") or "recording"

    fmt = format.lower()
    if fmt == "pdf":
        content = export_pdf(rec, segments)
        media_type = "application/pdf"
        filename = f"{base_name}_executive_dossier.pdf"
    elif fmt == "md":
        content = export_markdown(rec, segments)
        media_type = "text/markdown"
        filename = f"{base_name}_transcript.md"
    elif fmt == "srt":
        content = export_srt(segments)
        media_type = "application/x-subrip"
        filename = f"{base_name}.srt"
    elif fmt == "vtt":
        content = export_vtt(segments)
        media_type = "text/vtt"
        filename = f"{base_name}.vtt"
    elif fmt == "txt":
        content = export_txt(segments)
        media_type = "text/plain"
        filename = f"{base_name}.txt"
    elif fmt == "json":
        content = export_json(rec, segments)
        media_type = "application/json"
        filename = f"{base_name}.json"
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported format '{fmt}'")

    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(content=content, media_type=media_type, headers=headers)


@app.delete("/api/recordings/{rec_id}")
def delete_item(rec_id: str):
    """Deletes recording and clears files from disk."""
    rec = get_recording(rec_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")

    for key in ["file_path", "processed_path"]:
        if rec.get(key):
            try:
                p = Path(rec[key])
                if p.exists():
                    p.unlink()
            except Exception:
                pass

    delete_recording(rec_id)
    return {"status": "deleted", "recording_id": rec_id}
