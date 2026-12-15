"""
ai_core.py — the Shell-Mind FastAPI server (product layer + engine wiring).

Responsibilities:
- Tier switching: CPU Lite / GPU Copilot / Agent Workstation,
    with zero-sum eviction — only one tier's models ever hold VRAM.
- Upload handling: extension whitelist, 25 MB cap, server-issued paths.
    /chat only ever opens files this server itself stored.
- RAG-lite context injection for uploaded documents (PDF / TXT / CSV).
- Append-only SQLite audit log of every interaction.
- Optional API-key auth + per-IP rate limiting to protect the GPU.

The copilot models load lazily on the first request of each tier, so the
server accepts connections within seconds of start.

Run single-worker from the repo root, then open http://localhost:8000
for the web UI (the API server serves the frontend itself):
    uvicorn primary_node.ai_core:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations
import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
import gc
import hmac
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Literal, Optional
import uuid

import anyio
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from workstation import paths

os.environ.setdefault("HF_HOME", str(paths.HF_HOME))
os.environ.setdefault("HF_HUB_CACHE", str(paths.HF_HUB_CACHE))
os.environ.setdefault("TRANSFORMERS_CACHE", str(paths.HF_HUB_CACHE))

from workstation.model_zoo import (
    has_model,                         # noqa: E402
    get_zoo, REGISTRY, role_key, active_models_summary,
)
from workstation.orchestrator import run_agentic_pipeline  # noqa: E402
import torch                                               # noqa: E402
from transformers import (                                 # noqa: E402
    AutoModelForCausalLM,
    AutoTokenizer,
    BitsAndBytesConfig,
    TextIteratorStreamer,
)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("shell-mind.server")

# ==========================================
# 1. AUDIT LOG (append-only SQLite)
# ==========================================

_audit_lock = threading.RLock()
_AUDIT_MAX_BYTES = int(os.environ.get("SHELL_MIND_AUDIT_MAX_BYTES", str(50 * 1024 * 1024)))


def init_db() -> None:
    with _audit_lock:
        conn = sqlite3.connect(paths.DB_PATH)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("""CREATE TABLE IF NOT EXISTS interactions
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             timestamp TEXT, compute_mode TEXT, prompt TEXT,
                             response TEXT, attached_file TEXT)""")
            try:
                conn.execute("ALTER TABLE interactions ADD COLUMN client TEXT DEFAULT 'unknown'")
            except sqlite3.OperationalError:
                pass
            conn.commit()
        finally:
            conn.close()
    log.info("audit log ready at %s", paths.DB_PATH)


def _rotate_audit_db_if_needed() -> None:
    """M-06: crash-safe WAL checkpoint + timestamped rotation under _audit_lock."""
    with _audit_lock:
        try:
            db = Path(paths.DB_PATH)
            if not db.is_file() or db.stat().st_size < _AUDIT_MAX_BYTES:
                return
            conn = sqlite3.connect(db)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.commit()
            except sqlite3.Error as exc:
                log.warning("audit WAL checkpoint failed before rotation: %s", exc)
            finally:
                conn.close()

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            rotated = db.with_name(f"{db.stem}.{stamp}{db.suffix}")
            db.rename(rotated)
            for sidecar in (Path(f"{db}-wal"), Path(f"{db}-shm")):
                sidecar.unlink(missing_ok=True)
            log.info("audit log rotated -> %s (size exceeded %d bytes)",
                     rotated, _AUDIT_MAX_BYTES)
        except OSError as exc:
            log.warning("audit rotation skipped: %s", exc)


def log_to_db(mode: str, prompt: str, response: str,
              attached_file: str = "None", client: str = "unknown") -> None:
    with _audit_lock:
        _rotate_audit_db_if_needed()
        conn = sqlite3.connect(paths.DB_PATH)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("""CREATE TABLE IF NOT EXISTS interactions
                            (id INTEGER PRIMARY KEY AUTOINCREMENT,
                             timestamp TEXT,
                             compute_mode TEXT,
                             prompt TEXT,
                             response TEXT,
                             attached_file TEXT,
                             client TEXT DEFAULT 'unknown')""")
            conn.execute(
                "INSERT INTO interactions (timestamp, compute_mode, prompt, response, attached_file, client) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), mode, prompt,
                 response, attached_file, client),
            )
            conn.commit()
        finally:
            conn.close()


init_db()

# ==========================================
# 2. UPLOAD HANDLING (server-issued paths only)
# ==========================================
ALLOWED_DOC_EXT = {".pdf", ".txt", ".csv"}
ALLOWED_IMG_EXT = {".jpeg", ".jpg", ".png", ".gif"}
ALLOWED_EXT = ALLOWED_DOC_EXT | ALLOWED_IMG_EXT
MAX_UPLOAD_BYTES = 25 * 1024 * 1024      # keep in sync with the frontend label
UPLOAD_MAX_AGE_S = 24 * 3600             # stale uploads are purged
UPLOADS_TOTAL_CAP_BYTES = 500 * 1024 * 1024   # disk-fill guard across ALL uploads
_MAX_UPLOAD_TOKEN_LEN = 128
_MAX_LEGACY_PATH_LEN = 1024

paths.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)


def _purge_stale_uploads() -> None:
    """Best-effort cleanup so the uploads directory never grows unbounded."""
    try:
        cutoff = time.time() - UPLOAD_MAX_AGE_S
        for f in paths.UPLOADS_DIR.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("upload purge failed: %s", exc)


_purge_stale_uploads()


def _uploads_dir_bytes() -> int:
    """Total bytes currently stored in uploads/ (disk-fill guard)."""
    total = 0
    try:
        for f in paths.UPLOADS_DIR.iterdir():
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def _save_upload(file: UploadFile, allowed: set | None = None,
                 client: str = "unknown") -> Path:
    """Validate and store an upload under a fresh UUID name in UPLOADS_DIR."""
    if allowed is None:
        allowed = ALLOWED_EXT
    if not file.filename:
        raise HTTPException(400, "upload has no filename")
    suffix = Path(file.filename).suffix.lower()
    if suffix not in allowed:
        raise HTTPException(
            415, f"file type '{suffix or '(none)'}' not allowed "
                 f"(allowed: {', '.join(sorted(allowed))})")

    _purge_stale_uploads()
    stored_total = _uploads_dir_bytes()
    if stored_total >= UPLOADS_TOTAL_CAP_BYTES:
        raise HTTPException(413, "server upload storage is full — try again later")
    save_path = paths.UPLOADS_DIR / f"{uuid.uuid4().hex}{suffix}"
    written = 0
    committed = False
    try:
        with open(save_path, "wb") as out:
            while chunk := file.file.read(1024 * 1024):
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        413, f"upload exceeds the "
                             f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit")
                if stored_total + written > UPLOADS_TOTAL_CAP_BYTES:
                    raise HTTPException(413, "server upload storage limit reached")
                out.write(chunk)

        with open(save_path, "rb") as _hf:
            head = _hf.read(16)  # RA-12
        if suffix == ".pdf":
            if not head.startswith(b"%PDF"):
                raise HTTPException(415, "file extension is .pdf but content is not a PDF")
        elif suffix in {".png", ".jpg", ".jpeg", ".gif"}:
            try:
                from PIL import Image
                Image.MAX_IMAGE_PIXELS = 40_000_000  # RA-12
                with Image.open(save_path) as im:
                    im.verify()
                # I-02: verify() skips full pixel decode; reopen and load()
                # within the 40 MP cap so corrupt pixel streams fail at upload.
                with Image.open(save_path) as im:
                    im.load()
            except HTTPException:
                raise
            except Exception as exc:
                try:
                    log_to_db(
                        "UPLOAD_REJECTED",
                        file.filename,
                        f"(invalid image: {type(exc).__name__})",
                        save_path.name,
                        client=client,
                    )
                except Exception:
                    log.warning("failed to audit rejected image upload")
                raise HTTPException(
                    415, "file extension looks like an image but content is not valid"
                )
        committed = True
        return save_path
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(500, f"failed to store upload: {exc}") from exc
    finally:
        if not committed:
            save_path.unlink(missing_ok=True)


def _validated_upload(path_str: Optional[str]) -> Optional[Path]:
    """Resolve a client-supplied upload token to a file this server stored.

    Preferred form: opaque UUID filename returned by /upload* (no directories).
    Legacy absolute paths under UPLOADS_DIR are still accepted.
    Paths outside UPLOADS_DIR or malformed tokens → 400. Missing file → 404.
    """
    if not path_str:
        return None
    s = path_str.strip()
    if not s:
        return None
    if "\x00" in s:
        raise HTTPException(
            400, "invalid upload path token — upload the file via /upload or /upload_image first")

    norm = s.replace("\\", "/")
    is_legacy = norm.startswith("/") or norm.startswith("..") or "/" in norm
    max_len = _MAX_LEGACY_PATH_LEN if is_legacy else _MAX_UPLOAD_TOKEN_LEN
    if len(s) > max_len:
        raise HTTPException(
            400, "upload path token is too long — upload the file via /upload or /upload_image first")

    try:
        uploads_root = paths.UPLOADS_DIR.resolve()
        if is_legacy:
            resolved = Path(s).resolve()
            if uploads_root not in resolved.parents:
                raise HTTPException(
                    400, "path was not issued by this server — "
                         "upload the file via /upload or /upload_image first")
            if not resolved.is_file():
                raise HTTPException(404, "uploaded file is no longer available")
            return resolved

        resolved = (paths.UPLOADS_DIR / Path(norm).name).resolve()
        if uploads_root not in resolved.parents and resolved.parent != uploads_root:
            raise HTTPException(
                400, "path was not issued by this server — "
                     "upload the file via /upload or /upload_image first")
        if not resolved.is_file():
            raise HTTPException(404, "uploaded file no longer exists — upload it again")
        return resolved
    except HTTPException:
        raise
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(
            400, "path was not issued by this server — "
                 "upload the file via /upload or /upload_image first")


@dataclass(frozen=True)
class _DocContext:
    text: str
    ok: bool = True
    warning: Optional[str] = None


def _document_context(doc: Optional[Path]) -> _DocContext:
    """RAG-lite: first 3 pages of a PDF, or the first 3 000 chars of a
    plain-text document, injected into the prompt (L-06: explicit status)."""
    if doc is None:
        return _DocContext(text="", ok=True, warning=None)
    try:
        if doc.suffix.lower() == ".pdf":
            import pypdf
            with open(doc, "rb") as f:
                reader = pypdf.PdfReader(f)
                text = "".join(page.extract_text() or ""
                               for page in reader.pages[:3])
        else:
            text = doc.read_text(errors="ignore")
        if not text.strip():
            return _DocContext(
                text="",
                ok=False,
                warning=f"Document '{doc.name}' could not be read (no extractable text).",
            )
        return _DocContext(
            text=(f"\n\n[CONTEXT FROM UPLOADED DOCUMENT '{doc.name}']:\n"
                  f"{text[:3000]}\n\n"),
            ok=True,
            warning=None,
        )
    except Exception as exc:
        log.warning("failed to extract context from %s: %s", doc.name, exc)
        return _DocContext(
            text="",
            ok=False,
            warning=f"Document '{doc.name}' could not be read ({type(exc).__name__}).",
        )


# ==========================================
# 3. RATE LIMITING (protect the GPU from abuse)
# ==========================================
_RATE_LIMIT = int(os.environ.get("SHELL_MIND_RATE_LIMIT", "20"))
_RATE_WINDOW = float(os.environ.get("SHELL_MIND_RATE_WINDOW", "60"))
_TRUSTED_PROXIES = {
    ip.strip()
    for ip in os.environ.get("SHELL_MIND_TRUSTED_PROXIES", "").split(",")
    if ip.strip()
}
_rate_hits: dict[str, deque] = {}
_rate_lock = threading.Lock()
_last_rate_sweep = 0.0


def _client_ip(request: Request) -> str:
    """L-14: use socket peer by default; honor X-Forwarded-For only from configured trusted proxies."""
    peer = request.client.host if request and request.client else "unknown"
    if _TRUSTED_PROXIES and peer in _TRUSTED_PROXIES:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            for hop in reversed(hops):
                if hop not in _TRUSTED_PROXIES:
                    return hop
            if hops:
                return hops[0]
    return peer


def _sweep_rate_hits_locked(now: float) -> int:
    """Drop IPs whose newest hit is older than the window. Caller holds _rate_lock."""
    global _last_rate_sweep
    cutoff = now - _RATE_WINDOW
    dead = [ip for ip, q in _rate_hits.items() if not q or q[-1] < cutoff]
    for ip in dead:
        _rate_hits.pop(ip, None)
    _last_rate_sweep = now
    return len(dead)


def _sweep_rate_hits() -> int:
    """Drop IPs whose newest hit is older than the window. Returns count."""
    now = time.monotonic()
    with _rate_lock:
        return _sweep_rate_hits_locked(now)


def _check_rate_limit(client_ip: str) -> float | None:
    if _RATE_LIMIT <= 0:
        return None
    now = time.monotonic()
    with _rate_lock:
        if now - _last_rate_sweep >= _RATE_WINDOW:
            _sweep_rate_hits_locked(now)
        q = _rate_hits.get(client_ip)
        if q is not None:
            while q and q[0] < now - _RATE_WINDOW:
                q.popleft()
            if not q:
                _rate_hits.pop(client_ip, None)
                q = None
        if q is not None and len(q) >= _RATE_LIMIT:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"rate limit exceeded — max {_RATE_LIMIT} requests per "
                    f"{int(_RATE_WINDOW)}s from your address. Wait and retry."
                ),
                headers={"Retry-After": str(int(_RATE_WINDOW))},
            )
        if q is None:
            q = deque()
            _rate_hits[client_ip] = q
        q.append(now)
        return now


def _rollback_rate_hit(client_ip: str, stamp: float | None) -> None:
    """Undo a rate-limit consumption (e.g. request rejected as 503 busy)."""
    if stamp is None or _RATE_LIMIT <= 0:
        return
    with _rate_lock:
        q = _rate_hits.get(client_ip)
        if not q:
            return
        for i in range(len(q) - 1, -1, -1):
            if q[i] == stamp:
                del q[i]
                break
        if not q:
            _rate_hits.pop(client_ip, None)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async def _sweeper_loop():
        interval = max(_RATE_WINDOW, 30.0)
        while True:
            await asyncio.sleep(interval)
            try:
                _sweep_rate_hits()
            except Exception:
                log.exception("rate sweeper iteration failed")

    sweeper = asyncio.create_task(_sweeper_loop())
    try:
        yield
    finally:
        sweeper.cancel()
        with suppress(asyncio.CancelledError):
            await sweeper

# ==========================================
# 3b. PROMPT SANITIZATION (streaming tradeoff #3 / M-09)
# ==========================================
_TURN_TOKEN_RE = re.compile(
    r"<\s*\|?\s*/?\s*(?:think|im_end|endoftext|im_start|"
    r"system|assistant|user)\s*\|?\s*>",
    re.IGNORECASE)

_tok_re_cache: tuple[int, Optional[re.Pattern]] = (0, None)


def _neutralize_token(match: re.Match) -> str:
    s = match.group(0)
    if s.startswith("<"):
        return "\uff1c" + s[1:]
    if s.startswith("["):
        return "\uff3b" + s[1:]
    return s[0] + "\u200b" + s[1:]


def _tokenizer_token_re(tok: Any) -> Optional[re.Pattern]:
    """Build (and cache) a regex for the loaded tokenizer's special/added tokens."""
    global _tok_re_cache
    if tok is None:
        return None
    tok_id = id(tok)
    if _tok_re_cache[0] == tok_id:
        return _tok_re_cache[1]

    raw_tokens: set[str] = set()
    for attr in ("all_special_tokens", "additional_special_tokens"):
        vals = getattr(tok, attr, None)
        if isinstance(vals, (list, tuple, set)):
            for v in vals:
                if isinstance(v, str) and len(v) >= 2:
                    raw_tokens.add(v)
    added_enc = getattr(tok, "added_tokens_encoder", None)
    if isinstance(added_enc, dict):
        for v in added_enc.keys():
            if isinstance(v, str) and len(v) >= 2:
                raw_tokens.add(v)
    added_dec = getattr(tok, "added_tokens_decoder", None)
    if isinstance(added_dec, dict):
        for v in added_dec.values():
            content = getattr(v, "content", v)
            if isinstance(content, str) and len(content) >= 2:
                raw_tokens.add(content)

    pattern = (
        re.compile("|".join(re.escape(t) for t in sorted(raw_tokens, key=len, reverse=True)))
        if raw_tokens
        else None
    )
    _tok_re_cache = (tok_id, pattern)
    return pattern


