"""Naqawa unified audio processing server (Local & Cloud)."""
from __future__ import annotations

import argparse
import base64
import gc
import glob
import hashlib
import hmac
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import parse_qs, urlparse

import torch
import uvicorn
import yt_dlp
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse

VERSION = "2.1.0"
TICKET_TTL_SECONDS = 6 * 3600

# Encrypted cache binary format (NQA1)
NQ_MAGIC = b"NQA1"
NQ_CHUNK_SIZE = 65536
NQ_TAG_SIZE = 16
HEADER_STRUCT = struct.Struct(">4sIQ8s8s")
HEADER_SIZE = HEADER_STRUCT.size

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "www.youtube-nocookie.com",
}


class TaskCancelledError(Exception):
    """Raised when a user cancels an active or queued processing task."""


class VideoRejectedError(Exception):
    """Raised when a video is unsupported (e.g. live stream or too long)."""


def normalize_lang(lang: Optional[str]) -> str:
    if lang and lang.strip().lower().startswith("en"):
        return "en"
    return "ar"


MESSAGES = {
    "ar": {
        "auth_error": "رمز الوصول غير صحيح أو مفقود",
        "invalid_url": "رابط الفيديو غير صالح",
        "youtube_only": "يسمح بروابط YouTube فقط (HTTPS)",
        "invalid_video_id": "تعذر استخراج معرّف فيديو صالح",
        "invalid_id_param": "معرّف الفيديو غير صالح",
        "task_not_found": "المهمة غير مسجلة",
        "audio_not_found": "الصوت المعالج غير موجود أو تعذر التحقق منه",
        "audio_missing": "الصوت المعالج غير موجود",
        "cache_invalid": "ملف الكاش غير صالح أو منتهي؛ أعد المعالجة",
        "cache_empty": "ملف الصوت المعالج فارغ",
        "live_rejected": "البث المباشر أو القادم غير مدعوم للمعالجة.",
        "duration_rejected": "مدة الفيديو ({minutes} دقيقة) تتجاوز الحد الأقصى المسموح به ({max_minutes} دقيقة).",
        "stage_registered": "تم تسجيل المهمة...",
        "stage_queued": "⏳ في قائمة الانتظار · ينتظر انتهاء مقطع آخر...",
        "stage_downloading": "⬇️ جلب المسار الصوتي مؤقتاً للمعالجة...",
        "stage_wav": "🎛️ تجهيز الترددات للتحليل (WAV)...",
        "stage_demucs": "🧠 إزالة الموسيقى مع الاحتفاظ بالكلام البشري...",
        "stage_cpu_fallback": "⚠️ تعذرت المعالجة على GPU؛ تحويل تلقائي إلى CPU...",
        "stage_encrypt": "🔐 تجهيز وتشفير الكاش المؤقت...",
        "stage_cancelled": "تم إلغاء المعالجة.",
        "download_failed": "تعذر سحب المسار الصوتي مؤقتاً من YouTube",
        "vocals_missing": "لم يعثر المحرك على مسار الكلام البشري الناتج",
        "process_timeout": "انتهت مهلة معالجة الأمر.",
    },
    "en": {
        "auth_error": "Invalid or missing access token.",
        "invalid_url": "Invalid video URL.",
        "youtube_only": "Only YouTube HTTPS URLs are allowed.",
        "invalid_video_id": "Could not extract a valid YouTube video ID.",
        "invalid_id_param": "Invalid video ID.",
        "task_not_found": "Task not found.",
        "audio_not_found": "Processed audio not found or failed verification.",
        "audio_missing": "Processed audio not found.",
        "cache_invalid": "Cache file is invalid or expired; please reprocess.",
        "cache_empty": "Processed audio file is empty.",
        "live_rejected": "Live streams and upcoming broadcasts are not supported.",
        "duration_rejected": "Video duration ({minutes} min) exceeds the maximum allowed limit ({max_minutes} min).",
        "stage_registered": "Task registered...",
        "stage_queued": "⏳ Queued · waiting for the current video to finish...",
        "stage_downloading": "⬇️ Fetching temporary audio track for processing...",
        "stage_wav": "🎛️ Preparing audio stream (WAV)...",
        "stage_demucs": "🧠 Removing music while preserving speech...",
        "stage_cpu_fallback": "⚠️ GPU processing failed; falling back to CPU...",
        "stage_encrypt": "🔐 Encrypting temporary cache...",
        "stage_cancelled": "Processing cancelled.",
        "download_failed": "Could not fetch temporary audio track from YouTube",
        "vocals_missing": "Separation engine did not produce a vocals track.",
        "process_timeout": "Command timed out.",
    },
}


def t(lang: str, key: str, **kwargs) -> str:
    lang_code = normalize_lang(lang)
    template = MESSAGES[lang_code].get(key, MESSAGES["ar"].get(key, key))
    return template.format(**kwargs) if kwargs else template


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


FFMPEG_BIN = find_ffmpeg()

