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
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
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

VERSION = "2.0.0"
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


def encrypt_file(source: Path, destination: Path) -> None:
    plaintext_size = source.stat().st_size
    nonce_prefix = os.urandom(8)
    header = HEADER_STRUCT.pack(NQ_MAGIC, NQ_CHUNK_SIZE, plaintext_size, nonce_prefix, b"\x00" * 8)

    with source.open("rb") as src, destination.open("wb") as dst:
        dst.write(header)
        chunk_index = 0
        while True:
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


def cleanup_cache(max_age_hours: int = 48) -> None:
    cutoff = time.time() - max_age_hours * 3600
    for item in CACHE_DIR.glob("*.nq"):
        try:
            if item.stat().st_mtime < cutoff or not is_valid_nq_cache(item):
                item.unlink(missing_ok=True)
        except OSError:
            pass
    for tmp_file in CACHE_DIR.glob("*.nq.tmp"):
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError:
            pass
    for prefix in ("naqawa_*", "temp_*"):
        for folder in CACHE_DIR.glob(prefix):
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)


_task_status: dict[str, dict] = {}
_task_lock = threading.RLock()
_active: set[str] = set()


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


def authorize(authorization: Optional[str]) -> None:
    if not args.require_token:
        return
    expected = f"Bearer {API_TOKEN}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="رمز الوصول غير صحيح أو مفقود")


def authorize_audio(video_id: str, authorization: Optional[str], ticket: Optional[str]) -> None:
    if not args.require_token:
        return
    if verify_audio_ticket(video_id, ticket):
        return
    authorize(authorization)


def validate_youtube_url(url: str) -> str:
    try:
        parsed = urlparse(url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="رابط الفيديو غير صالح") from exc
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in YOUTUBE_HOSTS:
        raise HTTPException(status_code=400, detail="يسمح بروابط YouTube فقط (HTTPS)")
    video_id: Optional[str] = None
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/")[0]
    elif parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get("v", [None])[0]
    else:
        match = re.match(r"^/(?:embed|shorts)/([A-Za-z0-9_-]{11})(?:/|$)", parsed.path)
        video_id = match.group(1) if match else None
    if not video_id or not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail="تعذر استخراج معرّف فيديو صالح")
    return video_id


def run_command(command: list[str], timeout: int = 7200) -> None:
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "unknown error")[-1200:]
        raise RuntimeError(detail.strip())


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


def download_audio_safe(video_id: str, raw_template: str, work_dir: Path) -> str:
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    cookie_file = find_cookies_file()
    js_runtimes = find_js_runtimes()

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
                ydl.download([canonical_url])

            downloaded = [
                p for p in glob.glob(str(work_dir / "raw.*"))
                if not p.endswith((".part", ".ytdl"))
            ]
            if downloaded:
                return downloaded[0]
        except Exception as exc:
            last_err = str(exc)
            continue

    raise RuntimeError(f"تعذر سحب المسار الصوتي مؤقتاً من YouTube: {last_err[-600:]}")