def _sanitize_prompt(text: str, tok: Any = None) -> str:
    """Neutralize chat-template control tokens in untrusted text (S3 / M-09)."""
    if not text:
        return text
    try:
        out = _TURN_TOKEN_RE.sub(_neutralize_token, text)
        active_tok = tok if tok is not None else tokenizer
        tok_re = _tokenizer_token_re(active_tok)
        if tok_re is not None:
            out = tok_re.sub(_neutralize_token, out)
        return out
    except Exception:                                   # noqa: BLE001
        return text


# ==========================================
# 3c. STREAMING STOP CRITERION (streaming tradeoff #2)
# ==========================================
class _StopOnEvent:
    """torch `StoppingCriteria` that ends generation when the client
    disconnects (S2)."""

    def __init__(self, event: threading.Event):
        self._event = event

    def __call__(self, input_ids, scores, **kwargs) -> bool:
        return self._event.is_set()


def _stop_criteria(abort_event: threading.Event):
    """Build the stopping-criteria container for a bound abort event."""
    try:
        from transformers import StoppingCriteria, StoppingCriteriaList
    except ImportError:
        return [_StopOnEvent(abort_event)]

    class _Bound(_StopOnEvent, StoppingCriteria):
        pass

    return StoppingCriteriaList([_Bound(abort_event)])