DEFAULT_CACHE_DIR = str(Path(__file__).resolve().parent / "audio_cache")
parser = argparse.ArgumentParser(description="Naqawa audio processing server")
parser.add_argument("--host", default=os.getenv("NAQAWA_HOST", "127.0.0.1"))
parser.add_argument("--port", type=int, default=int(os.getenv("NAQAWA_PORT", "8000")))
parser.add_argument("--cache-dir", default=os.getenv("NAQAWA_CACHE_DIR", DEFAULT_CACHE_DIR))
parser.add_argument(
    "--max-cache-hours",
    type=int,
    default=int(os.getenv("NAQAWA_CACHE_MAX_AGE_HOURS", "48")),
)
parser.add_argument(
    "--max-cache-mb",
    type=int,
    default=int(os.getenv("NAQAWA_CACHE_MAX_MB", "4096")),
)
parser.add_argument(
    "--cleanup-interval-minutes",
    type=int,
    default=int(os.getenv("NAQAWA_CLEANUP_INTERVAL_MINUTES", "30")),
)
parser.add_argument(
    "--max-duration-seconds",
    type=int,
    default=int(os.getenv("NAQAWA_MAX_DURATION_SECONDS", "7200")),
)
parser.add_argument(
    "--require-token",
    action="store_true",
    default=os.getenv("NAQAWA_REQUIRE_TOKEN", "0") == "1",
)
args, _ = parser.parse_known_args()

CACHE_DIR = Path(args.cache_dir).expanduser().resolve()
CACHE_DIR.mkdir(parents=True, exist_ok=True)
API_TOKEN = os.getenv("NAQAWA_API_TOKEN", "").strip()
if args.require_token and len(API_TOKEN) < 24:
    raise SystemExit(
        "NAQAWA_API_TOKEN must be set to a random value of at least 24 characters when --require-token is enabled"
    )


def _decode_key_string(raw: str) -> bytes:
    cleaned = raw.strip()
    if len(cleaned) == 64:
        try:
            key = bytes.fromhex(cleaned)
            if len(key) == 32:
                return key
        except ValueError:
            pass
    try:
        padded = cleaned + "=" * (-len(cleaned) % 4)
        key = base64.urlsafe_b64decode(padded)
        if len(key) == 32:
            return key
    except Exception:
        pass
    raise SystemExit("NAQAWA_CACHE_KEY must be a valid 32-byte key encoded as 64 hex chars or base64url")


def load_or_create_cache_key() -> tuple[bytes, str]:
    env_key = os.getenv("NAQAWA_CACHE_KEY", "").strip()
    if env_key:
        return _decode_key_string(env_key), "env"

    key_path = Path(
        os.getenv("NAQAWA_KEY_FILE", str(CACHE_DIR.parent / ".naqawa.key"))
    ).expanduser().resolve()

    if key_path.is_file():
        key = key_path.read_bytes()
        if len(key) != 32:
            raise SystemExit(f"Invalid key file length at {key_path}; expected 32 bytes")
        return key, str(key_path)

    key_path.parent.mkdir(parents=True, exist_ok=True)
    new_key = os.urandom(32)
    try:
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, new_key)
        finally:
            os.close(fd)
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        return new_key, str(key_path)
    except FileExistsError:
        key = key_path.read_bytes()
        if len(key) != 32:
            raise SystemExit(f"Invalid key file length at {key_path}; expected 32 bytes")
        return key, str(key_path)


CACHE_KEY, KEY_SOURCE = load_or_create_cache_key()
AES_GCM = AESGCM(CACHE_KEY)
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"

NOTICE_TEXT = """================================================================================
              إخلاء المسؤولية وتنبيه هام حول مشروع نقاوة (Naqawa)
         DISCLAIMER & IMPORTANT NOTICE - Naqawa Temporary Cache Files
================================================================================

[ARABIC / العربية]
1. هذه الأداة ليست لتحميل الصوتيات من YouTube:
   - مشروع «نقاوة» لم يُصمَّم، ولم يُنشأ، وليس مصرّحاً باستخدامه كأداة لتنزيل
     أو حفظ أو سحب المقاطع الصوتية من YouTube للاستخدام خارج المتصفح.
   - الغرض الوحيد للمشروع هو معالجة ومزامنة المسار الصوتي مؤقتاً وفورياً داخل
     المتصفح أثناء المشاهدة المباشرة على منصة YouTube فقط.

2. ملفات التخزين المؤقت المشفّرة (.nq):
   - الملفات المؤقتة داخل هذا المجلد مشفّرة ومخصصة حصرياً لمحرك المزامنة
     داخل المتصفح، ولا يمكن تشغيلها عبر مشغلات الوسائط التقليدية.
   - تُحذف الملفات القديمة تلقائياً بعد انتهاء صلاحيتها المؤقتة.

3. إخلاء المسؤولية الكامل:
   - يخلي مطوّر المشروع مسؤوليته الكاملة عن أي استخدام يخالف شروط منصة YouTube
     أو حقوق الملكية الفكرية أو القوانين المعمول بها أو الضوابط الشرعية
     والأخلاقية.
   - أي محاولة للتلاعب بالملفات أو استخراجها لأغراض التنزيل وإعادة التوزيع
     تقع بالكامل على مسؤولية المستخدم وحده أمام الله ثم أمام القانون.

--------------------------------------------------------------------------------

[ENGLISH / الإنجليزية]
1. NOT a YouTube Audio Downloader:
   - Naqawa is strictly NOT designed, intended, or authorized to download, rip,
     archive, or distribute audio files from YouTube for offline use.
   - Its sole purpose is real-time, temporary in-browser audio synchronization
     while watching content directly on YouTube.

2. Encrypted Temporary Cache (.nq):
   - Temporary cache files in this directory are encrypted and intended solely
     for the in-browser sync engine. They cannot be played by standard media
     players and are automatically purged after expiry.

3. Full Disclaimer of Liability:
   - This software is provided "AS IS" without warranty of any kind. The author
     disclaims all liability for any misuse, including violation of YouTube's
     Terms of Service, copyright laws, or applicable local regulations.
   - Any attempt to bypass protections, tamper with files, or repurpose this
     tool for downloading or redistribution is strictly the sole responsibility
     of the user.
================================================================================
"""