def background_processor(video_id: str) -> None:
    work_dir = Path(tempfile.mkdtemp(prefix=f"naqawa_{video_id}_", dir=CACHE_DIR))
    raw_template = str(work_dir / "raw.%(ext)s")
    cached = CACHE_DIR / f"{video_id}.nq"
    try:
        with _task_lock:
            _task_status[video_id] = {"status": "processing", "stage": "⬇️ جلب المسار الصوتي مؤقتاً للمعالجة..."}
        raw_file = download_audio_safe(video_id, raw_template, work_dir)

        wav_file = work_dir / "input.wav"
        with _task_lock:
            _task_status[video_id] = {"status": "processing", "stage": "🎛️ تجهيز الترددات للتحليل (WAV)..."}
        run_command([FFMPEG_BIN, "-y", "-i", raw_file, "-vn", "-ar", "44100", "-ac", "2", str(wav_file)])

        with _task_lock:
            _task_status[video_id] = {
                "status": "processing",
                "stage": "🧠 إزالة الموسيقى مع الاحتفاظ بالكلام البشري...",
            }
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
        result = subprocess.run(base_cmd + ["-d", DEVICE, str(wav_file)], capture_output=True, text=True, timeout=14400)
        if result.returncode != 0 and DEVICE == "cuda":
            with _task_lock:
                _task_status[video_id] = {
                    "status": "processing",
                    "stage": "⚠️ تعذرت المعالجة على GPU؛ تحويل تلقائي إلى CPU...",
                }
            result = subprocess.run(base_cmd + ["-d", "cpu", str(wav_file)], capture_output=True, text=True, timeout=14400)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "Demucs failed")[-1200:])

        vocals = glob.glob(str(work_dir / "**" / "vocals.wav"), recursive=True)
        if not vocals:
            raise RuntimeError("لم يعثر المحرك على مسار الكلام البشري الناتج")

        with _task_lock:
            _task_status[video_id] = {"status": "processing", "stage": "🔐 تجهيز وتشفير الكاش المؤقت..."}
        mp3_file = work_dir / "vocals.mp3"
        run_command([FFMPEG_BIN, "-y", "-i", vocals[0], "-codec:a", "libmp3lame", "-b:a", "192k", str(mp3_file)])

        temp_cache = cached.with_suffix(".nq.tmp")
        encrypt_file(mp3_file, temp_cache)
        os.replace(temp_cache, cached)

        with _task_lock:
            _task_status[video_id] = {"status": "ready", "video_id": video_id}
        print(f"✅ تمت معالجة المقطع بنجاح: {video_id}")
    except Exception as exc:
        print(f"❌ خطأ معالجة ({video_id}): {exc}")
        with _task_lock:
            _task_status[video_id] = {"status": "error", "detail": str(exc)[:1500]}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        with _task_lock:
            _active.discard(video_id)
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        gc.collect()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_notice_file()
    cleanup_cache(args.max_cache_hours)
    yield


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
    return {
        "status": "online",
        "service": "naqawa",
        "version": VERSION,
        "mode": "cloud" if args.host == "0.0.0.0" else "local",
        "device": DEVICE,
        "auth_required": bool(args.require_token),
        "cache_encrypted": True,
        "ffmpeg": FFMPEG_BIN,
    }


@app.get("/process")
@app.post("/process")
def process_video(
    url: str,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(default=None),
):
    authorize(authorization)
    video_id = validate_youtube_url(url)
    cached = CACHE_DIR / f"{video_id}.nq"
    if cached.is_file():
        if is_valid_nq_cache(cached):
            return {"status": "ready", "video_id": video_id}
        cached.unlink(missing_ok=True)
    with _task_lock:
        if video_id in _active:
            return {"status": "processing", "video_id": video_id, **_task_status.get(video_id, {})}
        _active.add(video_id)
        _task_status[video_id] = {"status": "processing", "stage": "تم تسجيل المهمة..."}
    background_tasks.add_task(background_processor, video_id)
    return {"status": "processing", "video_id": video_id}


@app.get("/status/{video_id}")
def status(video_id: str, authorization: Optional[str] = Header(default=None)):
    authorize(authorization)
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail="معرّف الفيديو غير صالح")
    cached = CACHE_DIR / f"{video_id}.nq"
    if cached.is_file():
        if is_valid_nq_cache(cached):
            return {"status": "ready", "video_id": video_id}
        cached.unlink(missing_ok=True)
    with _task_lock:
        data = _task_status.get(video_id)
    if data:
        return data
    return JSONResponse(status_code=404, content={"status": "error", "detail": "المهمة غير مسجلة"})


@app.post("/audio-ticket/{video_id}")
def create_audio_ticket(video_id: str, authorization: Optional[str] = Header(default=None)):
    authorize(authorization)
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=400, detail="معرّف الفيديو غير صالح")
    cached = CACHE_DIR / f"{video_id}.nq"
    if not is_valid_nq_cache(cached):
        if cached.is_file():
            cached.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail="الصوت المعالج غير موجود أو تعذر التحقق منه")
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
        raise HTTPException(status_code=400, detail="معرّف الفيديو غير صالح")
    path = CACHE_DIR / f"{video_id}.nq"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="الصوت المعالج غير موجود")

    try:
        chunk_size, plaintext_size, nonce_prefix = read_nq_header(path)
    except (OSError, ValueError):
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail="ملف الكاش غير صالح أو منتهي؛ أعد المعالجة")

    if plaintext_size == 0:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="ملف الصوت المعالج فارغ")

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
    print(f"🔑 حماية رمز الوصول: {'مفعّلة' if args.require_token else 'معطّلة (محلي)'}")
    print("=" * 60)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