# ==========================================
# 4. FASTAPI SETUP & HARDWARE DETECTION
# ==========================================
app = FastAPI(title="Shell-Mind", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)  # RA-11

API_KEY = os.environ.get("SHELL_MIND_API_KEY")
_PROTECTED_PATHS = {"/chat", "/upload", "/upload_image", "/chat/stream"}

_cors_origins = (
    ["*"]
    if API_KEY
    else ["http://localhost:8000", "http://127.0.0.1:8000"]
)

_UPLOAD_PATHS = {"/upload", "/upload_image"}
_UPLOAD_BODY_CAP = 26 * 1024 * 1024   # 25 MB file + multipart overhead


def _keys_match(supplied: Optional[str], expected: Optional[str]) -> bool:
    """M-04: constant-time byte comparison so non-ASCII headers return 401, not 500."""
    if not supplied or not expected:
        return False
    try:
        return hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8"))
    except (UnicodeEncodeError, TypeError):
        return False


@app.middleware("http")
async def _limit_body_size(request: Request, call_next):
    """Path-aware body cap (N1). Closes chunked Transfer-Encoding bypass (R1)."""
    if request.method in ("POST", "PUT", "PATCH"):
        path = request.url.path
        if path in _UPLOAD_PATHS:
            limit = _UPLOAD_BODY_CAP
        elif path in _PROTECTED_PATHS:
            limit = 1_000_000
        else:
            limit = None
        if limit is not None:
            te = (request.headers.get("transfer-encoding") or "").lower()
            if "chunked" in te:
                return JSONResponse(
                    {"detail": "chunked transfer encoding is not allowed; "
                               "send Content-Length"},
                    status_code=411,
                )
            cl = request.headers.get("content-length")
            if cl is None:
                return JSONResponse(
                    {"detail": "Content-Length required"},
                    status_code=411,
                )
            try:
                n = int(cl)
            except ValueError:
                return JSONResponse({"detail": "invalid Content-Length"}, status_code=400)
            if n > limit:
                mb = max(1, limit // (1024 * 1024))
                return JSONResponse(
                    {"detail": f"request body too large (max {mb} MB)"},
                    status_code=413,
                )
    return await call_next(request)


HAS_GPU = torch.cuda.is_available()


@app.middleware("http")
async def _require_api_key(request: Request, call_next):
    if request.method == "OPTIONS":
        return await call_next(request)
    if API_KEY and request.url.path in _PROTECTED_PATHS:
        supplied = request.headers.get("x-api-key", "")
        if not _keys_match(supplied, API_KEY):
            return JSONResponse(
                {"detail": "invalid or missing API key (X-API-Key header). "
                           "If the key was rotated, update it on this device."},
                status_code=401)
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _add_security_headers(request: Request, call_next):
    """L-09: apply security headers to every response (API, static, and errors)."""
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    extra_connect = os.environ.get("SHELL_MIND_CSP_CONNECT", "").strip()
    connect_src = "'self'" + (f" {extra_connect}" if extra_connect else "")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        f"script-src 'self'; connect-src {connect_src}",
    )
    return resp