def ensure_notice_file() -> None:
    notice_path = CACHE_DIR / "README_NOTICE.txt"
    try:
        notice_path.write_text(NOTICE_TEXT, encoding="utf-8")
    except OSError:
        pass


def expected_encrypted_size(plaintext_size: int, chunk_size: int) -> int:
    if plaintext_size == 0:
        return HEADER_SIZE
    num_chunks = (plaintext_size + chunk_size - 1) // chunk_size
    return HEADER_SIZE + plaintext_size + num_chunks * NQ_TAG_SIZE


def make_chunk_nonce(nonce_prefix: bytes, chunk_index: int) -> bytes:
    return nonce_prefix + struct.pack(">I", chunk_index)


def make_chunk_aad(plaintext_size: int, chunk_index: int) -> bytes:
    return NQ_MAGIC + struct.pack(">QI", plaintext_size, chunk_index)


def encrypt_file(source: Path, destination: Path, cancel_event: Optional[threading.Event] = None) -> None:
    plaintext_size = source.stat().st_size
    nonce_prefix = os.urandom(8)
    header = HEADER_STRUCT.pack(NQ_MAGIC, NQ_CHUNK_SIZE, plaintext_size, nonce_prefix, b"\x00" * 8)

    with source.open("rb") as src, destination.open("wb") as dst:
        dst.write(header)
        chunk_index = 0
        while True:
            if cancel_event and cancel_event.is_set():
                raise TaskCancelledError()
            plain_chunk = src.read(NQ_CHUNK_SIZE)
            if not plain_chunk:
                break
            nonce = make_chunk_nonce(nonce_prefix, chunk_index)
            aad = make_chunk_aad(plaintext_size, chunk_index)
            dst.write(AES_GCM.encrypt(nonce, plain_chunk, aad))
            chunk_index += 1


def read_nq_header(path: Path) -> tuple[int, int, bytes]:
    with path.open("rb") as file:
        raw_header = file.read(HEADER_SIZE)
    if len(raw_header) != HEADER_SIZE:
        raise ValueError("Invalid encrypted cache header size")
    magic, chunk_size, plaintext_size, nonce_prefix, _reserved = HEADER_STRUCT.unpack(raw_header)
    if magic != NQ_MAGIC or chunk_size <= 0 or plaintext_size < 0:
        raise ValueError("Invalid encrypted cache header")
    actual_size = path.stat().st_size
    if actual_size != expected_encrypted_size(plaintext_size, chunk_size):
        raise ValueError("Encrypted cache size mismatch")
    return chunk_size, plaintext_size, nonce_prefix


def is_valid_nq_cache(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        chunk_size, plaintext_size, nonce_prefix = read_nq_header(path)
        if plaintext_size == 0:
            return False
        first_plain_len = min(chunk_size, plaintext_size)
        with path.open("rb") as file:
            file.seek(HEADER_SIZE)
            enc_chunk = file.read(first_plain_len + NQ_TAG_SIZE)
        AES_GCM.decrypt(
            make_chunk_nonce(nonce_prefix, 0),
            enc_chunk,
            make_chunk_aad(plaintext_size, 0),
        )
        return True
    except (OSError, ValueError, InvalidTag):
        return False


def iter_decrypted_range(
    path: Path,
    start: int,
    length: int,
    chunk_size: int,
    plaintext_size: int,
    nonce_prefix: bytes,
) -> Iterator[bytes]:
    end_exclusive = start + length
    first_chunk = start // chunk_size
    last_chunk = (end_exclusive - 1) // chunk_size
    enc_chunk_stride = chunk_size + NQ_TAG_SIZE

    with path.open("rb") as file:
        for chunk_index in range(first_chunk, last_chunk + 1):
            plain_offset = chunk_index * chunk_size
            plain_len = min(chunk_size, plaintext_size - plain_offset)
            file.seek(HEADER_SIZE + chunk_index * enc_chunk_stride)
            enc_chunk = file.read(plain_len + NQ_TAG_SIZE)
            if len(enc_chunk) != plain_len + NQ_TAG_SIZE:
                raise RuntimeError("Corrupted encrypted cache chunk length")
            plain_chunk = AES_GCM.decrypt(
                make_chunk_nonce(nonce_prefix, chunk_index),
                enc_chunk,
                make_chunk_aad(plaintext_size, chunk_index),
            )
            slice_start = max(0, start - plain_offset)
            slice_end = min(plain_len, end_exclusive - plain_offset)
            yield plain_chunk[slice_start:slice_end]


def find_cookies_file() -> Optional[str]:
    env_cookie = os.getenv("NAQAWA_COOKIES_FILE", "").strip()
    candidates = [
        Path(env_cookie) if env_cookie else None,
        Path(__file__).resolve().parent / "cookies.txt",
        Path("/content/cookies.txt"),
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return str(candidate)
    return None


@dataclass
class TaskContext:
    video_id: str
    run_id: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lang: str = "ar"
    proc: Optional[subprocess.Popen] = None
    proc_lock: threading.Lock = field(default_factory=threading.Lock)
    state: str = "queued"  # queued | processing | done | cancelled | error


_task_status: dict[str, dict] = {}
_task_lock = threading.RLock()
_active_tasks: dict[str, TaskContext] = {}
_process_semaphore = threading.Semaphore(1)
_last_access: dict[str, float] = {}
_last_access_lock = threading.Lock()
_cleanup_stop = threading.Event()
_cleanup_thread: Optional[threading.Thread] = None

STATUS_RETENTION_SECONDS = 2 * 3600


def touch_cache_access(video_id: str) -> None:
    with _last_access_lock:
        _last_access[video_id] = time.time()


def get_cache_access_time(item: Path) -> float:
    vid = item.stem
    with _last_access_lock:
        recorded = _last_access.get(vid)
    if recorded is not None:
        return recorded
    try:
        return item.stat().st_mtime
    except OSError:
        return 0.0


def set_task_status(
    video_id: str,
    run_id: str,
    status: str,
    *,
    stage_key: Optional[str] = None,
    detail_key: Optional[str] = None,
    detail_kwargs: Optional[dict] = None,
    detail: Optional[str] = None,
) -> None:
    with _task_lock:
        current_ctx = _active_tasks.get(video_id)
        if current_ctx is not None and current_ctx.run_id != run_id:
            return
        entry: dict = {
            "status": status,
            "video_id": video_id,
            "run_id": run_id,
            "updated_at": time.time(),
        }
        if stage_key:
            entry["stage_key"] = stage_key
        if detail_key:
            entry["detail_key"] = detail_key
            if detail_kwargs:
                entry["detail_kwargs"] = detail_kwargs
        if detail is not None:
            entry["detail"] = detail
        _task_status[video_id] = entry


def format_task_status(entry: dict, lang: str) -> dict:
    out: dict = {
        "status": entry.get("status", "error"),
        "video_id": entry.get("video_id"),
    }
    stage_key = entry.get("stage_key")
    if stage_key:
        out["stage"] = t(lang, stage_key)
    detail_key = entry.get("detail_key")
    if detail_key:
        out["detail"] = t(lang, detail_key, **(entry.get("detail_kwargs") or {}))
    elif "detail" in entry and entry["detail"]:
        out["detail"] = entry["detail"]
    return out


def cleanup_cache(max_age_hours: int = 48, max_cache_mb: int = 4096) -> None:
    with _task_lock:
        protected_ids = set(_active_tasks.keys())

    cutoff = time.time() - max_age_hours * 3600 if max_age_hours > 0 else 0
    valid_files: list[tuple[float, int, Path]] = []

    for item in CACHE_DIR.glob("*.nq"):
        try:
            stat = item.stat()
            if (cutoff and stat.st_mtime < cutoff) or not is_valid_nq_cache(item):
                item.unlink(missing_ok=True)
                with _last_access_lock:
                    _last_access.pop(item.stem, None)
                continue
            valid_files.append((get_cache_access_time(item), stat.st_size, item))
        except OSError:
            pass

    # LRU size limit eviction
    if max_cache_mb > 0:
        max_bytes = max_cache_mb * 1024 * 1024
        total_bytes = sum(size for _atime, size, _path in valid_files)
        if total_bytes > max_bytes:
            valid_files.sort(key=lambda entry: entry[0])  # oldest access first
            for _atime, size, path in valid_files:
                if total_bytes <= max_bytes:
                    break
                if path.stem in protected_ids:
                    continue
                try:
                    path.unlink(missing_ok=True)
                    total_bytes -= size
                    with _last_access_lock:
                        _last_access.pop(path.stem, None)
                except OSError:
                    pass

    # Remove orphaned temp files not owned by an active task
    for tmp_file in CACHE_DIR.glob("*.nq.tmp"):
        vid = tmp_file.name.removesuffix(".nq.tmp")
        if vid in protected_ids:
            continue
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError:
            pass

    for prefix in ("naqawa_*", "temp_*"):
        for folder in CACHE_DIR.glob(prefix):
            if not folder.is_dir():
                continue
            is_protected = any(folder.name.startswith(f"naqawa_{vid}_") for vid in protected_ids)
            if is_protected:
                continue
            shutil.rmtree(folder, ignore_errors=True)

    # Prune old completed task statuses to keep memory bounded
    now = time.time()
    with _task_lock:
        stale_ids = [
            vid
            for vid, entry in _task_status.items()
            if vid not in _active_tasks and (now - entry.get("updated_at", now)) > STATUS_RETENTION_SECONDS
        ]
        for vid in stale_ids:
            _task_status.pop(vid, None)


def _periodic_cleanup_loop() -> None:
    interval_sec = max(60, args.cleanup_interval_minutes * 60)
    while not _cleanup_stop.wait(interval_sec):
        try:
            cleanup_cache(args.max_cache_hours, args.max_cache_mb)
        except Exception:
            pass


def terminate_process(proc: Optional[subprocess.Popen]) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def sign_audio_ticket(video_id: str, expires_at: int) -> str:
    payload = f"{video_id}:{expires_at}".encode("utf-8")
    sig = hmac.new(API_TOKEN.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{expires_at}.{sig}"


def verify_audio_ticket(video_id: str, ticket: Optional[str]) -> bool:
    if not ticket or "." not in ticket or not API_TOKEN:
        return False
    exp_str, provided_sig = ticket.split(".", 1)
    if not exp_str.isdigit():
        return False
    expires_at = int(exp_str)
    if expires_at < int(time.time()):
        return False
    expected = sign_audio_ticket(video_id, expires_at).split(".", 1)[1]
    return hmac.compare_digest(provided_sig, expected)


def authorize(authorization: Optional[str], lang: str = "ar") -> None:
    if not args.require_token:
        return
    expected = f"Bearer {API_TOKEN}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail=t(lang, "auth_error"))


def authorize_audio(video_id: str, authorization: Optional[str], ticket: Optional[str]) -> None:
    if not args.require_token:
        return
    if verify_audio_ticket(video_id, ticket):
        return
    authorize(authorization)


def validate_youtube_url(url: str, lang: str = "ar") -> str:
    try:
        parsed = urlparse(url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=t(lang, "invalid_url")) from exc
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in YOUTUBE_HOSTS:
        raise HTTPException(status_code=400, detail=t(lang, "youtube_only"))
    video_id: Optional[str] = None
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/")[0]
    elif parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get("v", [None])[0]
    else:
        match = re.match(r"^/(?:embed|shorts)/([A-Za-z0-9_-]{11})(?:/|$)", parsed.path)
        video_id = match.group(1) if match else None
    if not video_id or not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail=t(lang, "invalid_video_id"))
    return video_id


def _drain_stream(stream, buffer: list[str], max_chars: int = 4000) -> None:
    total = 0
    try:
        for chunk in iter(lambda: stream.read(1024), ""):
            if not chunk:
                break
            buffer.append(chunk)
            total += len(chunk)
            while total > max_chars and buffer:
                removed = buffer.pop(0)
                total -= len(removed)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def run_cancellable_command(
    command: list[str],
    ctx: TaskContext,
    timeout: int = 7200,
) -> tuple[int, str, str]:
    if ctx.cancel_event.is_set():
        raise TaskCancelledError()

    popen_kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(command, **popen_kwargs)
    with ctx.proc_lock:
        if ctx.cancel_event.is_set():
            terminate_process(proc)
            raise TaskCancelledError()
        ctx.proc = proc

    stdout_buf: list[str] = []
    stderr_buf: list[str] = []
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, stdout_buf), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, stderr_buf), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + timeout
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if ctx.cancel_event.is_set():
                terminate_process(proc)
                raise TaskCancelledError()
            if time.monotonic() >= deadline:
                terminate_process(proc)
                raise RuntimeError(t(ctx.lang, "process_timeout"))
            time.sleep(0.2)
    finally:
        with ctx.proc_lock:
            ctx.proc = None
        t_out.join(timeout=1.5)
        t_err.join(timeout=1.5)

    return rc, "".join(stdout_buf), "".join(stderr_buf)