# ==========================================
# 5. COPILOT TIERS (lazy-loaded, zero-sum with the agent zoo)
# ==========================================
def _copilot_id(tier: str) -> str:
    """Resolve copilot HF id at call time (RA-07) so models.json edits apply."""
    role = "copilot_gpu" if tier == "gpu" else "copilot_cpu"
    return REGISTRY[role_key(role)].hf_id


model: Any = None
tokenizer: Any = None
_copilot_key: Dict[str, Optional[str]] = {"tier": None}   # None | "gpu" | "cpu"
_tier: Dict[str, str] = {"current": "cpu" if not HAS_GPU else "copilot-idle"}

GEN_LOCK = threading.Lock()
_GEN_JOIN_TIMEOUT_S = float(os.environ.get("SHELL_MIND_GEN_JOIN_TIMEOUT_S", "30"))
_MAX_INPUT_TOKENS = int(os.environ.get("SHELL_MIND_MAX_INPUT_TOKENS", "6000"))
_busy_since: Dict[str, Optional[float]] = {"t": None}   # for queue feedback
_gen_owner: Dict[str, Optional[str]] = {"token": None}

# M-03: track live model.generate() epochs so a wedged thread cannot have its
# model evicted / CUDA cache freed out from under it.
_gen_epoch_lock = threading.Lock()
_gen_in_flight = 0
_gen_join_timeouts: int = 0   # M-03: increments on every join-timeout event