class _SilentYtdlLogger:
    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        pass


def find_js_runtimes() -> dict[str, dict[str, str]]:
    runtimes: dict[str, dict[str, str]] = {}
    venv_dir = Path(sys.executable).resolve().parent
    for candidate in (venv_dir / "deno", venv_dir / "deno.exe"):
        if candidate.is_file():
            runtimes["deno"] = {"path": str(candidate)}
            break
    if "deno" not in runtimes:
        found = shutil.which("deno")
        if found:
            runtimes["deno"] = {"path": found}
    for name in ("node", "bun", "qjs"):
        found = shutil.which(name)
        if found:
            runtimes[name] = {"path": found}
    return runtimes


def _validate_video_metadata(info: Optional[dict], lang: str) -> dict:
    if not isinstance(info, dict):
        raise RuntimeError(t(lang, "download_failed"))
    if "entries" in info:
        entries = [entry for entry in (info.get("entries") or []) if isinstance(entry, dict)]
        if not entries:
            raise RuntimeError(t(lang, "download_failed"))
        info = entries[0]

    live_status = str(info.get("live_status") or "").lower()
    if info.get("is_live") or live_status in ("is_live", "is_upcoming"):
        raise VideoRejectedError("live_rejected")

    duration = info.get("duration")
    if (
        isinstance(duration, (int, float))
        and args.max_duration_seconds > 0
        and duration > args.max_duration_seconds
    ):
        raise VideoRejectedError(
            f"duration_rejected:{int(round(duration / 60))}:{max(1, args.max_duration_seconds // 60)}"
        )
    return info


def download_audio_safe(video_id: str, raw_template: str, work_dir: Path, ctx: TaskContext) -> str:
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    cookie_file = find_cookies_file()
    js_runtimes = find_js_runtimes()

    def progress_hook(_d: dict) -> None:
        if ctx.cancel_event.is_set():
            raise TaskCancelledError()

    # (player_client override or None=yt-dlp defaults, use_cookies, use_remote_ejs)
    profiles: list[tuple[Optional[list[str]], bool, bool]] = [
        (None, bool(cookie_file), False),
        (None, bool(cookie_file), True),
    ]
    if cookie_file:
        profiles.append((None, False, True))
    profiles.extend([
        (["visionos"], False, True),
        (["tv_samsung"], bool(cookie_file), True),
        (["web_embedded"], bool(cookie_file), True),
        (["web_safari", "mweb"], bool(cookie_file), True),
        (["android_vr"], False, False),
        (["android", "ios"], False, False),
    ])

    last_err = ""
    for clients, use_cookies, use_remote_ejs in profiles:
        if ctx.cancel_event.is_set():
            raise TaskCancelledError()
        for leftover in work_dir.glob("raw.*"):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            opts: dict = {
                "format": "bestaudio/best",
                "outtmpl": raw_template,
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
                "noplaylist": True,
                "retries": 3,
                "fragment_retries": 3,
                "ffmpeg_location": FFMPEG_BIN,
                "logger": _SilentYtdlLogger(),
                "progress_hooks": [progress_hook],
            }
            if js_runtimes:
                opts["js_runtimes"] = js_runtimes
            if use_remote_ejs:
                opts["remote_components"] = ["ejs:github"]
            if clients:
                opts["extractor_args"] = {"youtube": {"player_client": clients}}
            if use_cookies and cookie_file:
                opts["cookiefile"] = cookie_file

            with yt_dlp.YoutubeDL(opts) as ydl:
                raw_info = ydl.extract_info(canonical_url, download=False)
                if ctx.cancel_event.is_set():
                    raise TaskCancelledError()
                valid_info = _validate_video_metadata(raw_info, ctx.lang)
                ydl.process_ie_result(valid_info, download=True)

            if ctx.cancel_event.is_set():
                raise TaskCancelledError()

            downloaded = [
                p for p in glob.glob(str(work_dir / "raw.*"))
                if not p.endswith((".part", ".ytdl"))
            ]
            if downloaded:
                return downloaded[0]
        except (TaskCancelledError, VideoRejectedError):
            raise
        except Exception as exc:
            if ctx.cancel_event.is_set():
                raise TaskCancelledError() from exc
            last_err = str(exc)
            continue

    raise RuntimeError(f"{t(ctx.lang, 'download_failed')}: {last_err[-600:]}")