def _assert_no_live_generation() -> None:
    with _gen_epoch_lock:
        if _gen_in_flight > 0:
            raise HTTPException(
                status_code=503,
                detail="previous generation is still unwinding on the GPU — retry shortly.",
                headers={"Retry-After": "15"},
            )


def _is_oom_error(exc: BaseException) -> bool:
    cuda_oom = getattr(getattr(torch, "cuda", None), "OutOfMemoryError", None)
    if isinstance(cuda_oom, type) and isinstance(exc, cuda_oom):
        return True
    return isinstance(exc, RuntimeError) and "out of memory" in str(exc).lower()


def _input_token_count(inputs: Any) -> int:
    ids = inputs.get("input_ids") if isinstance(inputs, dict) else getattr(inputs, "input_ids", None)
    shape = getattr(ids, "shape", None)
    if shape and len(shape) >= 2:
        return int(shape[1])
    return 0


def _note_zoo(event: str) -> None:
    """Record copilot swaps on the zoo's VRAM timeline (GPU hosts only)."""
    if not HAS_GPU:
        return
    try:
        get_zoo().note(event)
    except Exception:
        pass


def _evict_copilot() -> None:
    global model, tokenizer
    _assert_no_live_generation()
    had_model = model is not None
    model = None
    tokenizer = None
    if had_model:
        gc.collect(); gc.collect()
        if HAS_GPU:
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
        _note_zoo("copilot:unloaded")
    _copilot_key["tier"] = None


def _ensure_copilot(want: str) -> None:
    """Load the requested copilot tier, evicting whatever currently
    owns GPU memory (previous copilot or agent-zoo models)."""
    global model, tokenizer
    _assert_no_live_generation()
    if want == "gpu" and not HAS_GPU:
        want = "cpu"
    if _copilot_key["tier"] == want and model is not None and tokenizer is not None:
        return

    _evict_copilot()
    if HAS_GPU:
        zoo = get_zoo()
        zoo.unload_worker()
        zoo.unload_resident()

    model_id = _copilot_id(want)
    if want == "gpu":
        quant = BitsAndBytesConfig(load_in_4bit=True,
                                   bnb_4bit_compute_dtype=torch.bfloat16,
                                   bnb_4bit_quant_type="nf4")
        device_map: Any = {"": 0}
        dtype: Any = torch.bfloat16
    else:
        quant = None
        device_map = {"": "cpu"}
        dtype = torch.float32

    t0 = time.perf_counter()
    log.info("loading copilot (%s): %s ...", want, model_id)
    # L-05: load into locals first so a failed model load never leaves a stale tokenizer bound.
    new_tokenizer = AutoTokenizer.from_pretrained(model_id)
    new_model = AutoModelForCausalLM.from_pretrained(
        model_id, quantization_config=quant, device_map=device_map,
        torch_dtype=dtype)
    tokenizer = new_tokenizer
    model = new_model
    _copilot_key["tier"] = want
    _tier["current"] = want
    _note_zoo(f"copilot:{want}")
    log.info("copilot '%s' ready in %.1fs", want, time.perf_counter() - t0)

# ==========================================
# 6. API ENDPOINTS
# ==========================================
class UserRequest(BaseModel):
    prompt: str = Field(..., max_length=32_000)
    mode: Literal["cpu", "gpu", "agent"] = "gpu"
    image_path: Optional[str] = None
    document_path: Optional[str] = None


@app.get("/health")
def health_check(request: Request) -> Dict[str, Any]:
    """Minimal public payload when API_KEY is set and the caller is unauthenticated.
    Full telemetry (VRAM, models, roles) requires a valid X-API-Key (M10)."""
    busy = _busy_since["t"] is not None
    if API_KEY:
        provided = request.headers.get("X-API-Key") or request.headers.get("x-api-key")
        if not _keys_match(provided, API_KEY):
            return {
                "status": "ok",
                "busy": busy,
                "auth_required": True,
            }
    try:
        effective_roles = {
            r: role_key(r) for r in (
                "router", "vision", "code", "reasoning",
                "critic", "copilot_gpu", "copilot_cpu",
            )
        }
    except Exception:
        effective_roles = {}
    info: Dict[str, Any] = {
        "status": "ok",
        "tier": _tier["current"],
        "gpu": HAS_GPU,
        "auth_required": bool(API_KEY),
        "busy": busy,
        "gen_join_timeouts": _gen_join_timeouts,
        "models": active_models_summary(),
        "roles_effective": effective_roles,
    }
    if HAS_GPU:
        try:
            info.update(get_zoo().status())
        except Exception:
            pass
    return info


@app.post("/upload_image")
def upload_image_endpoint(request: Request,
                          file: UploadFile = File(...)) -> Dict[str, str]:
    client_ip = _client_ip(request)
    _check_rate_limit(client_ip)
    return {"image_path": _save_upload(file, ALLOWED_IMG_EXT, client=client_ip).name}


@app.post("/upload")
def upload_document_endpoint(request: Request,
                             file: UploadFile = File(...)) -> Dict[str, str]:
    client_ip = _client_ip(request)
    _check_rate_limit(client_ip)
    return {"document_path": _save_upload(file, ALLOWED_DOC_EXT, client=client_ip).name,
            "status": "stored_for_processing"}