def background_processor(ctx: TaskContext) -> None:
    video_id = ctx.video_id
    run_id = ctx.run_id
    work_dir: Optional[Path] = None
    cached = CACHE_DIR / f"{video_id}.nq"
    temp_cache = cached.with_suffix(".nq.tmp")
    acquired = False

    try:
        if ctx.cancel_event.is_set():
            raise TaskCancelledError()

        # Single-job concurrency guard (queue) to prevent GPU/RAM OOM
        acquired = _process_semaphore.acquire(blocking=False)
        if not acquired:
            ctx.state = "queued"
            set_task_status(video_id, run_id, "queued", stage_key="stage_queued")
            while not acquired:
                if ctx.cancel_event.is_set():
                    raise TaskCancelledError()
                acquired = _process_semaphore.acquire(timeout=0.3)

        if ctx.cancel_event.is_set():
            raise TaskCancelledError()

        ctx.state = "processing"
        work_dir = Path(tempfile.mkdtemp(prefix=f"naqawa_{video_id}_", dir=CACHE_DIR))
        raw_template = str(work_dir / "raw.%(ext)s")

        set_task_status(video_id, run_id, "processing", stage_key="stage_downloading")
        raw_file = download_audio_safe(video_id, raw_template, work_dir, ctx)

        wav_file = work_dir / "input.wav"
        set_task_status(video_id, run_id, "processing", stage_key="stage_wav")
        rc, out, err = run_cancellable_command(
            [FFMPEG_BIN, "-y", "-i", raw_file, "-vn", "-ar", "44100", "-ac", "2", str(wav_file)],
            ctx,
            timeout=7200,
        )
        if rc != 0:
            raise RuntimeError((err or out or "FFmpeg WAV conversion failed")[-1200:].strip())

        set_task_status(video_id, run_id, "processing", stage_key="stage_demucs")
        base_cmd = [
            sys.executable,
            "-m",
            "demucs.separate",
            "--two-stems",
            "vocals",
            "-n",
            "htdemucs",
            "--segment",
            "7",
            "-o",
            str(work_dir),
        ]
        rc, out, err = run_cancellable_command(
            base_cmd + ["-d", DEVICE, str(wav_file)],
            ctx,
            timeout=14400,
        )
        if rc != 0 and DEVICE == "cuda" and not ctx.cancel_event.is_set():
            set_task_status(video_id, run_id, "processing", stage_key="stage_cpu_fallback")
            rc, out, err = run_cancellable_command(
                base_cmd + ["-d", "cpu", str(wav_file)],
                ctx,
                timeout=14400,
            )
        if ctx.cancel_event.is_set():
            raise TaskCancelledError()
        if rc != 0:
            raise RuntimeError((err or out or "Demucs failed")[-1200:].strip())

        vocals = glob.glob(str(work_dir / "**" / "vocals.wav"), recursive=True)
        if not vocals:
            raise RuntimeError(t(ctx.lang, "vocals_missing"))

        set_task_status(video_id, run_id, "processing", stage_key="stage_encrypt")
        mp3_file = work_dir / "vocals.mp3"
        rc, out, err = run_cancellable_command(
            [FFMPEG_BIN, "-y", "-i", vocals[0], "-codec:a", "libmp3lame", "-b:a", "192k", str(mp3_file)],
            ctx,
            timeout=7200,
        )
        if rc != 0:
            raise RuntimeError((err or out or "FFmpeg MP3 encoding failed")[-1200:].strip())

        encrypt_file(mp3_file, temp_cache, cancel_event=ctx.cancel_event)
        if ctx.cancel_event.is_set():
            raise TaskCancelledError()

        os.replace(temp_cache, cached)
        touch_cache_access(video_id)
        ctx.state = "done"
        set_task_status(video_id, run_id, "ready")
        print(f"✅ تمت معالجة المقطع بنجاح: {video_id}")
    except TaskCancelledError:
        ctx.state = "cancelled"
        try:
            temp_cache.unlink(missing_ok=True)
        except OSError:
            pass
        set_task_status(video_id, run_id, "cancelled", stage_key="stage_cancelled")
        print(f"⏹️ تم إلغاء معالجة المقطع: {video_id}")
    except VideoRejectedError as exc:
        ctx.state = "error"
        reason = str(exc)
        if reason == "live_rejected":
            set_task_status(video_id, run_id, "error", detail_key="live_rejected")
        elif reason.startswith("duration_rejected:"):
            _tag, minutes, max_minutes = reason.split(":", 2)
            set_task_status(
                video_id,
                run_id,
                "error",
                detail_key="duration_rejected",
                detail_kwargs={"minutes": minutes, "max_minutes": max_minutes},
            )
        else:
            set_task_status(video_id, run_id, "error", detail=reason[:1500])
        print(f"⚠️ تم رفض المقطع ({video_id}): {reason}")
    except Exception as exc:
        ctx.state = "error"
        try:
            temp_cache.unlink(missing_ok=True)
        except OSError:
            pass
        print(f"❌ خطأ معالجة ({video_id}): {exc}")
        set_task_status(video_id, run_id, "error", detail=str(exc)[:1500])
    finally:
        if acquired:
            _process_semaphore.release()
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        with _task_lock:
            if _active_tasks.get(video_id) is ctx:
                _active_tasks.pop(video_id, None)
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        gc.collect()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _cleanup_thread
    ensure_notice_file()
    cleanup_cache(args.max_cache_hours, args.max_cache_mb)
    _cleanup_stop.clear()
    _cleanup_thread = threading.Thread(target=_periodic_cleanup_loop, daemon=True)
    _cleanup_thread.start()
    try:
        yield
    finally:
        _cleanup_stop.set()
        with _task_lock:
            ctxs = list(_active_tasks.values())
        for ctx in ctxs:
            ctx.cancel_event.set()
            with ctx.proc_lock:
                proc = ctx.proc
            terminate_process(proc)


app = FastAPI(title="Naqawa API", version=VERSION, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://www.youtube.com",
        "https://youtube.com",
        "https://m.youtube.com",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Range"],
    expose_headers=["Accept-Ranges", "Content-Range", "Content-Length"],
)


@app.get("/")
def health():
    with _task_lock:
        active_count = sum(1 for c in _active_tasks.values() if c.state == "processing")
        queued_count = sum(1 for c in _active_tasks.values() if c.state == "queued")
    return {
        "status": "online",
        "service": "naqawa",
        "version": VERSION,
        "mode": "cloud" if args.host == "0.0.0.0" else "local",
        "device": DEVICE,
        "auth_required": bool(args.require_token),
        "cache_encrypted": True,
        "ffmpeg": FFMPEG_BIN,
        "max_duration_seconds": args.max_duration_seconds,
        "max_cache_mb": args.max_cache_mb,
        "active_jobs": active_count,
        "queued_jobs": queued_count,
    }


@app.get("/process")
@app.post("/process")
def process_video(
    url: str,
    background_tasks: BackgroundTasks,
    lang: Optional[str] = Query(default="ar"),
    authorization: Optional[str] = Header(default=None),
):
    req_lang = normalize_lang(lang)
    authorize(authorization, req_lang)
    video_id = validate_youtube_url(url, req_lang)
    cached = CACHE_DIR / f"{video_id}.nq"
    if cached.is_file():
        if is_valid_nq_cache(cached):
            touch_cache_access(video_id)
            return {"status": "ready", "video_id": video_id}
        cached.unlink(missing_ok=True)
    with _task_lock:
        existing_ctx = _active_tasks.get(video_id)
        if existing_ctx and not existing_ctx.cancel_event.is_set():
            existing_status = _task_status.get(video_id)
            if existing_status:
                return format_task_status(existing_status, req_lang)
            return {"status": existing_ctx.state, "video_id": video_id}
        run_id = uuid.uuid4().hex
        ctx = TaskContext(video_id=video_id, run_id=run_id, lang=req_lang)
        _active_tasks[video_id] = ctx
        _task_status[video_id] = {
            "status": "processing",
            "video_id": video_id,
            "run_id": run_id,
            "stage_key": "stage_registered",
            "updated_at": time.time(),
        }
    background_tasks.add_task(background_processor, ctx)
    return {"status": "processing", "video_id": video_id, "stage": t(req_lang, "stage_registered")}