@app.post("/chat/stream")
async def ask_ai_stream(request: UserRequest, http_request: Request):
    """SSE streaming variant of /chat — copilot modes only."""
    client_ip = _client_ip(http_request)
    rate_stamp = _check_rate_limit(client_ip)

    if request.mode == "agent":
        _rollback_rate_hit(client_ip, rate_stamp)
        return JSONResponse(
            status_code=400,
            content={
                "error": "unsupported_mode",
                "detail": "Streaming not supported in agent mode — use /chat",
            },
        )

    if not GEN_LOCK.acquire(blocking=False):
        waited = (time.monotonic() - _busy_since["t"]
                  if _busy_since["t"] else 0)
        _rollback_rate_hit(client_ip, rate_stamp)
        raise HTTPException(
            status_code=503,
            detail=f"server busy (running ~{int(waited)}s). Retry shortly.",
            headers={"Retry-After": "60"},
        )

    my_token = uuid.uuid4().hex
    _gen_owner["token"] = my_token
    _busy_since["t"] = time.monotonic()

    _release_guard = threading.Lock()
    _released = False
    worker_dispatched = False
    response_returned = False

    def _release_once(reason: str = "") -> None:
        nonlocal _released
        with _release_guard:
            if _released:
                return
            _released = True
        _busy_since["t"] = None
        if _gen_owner.get("token") == my_token:
            _gen_owner["token"] = None
        try:
            GEN_LOCK.release()
        except RuntimeError:
            log.warning("GEN_LOCK release race ignored (%s)", reason)
        else:
            if reason:
                log.debug("GEN_LOCK released (%s)", reason)

    try:
        doc = _validated_upload(request.document_path)
        img = _validated_upload(request.image_path)
        if doc is not None:
            suf = doc.suffix.lower()
            if suf in {".png", ".jpg", ".jpeg", ".gif"}:
                raise HTTPException(400, "Images must go via image_path")
            if suf not in {".pdf", ".txt", ".csv"}:
                raise HTTPException(400, "document_path only accepts .pdf/.txt/.csv")
        if img is not None:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "unsupported_attachment",
                    "detail": "Images only work in agent mode",
                },
            )

        effective = request.mode
        if effective == "gpu" and not HAS_GPU:
            effective = "cpu"
        copilot_role = "copilot_gpu" if effective == "gpu" else "copilot_cpu"
        if not has_model(role_key(copilot_role)):
            return JSONResponse(
                status_code=503,
                content={
                    "error": "model_not_cached",
                    "detail": f"{effective} copilot not cached",
                },
            )

        await anyio.to_thread.run_sync(_ensure_copilot, effective)

        # L-06 + S3 / M-09: extract document status and sanitize with loaded tokenizer.
        doc_res = _document_context(doc)
        doc_warning = doc_res.warning
        file_logged = (
            f"{doc.name} [document could not be read]"
            if (doc is not None and doc_warning)
            else (doc.name if doc else "None")
        )
        doc_context = _sanitize_prompt(doc_res.text, tokenizer)
        final_prompt = _sanitize_prompt(request.prompt, tokenizer) + doc_context

        messages = [
            {"role": "system", "content": "You are a highly capable coding assistant."},
            {"role": "user", "content": final_prompt},
        ]
        formatted_prompt = tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(formatted_prompt, return_tensors="pt")
        input_length = _input_token_count(inputs)
        if input_length > _MAX_INPUT_TOKENS:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "context_too_long",
                    "detail": (
                        f"Input is {input_length} tokens, exceeding the "
                        f"{_MAX_INPUT_TOKENS}-token limit. Shorten the "
                        "prompt or attached document and retry."
                    ),
                },
            )
        inputs = inputs.to(model.device)

        streamer = TextIteratorStreamer(
            tokenizer, skip_prompt=True, skip_special_tokens=True, timeout=300,
        )

        abort_event = threading.Event()
        loop = asyncio.get_running_loop()
        pump_queue: asyncio.Queue = asyncio.Queue()

        def _emit(item) -> None:
            """Thread-safe handoff: worker threads -> event loop."""
            try:
                loop.call_soon_threadsafe(pump_queue.put_nowait, item)
            except RuntimeError:
                pass

        # --- thread 1: run generate() (never consumes the streamer) ------
        gen_error: list[str] = []
        gen_thread: threading.Thread | None = None

        def _run_generate() -> None:
            global _gen_in_flight
            with _gen_epoch_lock:
                _gen_in_flight += 1
            try:
                with torch.inference_mode():
                    model.generate(
                        **inputs,
                        max_new_tokens=1500,
                        do_sample=True,
                        temperature=0.6,
                        pad_token_id=tokenizer.eos_token_id,
                        streamer=streamer,
                        stopping_criteria=_stop_criteria(abort_event),
                    )
            except Exception as exc:                     # noqa: BLE001
                if _is_oom_error(exc):
                    log.warning("streaming generation OOM: %s", exc)
                    gc.collect()
                    if HAS_GPU:
                        torch.cuda.empty_cache()
                log.exception("streaming generation failed")
                gen_error.append(f"{type(exc).__name__}: {exc}")
                try:
                    streamer.end()
                except Exception:                       # noqa: BLE001
                    pass
            finally:
                with _gen_epoch_lock:
                    _gen_in_flight = max(0, _gen_in_flight - 1)

        # --- thread 2: pump streamer tokens to the event loop ------------
        def _pump_stream() -> None:
            """Sole releaser of GEN_LOCK after dispatch."""
            global _gen_join_timeouts
            accumulated: list[str] = []
            outcome = "error"
            try:
                for tok in streamer:
                    accumulated.append(tok)
                    _emit(tok)
                gen_thread.join(timeout=_GEN_JOIN_TIMEOUT_S)
                if gen_thread.is_alive():
                    with _gen_epoch_lock:
                        _gen_join_timeouts += 1
                        timeout_count = _gen_join_timeouts
                    log.error(
                        "generate() did not return within %ss of stream "
                        "end — releasing GEN_LOCK; model eviction stays "
                        "blocked until the thread finishes (M-03). "
                        "timeout_count=%d",
                        _GEN_JOIN_TIMEOUT_S, timeout_count)
                if gen_error:
                    outcome = "error"
                elif abort_event.is_set():
                    outcome = "aborted"
                else:
                    outcome = "completed"
            except Exception:                           # noqa: BLE001
                log.exception("stream pump failed")
                outcome = "error"
            finally:
                try:
                    streamer.end()
                except Exception:                       # noqa: BLE001
                    pass
                full_reply = "".join(accumulated).strip()
                try:
                    if outcome == "completed":
                        logged_reply = full_reply or "(no output)"
                    else:
                        logged_reply = f"({outcome}: {full_reply})"
                    log_to_db(request.mode.upper(), request.prompt,
                              logged_reply, file_logged, client=client_ip)
                except Exception:                       # noqa: BLE001
                    log.warning("stream audit-log write failed")
                _release_once("worker-finally")
                if outcome == "error":
                    if gen_error and (
                        "OutOfMemory" in gen_error[0]
                        or "out of memory" in gen_error[0].lower()
                    ):
                        _emit(("error",
                               "GPU out of memory — shorten the prompt or "
                               "attached document and retry"))
                    else:
                        _emit(("error", "generation failed — see server log"))
                else:
                    _emit(("done", full_reply))
                _emit(None)

        async def event_generator():
            nonlocal worker_dispatched, gen_thread
            try:
                gen_thread = threading.Thread(target=_run_generate,
                                               daemon=True)
                pump_thread = threading.Thread(target=_pump_stream, daemon=True)
                # H-01: only transfer lock ownership after both starts succeed.
                # A failed Thread.start left GEN_LOCK held forever in v1.3.3.
                try:
                    gen_thread.start()
                    pump_thread.start()
                except BaseException as start_exc:
                    log.error("worker thread start failed: %s", start_exc)
                    abort_event.set()
                    worker_dispatched = False
                    for th in (gen_thread, pump_thread):
                        if th is not None and th.is_alive():
                            th.join(timeout=2.0)
                    _release_once("thread-start-failed")
                    yield (
                        "data: "
                        + json.dumps({
                            "error": (
                                "server busy — could not start generation "
                                "worker; retry in a moment"
                            )
                        })
                        + "\n\n"
                    )
                    return
                worker_dispatched = True

                while True:
                    item = await pump_queue.get()
                    if item is None:
                        break
                    if isinstance(item, tuple):
                        kind, payload = item
                        if kind == "error":
                            yield f"data: {json.dumps({'error': payload})}\n\n"
                            break
                        done_frame: Dict[str, Any] = {'done': True, 'answer': payload}
                        if doc_warning:
                            done_frame['document_warning'] = doc_warning
                        yield f"data: {json.dumps(done_frame)}\n\n"
                        continue
                    yield f"data: {json.dumps({'token': item})}\n\n"
            except GeneratorExit:
                abort_event.set()
                log.info(
                    "client disconnected mid-stream; abort event set — "
                    "generation stops at the next forward pass"
                )
                raise
            except asyncio.CancelledError:
                abort_event.set()
                raise

        async def _defensive_cleanup() -> None:
            """Release only if the worker was never dispatched."""
            if not worker_dispatched:
                _release_once("defensive-never-dispatched")
                log.warning(
                    "defensive lock release: worker never dispatched "
                    "(client gone before stream body started)"
                )

        response = StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            background=BackgroundTask(_defensive_cleanup),
        )
        response_returned = True
        return response

    finally:
        # M-01: runs on HTTPException, Exception, and asyncio.CancelledError.
        if not response_returned and not worker_dispatched:
            _release_once("pre-dispatch")