@app.get("/status/{video_id}")
def status(
    video_id: str,
    lang: Optional[str] = Query(default="ar"),
    authorization: Optional[str] = Header(default=None),
):
    req_lang = normalize_lang(lang)
    authorize(authorization, req_lang)
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail=t(req_lang, "invalid_id_param"))
    cached = CACHE_DIR / f"{video_id}.nq"
    with _task_lock:
        is_active = video_id in _active_tasks
        data = _task_status.get(video_id)
    if cached.is_file() and not is_active:
        if is_valid_nq_cache(cached):
            touch_cache_access(video_id)
            return {"status": "ready", "video_id": video_id}
        cached.unlink(missing_ok=True)
    if data:
        return format_task_status(data, req_lang)
    return JSONResponse(status_code=404, content={"status": "error", "detail": t(req_lang, "task_not_found")})


@app.post("/cancel/{video_id}")
def cancel_task(
    video_id: str,
    lang: Optional[str] = Query(default="ar"),
    authorization: Optional[str] = Header(default=None),
):
    req_lang = normalize_lang(lang)
    authorize(authorization, req_lang)
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail=t(req_lang, "invalid_id_param"))

    proc_to_kill: Optional[subprocess.Popen] = None
    was_active = False
    with _task_lock:
        ctx = _active_tasks.get(video_id)
        if ctx is not None:
            was_active = True
            ctx.cancel_event.set()
            with ctx.proc_lock:
                proc_to_kill = ctx.proc
            _task_status[video_id] = {
                "status": "cancelled",
                "video_id": video_id,
                "run_id": ctx.run_id,
                "stage_key": "stage_cancelled",
                "updated_at": time.time(),
            }

    if proc_to_kill is not None:
        terminate_process(proc_to_kill)

    return {
        "cancelled": True,
        "video_id": video_id,
        "was_active": was_active,
        "stage": t(req_lang, "stage_cancelled"),
    }


@app.post("/audio-ticket/{video_id}")
def create_audio_ticket(
    video_id: str,
    lang: Optional[str] = Query(default="ar"),
    authorization: Optional[str] = Header(default=None),
):
    req_lang = normalize_lang(lang)
    authorize(authorization, req_lang)
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail=t(req_lang, "invalid_id_param"))
    cached = CACHE_DIR / f"{video_id}.nq"
    if not is_valid_nq_cache(cached):
        if cached.is_file():
            cached.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail=t(req_lang, "audio_not_found"))
    if not args.require_token:
        return {"ticket": None, "expires_in": 0}
    expires_at = int(time.time()) + TICKET_TTL_SECONDS
    ticket = sign_audio_ticket(video_id, expires_at)
    return {"ticket": ticket, "expires_in": TICKET_TTL_SECONDS}


@app.get("/audio/{video_id}")
def stream_audio(
    video_id: str,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    ticket: Optional[str] = Query(default=None),
):
    authorize_audio(video_id, authorization, ticket)
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail=t("ar", "invalid_id_param"))
    path = CACHE_DIR / f"{video_id}.nq"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=t("ar", "audio_missing"))

    try:
        chunk_size, plaintext_size, nonce_prefix = read_nq_header(path)
    except (OSError, ValueError):
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail=t("ar", "cache_invalid"))

    if plaintext_size == 0:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=t("ar", "cache_empty"))

    touch_cache_access(video_id)

    range_header = request.headers.get("range")
    start, end, status_code = 0, plaintext_size - 1, 200
    if range_header:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not match or (not match.group(1) and not match.group(2)):
            return Response(status_code=416, headers={"Content-Range": f"bytes */{plaintext_size}"})
        if not match.group(1):
            suffix = int(match.group(2))
            if suffix <= 0:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{plaintext_size}"})
            start = max(0, plaintext_size - suffix)
        else:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else plaintext_size - 1
        if start >= plaintext_size or end < start:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{plaintext_size}"})
        end = min(end, plaintext_size - 1)
        status_code = 206

    length = end - start + 1
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "no-store",
        "Content-Type": "audio/mpeg",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{plaintext_size}"

    return StreamingResponse(
        iter_decrypted_range(path, start, length, chunk_size, plaintext_size, nonce_prefix),
        status_code=status_code,
        headers=headers,
        media_type="audio/mpeg",
    )


if __name__ == "__main__":
    print("=" * 60)
    print(f"🔥 تم تشغيل محرك نقاوة | المعالجة عبر: [{DEVICE.upper()}]")
    print(f"📁 مجلد الكاش المؤقت: {CACHE_DIR}")
    print(f"🎬 FFmpeg: {FFMPEG_BIN}")
    print(f"⏱️ الحد الأقصى لمدة الفيديو: {args.max_duration_seconds}s (0 = بلا حد)")
    print(f"💾 الحد الأقصى لحجم الكاش: {args.max_cache_mb} MB (0 = بلا حد)")
    print(f"🔑 حماية رمز الوصول: {'مفعّلة' if args.require_token else 'معطّلة (محلي)'}")
    print("=" * 60)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