@app.post("/chat")
def ask_ai(request: UserRequest, http_request: Request) -> Any:
    client_ip = _client_ip(http_request)
    rate_stamp = _check_rate_limit(client_ip)

    if not GEN_LOCK.acquire(blocking=False):
        waited = (time.monotonic() - _busy_since["t"]
                  if _busy_since["t"] else 0)
        _rollback_rate_hit(client_ip, rate_stamp)
        raise HTTPException(
            status_code=503,
            detail=(
                f"server is busy with another request "
                f"(running for ~{int(waited)}s). Retry in a moment."
            ),
            headers={"Retry-After": "60"},
        )
    _busy_since["t"] = time.monotonic()
    try:
        doc = _validated_upload(request.document_path)
        img = _validated_upload(request.image_path)
        if doc is not None:
            suf = doc.suffix.lower()
            if suf in {".png", ".jpg", ".jpeg", ".gif"}:
                raise HTTPException(
                    400,
                    "Images must be sent via image_path, not document_path",
                )
            if suf not in {".pdf", ".txt", ".csv"}:
                raise HTTPException(
                    400,
                    f"document_path only accepts .pdf, .txt, .csv (got '{suf}')",
                )

        # --- TIER 3: AGENT WORKSTATION ---
        if request.mode == "agent":
            if not HAS_GPU:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "unsupported_mode",
                        "detail": (
                            "The Agent Workstation requires CUDA. "
                            "Use mode 'cpu' or 'gpu' on this host."
                        ),
                    },
                )
            if _tier["current"] != "agent":
                _evict_copilot()
                _tier["current"] = "agent"

            doc_res = _document_context(doc)
            doc_warning = doc_res.warning
            file_logged = (
                f"{doc.name} [document could not be read]"
                if (doc is not None and doc_warning)
                else (doc.name if doc else (img.name if img else "None"))
            )
            doc_context = _sanitize_prompt(doc_res.text)
            try:
                result = run_agentic_pipeline(
                    _sanitize_prompt(request.prompt),
                    image_path=str(img) if img else None,
                    document_context=doc_context)
                answer_text = (f"🤖 Agent Workstation "
                               f"[{str(result.get('task', 'agent')).upper()}]\n\n"
                               f"{result.get('answer', '')}")
                log_to_db("Agent Pipeline", request.prompt, answer_text,
                          file_logged, client=client_ip)
                resp_body: Dict[str, Any] = {
                    "answer": answer_text,
                    "stages": result.get("stages"),
                    "total_s": result.get("total_s"),
                }
                if doc_warning:
                    resp_body["document_warning"] = doc_warning
                return resp_body
            except Exception as exc:
                log.exception("agent pipeline failed")
                err_name = type(exc).__name__
                del exc
                get_zoo().purge()
                log_to_db("Agent Pipeline", request.prompt,
                          f"(error: {err_name})", file_logged, client=client_ip)
                return JSONResponse(
                    status_code=500,
                    content={
                        "error": "agent_pipeline_failed",
                        "detail": f"Agent pipeline error ({err_name}). VRAM purged — try again.",
                    },
                )
            finally:
                # L-04: agent pipeline unloads its models on exit; don't leave /health stuck on "agent".
                _tier["current"] = "copilot-idle"

        # --- TIER 1 & 2: CPU LITE / GPU COPILOT ---
        effective = request.mode
        if effective == "gpu" and not HAS_GPU:
            effective = "cpu"
        copilot_role = "copilot_gpu" if effective == "gpu" else "copilot_cpu"
        if request.mode in ("gpu", "cpu") and not has_model(role_key(copilot_role)):
            return JSONResponse(
                status_code=503,
                content={
                    "error": "model_not_cached",
                    "detail": (
                        f"The {effective} copilot model is not in the local cache yet. "
                        "Preload it once on this machine, then retry."
                    ),
                },
            )
        if img is not None:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "unsupported_attachment",
                    "detail": (
                        "Image attachments only work in Agent mode. "
                        "Switch to 'Agent' and re-send, or remove the attachment."
                    ),
                },
            )

        _ensure_copilot(effective)

        # L-06 + S3 / M-09: extract document status and sanitize with loaded tokenizer.
        doc_res = _document_context(doc)
        doc_warning = doc_res.warning
        file_logged = (
            f"{doc.name} [document could not be read]"
            if (doc is not None and doc_warning)
            else (doc.name if doc else "None")
        )
        doc_context = _sanitize_prompt(doc_res.text, tokenizer)
        final_prompt = _sanitize_prompt(request.prompt, tokenizer) + doc_context

        messages = [
            {"role": "system",
             "content": "You are a highly capable coding assistant."},
            {"role": "user", "content": final_prompt},
        ]
        try:
            formatted_prompt = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True)
            inputs = tokenizer(formatted_prompt, return_tensors="pt")
            input_length = _input_token_count(inputs)
            if input_length > _MAX_INPUT_TOKENS:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "context_too_long",
                        "detail": (
                            f"Input is {input_length} tokens, exceeding the "
                            f"{_MAX_INPUT_TOKENS}-token limit. Shorten the "
                            "prompt or attached document and retry."
                        ),
                    },
                )
            inputs = inputs.to(model.device)
            with torch.inference_mode():
                outputs = model.generate(**inputs, max_new_tokens=1500,
                                         do_sample=True, temperature=0.6,
                                         pad_token_id=tokenizer.eos_token_id)
            reply = tokenizer.decode(outputs[0][input_length:],
                                     skip_special_tokens=True).strip()
        except Exception as exc:
            if _is_oom_error(exc):
                log.warning("non-streaming generation OOM: %s", exc)
                gc.collect()
                if HAS_GPU:
                    torch.cuda.empty_cache()
                log_to_db(request.mode.upper(), request.prompt,
                          "(error: OutOfMemoryError)", file_logged,
                          client=client_ip)
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "cuda_oom",
                        "detail": (
                            "GPU out of memory — context too long. Shorten "
                            "the prompt or attached document and retry."
                        ),
                    },
                )
            log.exception("non-streaming generation failed")
            err_name = type(exc).__name__
            log_to_db(request.mode.upper(), request.prompt,
                      f"(error: {err_name})", file_logged, client=client_ip)
            return JSONResponse(
                status_code=500,
                content={
                    "error": "generation_failed",
                    "detail": f"Generation failed ({err_name}) — see server log.",
                },
            )

        log_to_db(request.mode.upper(), request.prompt, reply, file_logged,
                  client=client_ip)
        resp_body = {"answer": reply}
        if doc_warning:
            resp_body["document_warning"] = doc_warning
        return resp_body
    finally:
        _busy_since["t"] = None
        GEN_LOCK.release()

# ==========================================
# 7. FRONTEND — served by the API server itself
# ==========================================
class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


_FRONTEND_DIR = paths.REPO_ROOT / "frontend"
if _FRONTEND_DIR.is_dir():
    app.mount("/", NoCacheStaticFiles(directory=_FRONTEND_DIR, html=True),
              name="frontend")