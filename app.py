import os
import re
import io
import html
import json
import asyncio
import logging
import contextvars
import hmac
import hashlib
import base64
import uuid
import subprocess
import urllib.request
import urllib.parse
from typing import Optional, List, Dict, Any
from pathlib import Path
from decimal import Decimal
import warnings

from PIL import Image, UnidentifiedImageError
import boto3
from boto3.dynamodb.conditions import Key, Attr
from botocore.exceptions import ClientError
import jwt
from jwt.algorithms import RSAAlgorithm

from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Request, BackgroundTasks
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, FileResponse, PlainTextResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from dotenv import load_dotenv

# Load .env file
load_dotenv()

# Configure logging. LOG_LEVEL is intentionally opt-in for verbose production logs;
# request successes are DEBUG while failures are WARNING/ERROR.
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
REQUEST_ID = contextvars.ContextVar("request_id", default="-")


class RequestContextFilter(logging.Filter):
    def filter(self, record):
        record.request_id = REQUEST_ID.get()
        return True


logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s request_id=%(request_id)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
)
for _handler in logging.getLogger().handlers:
    _handler.addFilter(RequestContextFilter())
logger = logging.getLogger("loafed")


def safe_identifier(value: Optional[str], length: int = 10) -> str:
    """Return a stable, non-reversible identifier for logs."""
    if not value:
        return "-"
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:length]

# Try to import google-genai
try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False
    logger.warning("google-genai is not installed. AI features will run in demo/mock mode.")

app = FastAPI(title="Loafed AI", description="AI Cat Loaf Grading System")


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(request: Request, exc: RequestValidationError):
    """Convert FastAPI's object-shaped validation payload into a useful message."""
    problems = []
    for error in exc.errors():
        location = [str(part) for part in error.get("loc", []) if str(part) not in {"body", "query"}]
        field = location[-1] if location else "submitted data"
        if field in {"images", "photo", "front", "side", "top"}:
            field = "uploaded photo"
        problems.append(f"{field}: {error.get('msg', 'invalid value')}")

    message = "Please review the submitted information and try again."
    if problems:
        message = "Please review: " + "; ".join(problems[:3])
    logger.warning("Request validation failed method=%s path=%s problems=%s", request.method, request.url.path, message)
    return JSONResponse(status_code=422, content={"detail": message, "error_code": "REQUEST_VALIDATION_FAILED"})

# Enable CORS for production (and optional local development when explicitly enabled)
CORS_ALLOW_ORIGINS = [
    "https://loafed.redersoft.com",
    "https://main.d14utztk41y058.amplifyapp.com",
]
if os.getenv("ENABLE_DEV_CORS", "false").lower() == "true":
    CORS_ALLOW_ORIGINS.extend([
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",
        "http://localhost:5173",
    ])

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    # The browser app uses bearer tokens, not cross-site cookies. Keep the
    # cross-origin surface explicit rather than granting wildcard capabilities.
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Gemini-API-Key"],
)

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    request_id = request.headers.get("x-request-id", "").strip()
    if not request_id or len(request_id) > 64 or not re.fullmatch(r"[A-Za-z0-9._:-]+", request_id):
        request_id = uuid.uuid4().hex
    token = REQUEST_ID.set(request_id)
    started = time.perf_counter()
    response = None
    try:
        response = await call_next(request)
    except Exception:
        elapsed_ms = (time.perf_counter() - started) * 1000
        logger.exception("Unhandled request exception method=%s path=%s duration_ms=%.1f", request.method, request.url.path, elapsed_ms)
        REQUEST_ID.reset(token)
        raise
    elapsed_ms = (time.perf_counter() - started) * 1000
    status = response.status_code
    log_method = logger.error if status >= 500 else logger.warning if status >= 400 else logger.debug
    log_method("Request completed method=%s path=%s status=%s duration_ms=%.1f", request.method, request.url.path, status, elapsed_ms)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://static.cloudflareinsights.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' data: https://fonts.gstatic.com; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self' https://cognito-idp.us-east-1.amazonaws.com https://cloudflareinsights.com; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
    )
    if request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Request-ID"] = request_id
    REQUEST_ID.reset(token)
    return response

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
SAMPLES_DIR = STATIC_DIR / "samples"

# Safety & Free-Tier Guardrails
import time
from datetime import datetime, timezone
DAILY_MAX_LOAVES = max(1, int(os.getenv("DAILY_MAX_LOAVES", 1400)))
IP_HOURLY_LIMIT = max(1, int(os.getenv("IP_HOURLY_LIMIT", 10)))

def get_client_ip(request: Request) -> str:
    # ASGI adapters such as Mangum expose API Gateway's source IP as
    # request.client.host. Only trust X-Forwarded-For when the deployment has
    # explicitly enabled it and its trusted proxy appends the client address.
    client_host = request.client.host if request.client else "unknown"
    if not TRUST_PROXY_HEADERS:
        return client_host

    forwarded = request.headers.get("x-forwarded-for", "")
    forwarded_ips = [part.strip() for part in forwarded.split(",") if part.strip()]
    return forwarded_ips[-1] if forwarded_ips else client_host

def check_free_tier_limits(client_ip: str, is_server_key: bool):
    """Enforce shared, atomic DynamoDB limits for requests using server-funded keys."""
    if not is_server_key:
        return True, "" # Personal client keys bypass server shared quota

    now = datetime.now(timezone.utc)
    hour_bucket = now.strftime("%Y-%m-%dT%H")
    day_bucket = now.strftime("%Y-%m-%d")
    ip_digest = hmac.new(
        require_configured_secret(SIGNATURE_SECRET, "SIGNATURE_SECRET").encode("utf-8"),
        client_ip.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    session = get_boto3_session()
    table = session.resource("dynamodb").Table(DYNAMODB_TABLE_NAME)

    # The hourly item is keyed by a keyed hash, not a raw address. Bucketing
    # gives each address at most one small item per hour and bounds its lifetime
    # when DynamoDB TTL is enabled for expires_at.
    try:
        table.update_item(
            Key={"pk": f"LIMIT#IP#{hour_bucket}", "sk": f"CLIENT#{ip_digest}"},
            UpdateExpression="SET #count = if_not_exists(#count, :zero) + :one, expires_at = :expires",
            ConditionExpression="attribute_not_exists(#count) OR #count < :limit",
            ExpressionAttributeNames={"#count": "count"},
            ExpressionAttributeValues={
                ":zero": 0,
                ":one": 1,
                ":limit": IP_HOURLY_LIMIT,
                ":expires": int(now.timestamp()) + 2 * 24 * 60 * 60,
            },
        )
    except ClientError as err:
        error_code = err.response.get("Error", {}).get("Code")
        if error_code == "ConditionalCheckFailedException":
            return False, f"Rate limit reached: You have inspected {IP_HOURLY_LIMIT} loaves this hour. Please wait for the next hourly window before submitting another evaluation."
        logger.error("Hourly grading quota update failed client=%s error_code=%s", safe_identifier(client_ip), error_code, exc_info=True)
        raise HTTPException(status_code=503, detail="We could not verify the grading limit right now. Please try again shortly.")
    except Exception as err:
        logger.error("Hourly grading quota unavailable client=%s error_type=%s", safe_identifier(client_ip), type(err).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="We could not verify the grading limit right now. Please try again shortly.")

    try:
        table.update_item(
            Key={"pk": f"LIMIT#DAILY#{day_bucket}", "sk": "COUNT"},
            UpdateExpression="SET #count = if_not_exists(#count, :zero) + :one, expires_at = :expires",
            ConditionExpression="attribute_not_exists(#count) OR #count < :limit",
            ExpressionAttributeNames={"#count": "count"},
            ExpressionAttributeValues={
                ":zero": 0,
                ":one": 1,
                ":limit": DAILY_MAX_LOAVES,
                ":expires": int(now.timestamp()) + 3 * 24 * 60 * 60,
            },
        )
    except ClientError as err:
        error_code = err.response.get("Error", {}).get("Code")
        if error_code == "ConditionalCheckFailedException":
            return False, "The bakery ovens are currently at maximum capacity for today. Daily public evaluation slots have been filled. Please check back tomorrow, or explore the certified benchmark dataset."
        logger.error("Daily grading quota update failed client=%s error_code=%s", safe_identifier(client_ip), error_code, exc_info=True)
        raise HTTPException(status_code=503, detail="We could not verify the grading limit right now. Please try again shortly.")
    except Exception as err:
        logger.error("Daily grading quota unavailable client=%s error_type=%s", safe_identifier(client_ip), type(err).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="We could not verify the grading limit right now. Please try again shortly.")

    return True, ""


def release_free_tier_limit(client_ip: str, is_server_key: bool):
    """Best-effort refund of hourly/daily quota when an upstream Gemini outage fails the request."""
    if not is_server_key:
        return

    now = datetime.now(timezone.utc)
    hour_bucket = now.strftime("%Y-%m-%dT%H")
    day_bucket = now.strftime("%Y-%m-%d")
    try:
        ip_digest = hmac.new(
            require_configured_secret(SIGNATURE_SECRET, "SIGNATURE_SECRET").encode("utf-8"),
            client_ip.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        session = get_boto3_session()
        table = session.resource("dynamodb").Table(DYNAMODB_TABLE_NAME)
        for key in (
            {"pk": f"LIMIT#IP#{hour_bucket}", "sk": f"CLIENT#{ip_digest}"},
            {"pk": f"LIMIT#DAILY#{day_bucket}", "sk": "COUNT"},
        ):
            try:
                table.update_item(
                    Key=key,
                    UpdateExpression="SET #count = #count - :one",
                    ConditionExpression="attribute_exists(#count) AND #count > :zero",
                    ExpressionAttributeNames={"#count": "count"},
                    ExpressionAttributeValues={":one": 1, ":zero": 0},
                )
            except Exception:
                pass
    except Exception as err:
        logger.debug("Best-effort quota refund skipped client=%s error=%s", safe_identifier(client_ip), err)


# Upload validation limits
MAX_IMAGES = 5
MAX_IMAGE_BYTES = 8 * 1024 * 1024        # 8 MB per image
MAX_IMAGE_DIMENSION = 8192               # px per side
MAX_IMAGE_PIXELS = 40_000_000            # bound decoded memory use as well as upload size
ALLOWED_IMAGE_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
MAX_CAT_NAME_LENGTH = 40
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

# Cryptographic hashes of official benchmark reference cats (Buttercup, Chonks, Flash)
SAMPLE_IMAGE_HASHES = {
    # Flash 92 A sample images
    '03eabc03c7cba0eb83950f02b13316c66f90061de2b9e27ce08b4a0ec6b825c2', # flash_92_front.jpg / thumb.jpg
    '748b6b147e627953dde09219c96a53171d24b3a5514ed93a3466a34cc4d360d0', # flash_92_front.webp / thumb.webp
    'd3d7bee32e165366a659603921fabe2a23e248812efbdb05d1ee21566fb08e46', # flash_92_top.jpg
    'c15a41aada4481841ac43c10fc5a5eb9d55b0890aa71158b70cfc18b905de5ff', # flash_92_top.webp
    '41ea5d2cedfbe48dbd8d77c1ff2bf1a0d211b5c0bbf5f8f753fd6bcc7657657b', # flash_92_side1.jpg
    '594443595cb22a5ebb5cd2ed6caddf7e379a6952d1ef8d822b151825fefe666b', # flash_92_side1.webp
    '44f8a0f5cd67e43e4ff6a2b8a4677a18a3aa343adbff9fd65ec74bea3c3ad448', # flash_92_side2.jpg
    '2a53beae119fabebcb40eed8d75565b2daf1c376b99ab3a7592fe13171519c19', # flash_92_side2.webp
    '5071da11cc2419946e1363a2e3c126671336116cec5d41406db416a9248d2e44', # flash_92_extra.jpg
    '81549d7650ca76683c34cdfab979a1b4ba872f5806b044f2d29a3777d0ec41c7', # flash_92_extra.webp

    # Chonks 79 C+ sample images
    '735fe63a395a33107535ca4143a28fad34dbdc4e63458cb614c984cfca465388', # chonks_79_front.jpg
    '7bae415c555c6a73d20bd81f5b5d319a5d26f77b08b971b8e7e14c7ea4afa8f3', # chonks_79_front.webp
    '6b8844253e0b4a6f0f033b35552ae21d3be4a58b11a894bc79b5cb54e62c4b45', # chonks_79_side.jpg / thumb.jpg
    '7a5752a9934586bdfe18b67bcd9d1a6d731e655474b8639484d7c392f881e037', # chonks_79_side.webp / thumb.webp
    '74708a1c8a255666e60489decc91a3cf0fa8ac52e4674116f3fe9acdc08c8097', # chonks_79_top.jpg
    '1fc35fb04543b8471d3b8e7cb11ed2b4bde505d42f736583792dac95d44e7638', # chonks_79_top.webp
    '07c827a5d4adf2ca8e4a5f757342dbb75678ef9430557c7f896502c4d99f431f', # chonks_79_extra.jpg
    '61c68734ab6c9ba5961d7dd66f6143d9df0d7c0ef73400fcf2a9e2c91296705c', # chonks_79_extra.webp

    # Chonks 68 C sample images
    'ac13755b73b81ccec08ae6b3c08c5df3448c00aa8bc434c8677f66042c36a67d', # chonks_68_front.jpg / thumb.jpg
    'fa04cb78178462d193d0fd60dedfc81364bb35d771b49106b4f6e818099a03d8', # chonks_68_front.webp / thumb.webp

    # Legacy hashes
    'df4bf53b6e0d69e3c8c064ed7a5acff5f5214596570a8a3283ac2cadf73b4f55',
    '933a9f36ef7b3821a74783a8c76e2d28f0a83c9b80d576bb639f2b1deee97cfb',
    '58e4732d0c104587f82c4751bace5a8cc8d1f737878e3934b68a266a0612c70b',
    '29da98c29f5869499aafc34c8e88189bdc9bb8beda548c226e5cd9ca0c9e3e85',
    '4568a6c10e9b60596f8b73a33296764d1588140e08b0fd5974edbb3e67e0c5ca'
}

# Comprehensive Profanity and Offensive Language Filter Patterns
LEET_MAP = str.maketrans({
    '@': 'a', '4': 'a',
    '3': 'e',
    '1': 'i', '!': 'i', '|': 'i',
    '0': 'o',
    '5': 's', '$': 's',
    '7': 't', '+': 't',
    '8': 'b',
    '9': 'g',
})

PROFANITY_WORD_PATTERNS = [
    # Fuck and variants (including f*ck, f@ck, fuk, fck)
    r'\bf+[u*@a0_]+c*k+(?:er|ing|ed|s|head)?\b',
    r'\bf+u+k+s?\b',
    r'\bf+c+k+s?\b',
    r'\bf+\*+k+s?\b',
    r'\bm+o+t+h+e+r+f+[u*@a0_]+c*k+(?:er)?\b',
    # Shit and variants (including sh*t, s**t)
    r'\bs+[h*]*[i*1!]+t+(?:ty|ted|ting|s|head)?\b',
    r'\bb+u+l+l+s+h+[i*1!]+t+\b',
    # Bitch and variants (including b*tch, b!tch)
    r'\bb+[i*1!]+t+c+h+(?:es|ing)?\b',
    r'\bb+\*+t+c+h+\b',
    # Ass / Asshole
    r'\ba+s+s+h+o+l+e+s?\b',
    r'\ba+r+s+e+h+o+l+e+s?\b',
    r'\bd+u+m+b+a+s+s+e?s?\b',
    r'\bj+a+c+k+a+s+s+e?s?\b',
    # Bastard
    r'\bb+a+s+t+a+r+d+s?\b',
    # Cunt, Twat, Wanker
    r'\bc+[u*@a0_]+n+t+s?\b',
    r'\bt+w+a+t+s?\b',
    r'\bw+a+n+k+e+r+s?\b',
    # Dick, Cock, Penis, Pussy, Vagina
    r'\bd+[i*1!]+c+k+(?:head|s)?\b',
    r'\bc+[o*0]+c+k+(?:sucker|s)?\b',
    r'\bp+[u*@a0_]+s+s+y+(?:es)?\b',
    r'\bv+a+g+[i*1!]+n+a+s?\b',
    r'\bp+e+n+[i*1!]+s+e?s?\b',
    r'\bc+l+[i*1!]+t+s?\b',
    r'\bd+[i*1!]+l+d+o+s?\b',
    # Whore, Slut
    r'\bw+h+[o*0]+r+e+s?\b',
    r'\bs+l+[u*@a0_]+t+s?\b',
    # Hate speech / Slurs
    r'\bf+a+g+(?:g+o+t+)?s?\b',
    r'\bd+y+k+e+s?\b',
    r'\bt+r+a+n+n+y+\b',
    r'\bk+[i*1!]+k+e+s?\b',
    r'\bc+h+[i*1!]+n+k+s?\b',
    r'\bg+[o*0]{2}k+s?\b',
    r'\bs+p+[i*1!]+c+s?\b',
    r'\bw+e+t+b+a+c+k+s?\b',
    r'\br+e+t+a+r+d+(?:ed)?\b',
    r'\bn+a+z+[i*1!]+s?\b',
    r'\bh+[i*1!]+t+l+e+r\b',
    r'\bk+k+k+\b',
    # Explicit sexual
    r'\bp+[o*0]+r+n+(?:o|ography)?s?\b',
    r'\bh+e+n+t+a+[i*1!]+\b',
    r'\bb+l+[o*0]+w+j+[o*0]+b+s?\b',
    r'\bh+a+n+d+j+[o*0]+b+s?\b',
    r'\bc+[u*@a0_]+m+(?:shot)?s?\b',
    r'\bj+[i*1!]+z+z+\b',
    # Violence / harassment
    r'\bk+[i*1!]+l+l+\s*y+[o*0]+u+r+s+e+l+f+\b',
    r'\bk+y+s+\b',
    r'\bp+e+d+[o*0]+(?:phile)?s?\b',
    r'\br+a+p+e+s?\b',
    r'\br+a+p+[i*1!]+s+t+s?\b',
]

SEVERE_SUBSTRINGS = [
    r'n+[i*1!|]+g+g+[ae*]+r?',
    r'n+[i*1!|]+g+g+a',
    r'f+a+g+g+[o*0]+t',
    r'k+[i*1!]+k+e',
    r'c+h+[i*1!]+n+k',
    r'w+e+t+b+a+c+k',
    r's+w+a+s+t+[i*1!]+k+a',
    r'h+e+[i*1!]+l+h+[i*1!]+t+l+e+r',
]

COMPILED_WORD_PATTERNS = [re.compile(p, re.IGNORECASE) for p in PROFANITY_WORD_PATTERNS]
COMPILED_SEVERE_PATTERNS = [re.compile(p, re.IGNORECASE) for p in SEVERE_SUBSTRINGS]


def is_profane(text: str) -> bool:
    """Checks if text contains offensive words, slurs, or harassment phrases."""
    if not text:
        return False

    # 1. Direct word check
    for cp in COMPILED_WORD_PATTERNS:
        if cp.search(text):
            return True

    # 1b. Check camelCase joined compound words (e.g. FuckBaker, ShitCat)
    camel_spaced = re.sub(r'([a-z])([A-Z])', r'\1 \2', text)
    if camel_spaced != text:
        for cp in COMPILED_WORD_PATTERNS:
            if cp.search(camel_spaced):
                return True

    # 2. Severe substring check
    for sp in COMPILED_SEVERE_PATTERNS:
        if sp.search(text):
            return True

    # 3. Leet-normalized check
    normalized = text.lower().translate(LEET_MAP)
    for cp in COMPILED_WORD_PATTERNS:
        if cp.search(normalized):
            return True
    for sp in COMPILED_SEVERE_PATTERNS:
        if sp.search(normalized):
            return True

    # 4. Separator-stripped check (for "f.u.c.k", "s-h-i-t", etc.)
    stripped = re.sub(r'[^a-z0-9]', '', normalized)
    for sp in COMPILED_SEVERE_PATTERNS:
        if sp.search(stripped):
            return True

    if len(stripped) < len(normalized):
        collapsed_test = re.sub(r'(.)\1+', r'\1', stripped)
        for cp in COMPILED_WORD_PATTERNS:
            pattern_raw = cp.pattern.replace(r'\b', '')
            clean_pat = re.sub(r'\++', '', pattern_raw)
            if re.search(clean_pat, collapsed_test, re.IGNORECASE):
                return True

    return False


ALLOWED_NAME_REGEX = re.compile(r"^[a-zA-Z0-9\u00C0-\u017F\s\-'.&_]+$")
ALLOWED_CAT_NAME_REGEX = re.compile(r"^[a-zA-Z0-9\u00C0-\u017F\s\-'.&_#]+$")
PLACEHOLDER_NAMES = {
    "anonymous loaf", "anonymous", "unknown", "untitled",
    "n/a", "na", "none", "null", "undefined", "placeholder", "test", "user", "username"
}
RESERVED_NAMES = {
    "admin", "administrator", "system", "moderator", "mod", "loafed", 
    "loafedai", "loafed-ai", "loafed_ai", "redersoft", "staff", "official", 
    "support", "root", "security", "bureau", "master", "owner"
}

def validate_and_sanitize_name(name: Optional[str], field_label: str = "Name", min_len: int = 2, max_len: int = 30, allow_hash: bool = False) -> str:
    """Strictly validates, sanitizes, and filters user-supplied public names for the leaderboard and profile."""
    if not name or not str(name).strip():
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} is required to submit a loaf to the leaderboard."
        )

    raw = str(name).strip()

    # Reject HTML tags, script brackets, or injection characters outright
    if re.search(r'[<>{}\[\];\\/`~=+^%$*"]', raw):
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} contains invalid characters. Please use letters, numbers, spaces, and basic punctuation (- ' . & _)."
        )

    # Clean non-printable characters
    cleaned = "".join(ch for ch in raw if ch.isprintable())
    # Normalize internal whitespace
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()

    if len(cleaned) < min_len:
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} must be at least {min_len} characters long."
        )

    if len(cleaned) > max_len:
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} cannot exceed {max_len} characters."
        )

    # Cat names may contain a literal hash (for names such as C# or #Toast),
    # while baker/profile names retain the stricter public-identity whitelist.
    allowed_name_regex = ALLOWED_CAT_NAME_REGEX if allow_hash else ALLOWED_NAME_REGEX
    if not allowed_name_regex.match(cleaned):
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} contains unsupported characters. Please use standard letters, numbers, spaces, and basic punctuation (- ' . & _)."
        )

    # Must contain at least one letter or number
    if not re.search(r'[a-zA-Z0-9\u00C0-\u017F]', cleaned):
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} must contain at least one letter or number."
        )

    # Reject generic placeholders
    if cleaned.lower() in PLACEHOLDER_NAMES:
        raise HTTPException(
            status_code=400,
            detail=f"Please provide an actual name for your {field_label.lower()} instead of a generic placeholder."
        )

    # Reject reserved administrative or impersonation titles
    normalized_alphanumeric = re.sub(r'[^a-z0-9]', '', cleaned.lower())
    if cleaned.lower() in RESERVED_NAMES or normalized_alphanumeric in RESERVED_NAMES:
        raise HTTPException(
            status_code=400,
            detail=f"'{cleaned}' is a reserved title. Please choose a personalized baker display name."
        )

    # Check profanity / inappropriate terms
    if is_profane(cleaned):
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} contains inappropriate or offensive language. Please choose a family-friendly bakery name."
        )

    return cleaned

# Backward-compatible alias for profile updates
validate_name = validate_and_sanitize_name


def sanitize_cat_name(name: Optional[str]) -> Optional[str]:
    """Lightweight sanitization for initial grading requests (allows None)."""
    if not name:
        return None
    cleaned = "".join(ch for ch in name if ch.isprintable()).strip()[:MAX_CAT_NAME_LENGTH]
    return cleaned or None


async def read_and_validate_image(upload: UploadFile):
    """Reads an upload with a hard size cap and verifies it is genuinely a JPEG/PNG/WebP.

    Returns (bytes, detected_mime) or (b"", "") for an empty file. Never trusts the
    client supplied filename or Content-Type.
    """
    content = await upload.read(MAX_IMAGE_BYTES + 1)
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail=f"Each photo must be {MAX_IMAGE_BYTES // (1024 * 1024)} MB or smaller.")
    if not content:
        return b"", ""
    try:
        # Pillow warns at half its configured threshold. Enforce our own cap
        # from the image header before doing any expensive decode.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as probe:
                fmt = probe.format
                width, height = probe.size
                if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
                    raise HTTPException(status_code=400, detail=f"Photos may be at most {MAX_IMAGE_DIMENSION} pixels per side.")
                if width * height > MAX_IMAGE_PIXELS:
                    raise HTTPException(status_code=400, detail="Photos are too large to process safely. Please use an image with fewer pixels.")
                probe.verify()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        raise HTTPException(status_code=400, detail="One of the uploaded files is not a valid JPEG, PNG or WebP image.")
    if fmt not in ALLOWED_IMAGE_FORMATS:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG and WebP photos are supported.")
    return content, ALLOWED_IMAGE_FORMATS[fmt]


# AWS & Auth Configuration (Unified RederSoft Auth Pattern)
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "us-east-1_WNuiA3Tyg")
COGNITO_CLIENT_ID = os.getenv("COGNITO_CLIENT_ID", "9qibinq77f26bat64unru8q77")
COGNITO_DOMAIN = os.getenv("COGNITO_DOMAIN", "auth.redersoft.com")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
DYNAMODB_TABLE_NAME = os.getenv("DYNAMODB_TABLE", "Loafed-Leaderboard")
S3_BUCKET_NAME = os.getenv("S3_THUMBNAILS_BUCKET", "loafed-thumbnails-686255947626")
SIGNATURE_SECRET = os.getenv("SIGNATURE_SECRET", "").strip()
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "").strip()
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").strip().lower() in {"1", "true", "yes"}


def require_configured_secret(secret: str, setting_name: str) -> str:
    """Fail closed rather than silently using a public or weak default secret."""
    if len(secret) < 32:
        logger.error("Required secret configuration is missing or too short setting=%s", setting_name)
        raise HTTPException(status_code=503, detail="A required security setting is unavailable. Please contact the site administrator.")
    return secret

_BOTO3_SESSION_CACHE: Optional[Any] = None
_BOTO3_SESSION_CACHED_AT = 0.0
_BOTO3_SESSION_TTL_SECONDS = 900


def get_boto3_session():
    """Returns a working boto3 Session, prioritizing Lambda IAM execution role,
    standard environment variables, or local profile fallback."""
    global _BOTO3_SESSION_CACHE, _BOTO3_SESSION_CACHED_AT
    now = time.monotonic()
    if _BOTO3_SESSION_CACHE is not None and now - _BOTO3_SESSION_CACHED_AT < _BOTO3_SESSION_TTL_SECONDS:
        return _BOTO3_SESSION_CACHE

    if os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
        _BOTO3_SESSION_CACHE = boto3.Session(region_name=AWS_REGION)
        _BOTO3_SESSION_CACHED_AT = now
        return _BOTO3_SESSION_CACHE

    # For local development or non-Lambda environments, try exported profile credentials
    profile = os.getenv("AWS_PROFILE", "antigravity")
    try:
        proc = subprocess.run(
            ["aws", "configure", "export-credentials", "--profile", profile],
            capture_output=True,
            text=True,
            timeout=5
        )
        if proc.returncode == 0 and proc.stdout:
            creds = json.loads(proc.stdout)
            _BOTO3_SESSION_CACHE = boto3.Session(
                aws_access_key_id=creds.get("AccessKeyId"),
                aws_secret_access_key=creds.get("SecretAccessKey"),
                aws_session_token=creds.get("SessionToken"),
                region_name=AWS_REGION
            )
            _BOTO3_SESSION_CACHED_AT = now
            return _BOTO3_SESSION_CACHE
    except Exception as err:
        logger.debug("AWS profile credential export unavailable profile=%s error=%s", profile, err)

    _BOTO3_SESSION_CACHE = boto3.Session(region_name=AWS_REGION)
    _BOTO3_SESSION_CACHED_AT = now
    return _BOTO3_SESSION_CACHE


COGNITO_JWKS_CACHE: Dict[str, Any] = {"keys": None, "fetched_at": 0.0}


def get_cognito_jwks() -> dict:
    now = time.time()
    if COGNITO_JWKS_CACHE["keys"] and (now - COGNITO_JWKS_CACHE["fetched_at"] < 3600):
        return COGNITO_JWKS_CACHE["keys"]

    url = f"https://cognito-idp.{AWS_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}/.well-known/jwks.json"
    req = urllib.request.Request(url, headers={"User-Agent": "Loafed-Backend/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            COGNITO_JWKS_CACHE["keys"] = data
            COGNITO_JWKS_CACHE["fetched_at"] = now
            return data
    except Exception as e:
        logger.error("Failed to fetch Cognito JWKS region=%s error=%s", AWS_REGION, e, exc_info=True)
        if COGNITO_JWKS_CACHE["keys"]:
            return COGNITO_JWKS_CACHE["keys"]
        raise HTTPException(status_code=500, detail="Authentication provider key retrieval failed.")


def verify_cognito_token(auth_header: Optional[str]) -> dict:
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required. Please sign in.")
    token = auth_header.split(" ", 1)[1].strip()
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if not kid:
            raise HTTPException(status_code=401, detail="Invalid token header.")

        jwks = get_cognito_jwks()
        key_data = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
        if not key_data:
            COGNITO_JWKS_CACHE["fetched_at"] = 0.0
            jwks = get_cognito_jwks()
            key_data = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
            if not key_data:
                raise HTTPException(status_code=401, detail="Invalid token key signature.")

        public_key = RSAAlgorithm.from_jwk(key_data)
        claims = jwt.decode(
            token,
            public_key,
            algorithms=["RS256"],
            options={"verify_aud": False}
        )

        expected_issuer = f"https://cognito-idp.{AWS_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}"
        if claims.get("iss") != expected_issuer:
            raise HTTPException(status_code=401, detail="Invalid token issuer.")

        user_id = claims.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="Missing user identifier in token claims.")

        token_use = claims.get("token_use")
        if token_use == "id":
            token_client_id = claims.get("aud")
        elif token_use == "access":
            token_client_id = claims.get("client_id")
        else:
            raise HTTPException(status_code=401, detail="Invalid token type.")

        if not token_client_id or token_client_id != COGNITO_CLIENT_ID:
            raise HTTPException(status_code=401, detail="Token not issued for Loafed application client.")

        return claims
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Cognito token validation failed: {e}")
        raise HTTPException(status_code=401, detail="Session expired or invalid authentication token.")


def generate_grade_token(
    result_data: dict,
    image_hash: Optional[str] = None,
    image_hashes: Optional[List[str]] = None,
    best_thumbnail_index: Optional[int] = 0,
    can_submit: bool = True
) -> str:
    signing_secret = require_configured_secret(SIGNATURE_SECRET, "SIGNATURE_SECRET")
    hashes_list = image_hashes or ([image_hash] if image_hash else [])

    paw_tuck = dict(result_data.get("paw_tuck", {}))
    if "score" in paw_tuck and paw_tuck["score"] is not None:
        paw_tuck["score"] = round(float(paw_tuck["score"]), 2)
    tail_tuck = dict(result_data.get("tail_tuck", {}))
    if "score" in tail_tuck and tail_tuck["score"] is not None:
        tail_tuck["score"] = round(float(tail_tuck["score"]), 2)
    elbow_compactness = dict(result_data.get("elbow_compactness", {}))
    if "score" in elbow_compactness and elbow_compactness["score"] is not None:
        elbow_compactness["score"] = round(float(elbow_compactness["score"]), 2)
    crust_symmetry = dict(result_data.get("crust_symmetry", {}))
    if "score" in crust_symmetry and crust_symmetry["score"] is not None:
        crust_symmetry["score"] = round(float(crust_symmetry["score"]), 2)

    payload = {
        "cat_name": result_data.get("cat_name", "Anonymous Loaf"),
        "overall_score": round(float(result_data.get("overall_score", 0)), 2),
        "grade_letter": str(result_data.get("grade_letter", "")),
        "loaf_rank": str(result_data.get("loaf_rank", "")),
        "bread_classification": str(result_data.get("bread_classification", "")),
        "summary_critique": str(result_data.get("summary_critique", "")),
        "paw_tuck": paw_tuck,
        "tail_tuck": tail_tuck,
        "elbow_compactness": elbow_compactness,
        "crust_symmetry": crust_symmetry,
        "drag_coefficient": float(result_data.get("drag_coefficient", 0.15)) if result_data.get("drag_coefficient") is not None else 0.15,
        "badges": result_data.get("badges", []),
        "fun_tips_for_cat": result_data.get("fun_tips_for_cat", []),
        "angle_notes": result_data.get("angle_notes", {}),
        "oar_detected": bool(result_data.get("oar_detected", False)),
        "face_loaf": bool(result_data.get("face_loaf", False)),
        "multi_angle_bonus": round(float(result_data.get("multi_angle_bonus", 0)), 2),
        "image_sha256": image_hash,
        "image_hashes": hashes_list,
        "best_thumbnail_index": int(best_thumbnail_index if best_thumbnail_index is not None else 0),
        "can_submit": bool(can_submit),
        "ts": int(time.time()),
        "salt": uuid.uuid4().hex[:12]
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True).encode()).decode()
    signature = hmac.new(signing_secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def verify_grade_token(grade_token: str) -> dict:
    signing_secret = require_configured_secret(SIGNATURE_SECRET, "SIGNATURE_SECRET")
    if not grade_token or "." not in grade_token:
        raise HTTPException(status_code=400, detail="Invalid grade evaluation token.")
    parts = grade_token.rsplit(".", 1)
    if len(parts) != 2:
        raise HTTPException(status_code=400, detail="Malformed grade token structure.")
    encoded, signature = parts
    expected_sig = hmac.new(signing_secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected_sig):
        raise HTTPException(status_code=400, detail="Tampered or invalid evaluation token.")
    try:
        data = json.loads(base64.urlsafe_b64decode(encoded.encode()).decode())
        if time.time() - data.get("ts", 0) > 86400:
            raise HTTPException(status_code=400, detail="Grade token has expired. Please run a new loaf inspection.")
        return data
    except Exception as e:
        if isinstance(e, HTTPException):
            raise
        logger.warning("Grade token payload could not be decoded error=%s", e)
        raise HTTPException(status_code=400, detail="Failed to parse grade token payload.")


def create_leaderboard_thumbnail(image_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(image_bytes)) as img:
        if img.format == "JPEG":
            img.draft("RGB", (1200, 1200))
        if img.mode in ("RGBA", "LA", "P"):
            rgb_img = Image.new("RGB", img.size, (255, 255, 255))
            if img.mode == "P":
                img = img.convert("RGBA")
            rgb_img.paste(img, mask=img.split()[-1] if "A" in img.mode else None)
            img = rgb_img
        elif img.mode != "RGB":
            img = img.convert("RGB")

        img.thumbnail((600, 600), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="WEBP", quality=82, method=4)
        return out.getvalue()


# Pydantic Schemas for AI Structured Output
class AngleNotes(BaseModel):
    front: Optional[str] = Field(default=None, description="Observation on front view")
    side: Optional[str] = Field(default=None, description="Observation on side view")
    top: Optional[str] = Field(default=None, description="Observation on top view")

class LoafSubScore(BaseModel):
    score: float = Field(description="Score between 0.00 and 25.00 with up to 2 decimal places (e.g. 23.45)")
    status: str = Field(description="Short concise status label without emojis (e.g., '100% Concealed Peet', 'Slight Flank Swish', 'Tight Dough Fold')")
    critique: str = Field(description="Detailed critique describing what is visible or hidden")
    observations: List[str] = Field(description="2-3 specific visual observations from the images")

class LoafAnalysisResult(BaseModel):
    is_cat: bool = Field(default=True, description="True if the subject in the photo is genuinely a real domestic cat or feline. False if the image depicts another animal, a human, food, an inanimate object, a vehicle, or contains inappropriate content.")
    rejection_reason: Optional[str] = Field(default=None, description="If is_cat is False, a witty, polite inspection rejection reason explaining why this subject cannot be certified as a feline loaf. Zero emojis.")
    cat_name: str = Field(description="Name of the cat or bread designation if unspecified")
    overall_score: float = Field(description="Final composite loaf score from 0.00 to 100.00 with 2 decimal places (e.g. 92.24)")
    grade_letter: str = Field(description="Letter grade: A+, A, B, C, D, or F")
    loaf_rank: str = Field(description="Honorary title without emojis (e.g. 'Grandmaster Artisan Loaf', 'Golden Brioche Perfection', 'Loaf Boat - Oar Detected', 'Underproofed Doughball')")
    bread_classification: str = Field(description="Bread type match without emojis (e.g., 'Toasted Golden Brioche', 'Rustic Sourdough Boule', 'Dark Pumpernickel Loaf', 'Cinnamon Marble Rye')")
    summary_critique: str = Field(description="Culinary and aerodynamic cat loaf critique without emojis (2-3 sentences)")
    
    paw_tuck: LoafSubScore = Field(description="Front and rear paw concealment evaluation (0.00-25.00 with up to 2 decimal places)")
    tail_tuck: LoafSubScore = Field(description="Tail wrapping, concealment, and drag analysis (0.00-25.00 with up to 2 decimal places)")
    elbow_compactness: LoafSubScore = Field(description="Elbow fold, compactness, and rising dough curvature (0.00-25.00 with up to 2 decimal places)")
    crust_symmetry: LoafSubScore = Field(description="Dorsal symmetry, toast level, coat coloring, and uniformity (0.00-25.00 with up to 2 decimal places)")
    
    drag_coefficient: float = Field(description="Aerodynamic drag coefficient (0.01 to 0.99, lower is tighter)")
    oar_detected: bool = Field(description="True if one paw sticks out forward like an oar (Loaf Boat)")
    face_loaf: bool = Field(description="True if head/nose is tucked low or flat into the chest")
    multi_angle_bonus: float = Field(default=0.0, description="Bonus points awarded for submitting multiple angles (0.00 to 5.00)")
    badges: List[str] = Field(description="3-5 honor badges or demerits awarded to this cat. Never include emojis.")
    fun_tips_for_cat: List[str] = Field(description="2-3 tips for the cat to improve its loaf next time. Never include emojis.")
    angle_notes: AngleNotes = Field(description="Quick notes per submitted angle (front, side, top)")
    best_thumbnail_index: Optional[int] = Field(default=0, description="0-based index of the best front or side photo for the primary leaderboard portrait. Avoid overhead/top-down views.")
    angle_classifications: Optional[List[str]] = Field(default_factory=list, description="Classifications for each submitted photo index ('front', 'side', 'top', or 'other').")

def floats_to_decimals(obj):
    """Recursively converts all Python floats to Decimals for DynamoDB serialization."""
    if isinstance(obj, float):
        return Decimal(str(round(obj, 2)))
    if isinstance(obj, dict):
        return {k: floats_to_decimals(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [floats_to_decimals(i) for i in obj]
    return obj

def decimals_to_floats(obj):
    """Recursively converts all DynamoDB Decimals to Python floats."""
    if isinstance(obj, Decimal):
        return round(float(obj), 2)
    if isinstance(obj, dict):
        return {k: decimals_to_floats(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [decimals_to_floats(i) for i in obj]
    return obj

# Pre-baked analysis for official benchmark reference cats (Flash 92A, Chonks 79C+, Chonks 68C)
PRESET_FLASH = {
    "is_cat": True,
    "rejection_reason": None,
    "cat_name": "Flash",
    "overall_score": 92,
    "grade_letter": "A",
    "loaf_rank": "Grandmaster Artisan Loaf",
    "bread_classification": "Rustic Dark Rye Boule",
    "summary_critique": "Flash delivers a textbook demonstration of high-altitude culinary geometry with near-total peet concealment and formidable dorsal density. Telemetry across five distinct inspection angles confirms exceptional structural integrity and minimal aerodynamic drag.",
    "paw_tuck": {
        "score": 23,
        "status": "Stealth Peet Concealment",
        "critique": "Front limbs are folded impeccably inward, keeping all toe beans completely out of sight from primary inspection angles.",
        "observations": [
            "Front paws vanish beneath the dense chest fleece with zero wrist protrusion.",
            "No oar deployment or loaf boat tendencies detected.",
            "Extreme discretion maintained regarding regional toe bean exposure."
        ]
    },
    "tail_tuck": {
        "score": 22,
        "status": "Flush Flank Wrap",
        "critique": "The tail is tightly coiled along the posterior perimeter, creating a seamless dough boundary with negligible wake turbulence.",
        "observations": [
            "Tail tip tucked securely into the lateral flank.",
            "Zero casual tail swishing or trailing drag detected in multi-angle telemetry.",
            "Posterior curvature resembles a masterfully shaped sourdough end piece."
        ]
    },
    "elbow_compactness": {
        "score": 23,
        "status": "Tight Boule Convergence",
        "critique": "Elbows are tucked firmly against the ribcage, eliminating chicken-wing flare and maintaining a solid, aerodynamic loaf geometry.",
        "observations": [
            "Flanks compress inward to form a cohesive, unified dough mass.",
            "Shoulder joints locked tightly in place for maximum thermal retention.",
            "Body contour exhibits zero lateral sagging or liquid dough behavior."
        ]
    },
    "crust_symmetry": {
        "score": 24,
        "status": "Masterclass Bilateral Balance",
        "critique": "The tabby coat grain displays even rise and balanced proportion from both profile and overhead perspectives.",
        "observations": [
            "Evenly baked distribution of gray and black tabby striping.",
            "Dorsal ridge runs straight down the center line with artisanal precision.",
            "Stately facial expression matches the rigorous dignity of a Michelin-starred bakery."
        ]
    },
    "drag_coefficient": 0.14,
    "oar_detected": False,
    "face_loaf": False,
    "multi_angle_bonus": 5,
    "badges": [
        "Multi-Angle Telemetry Master",
        "Invisible Peet Elite",
        "Zero-Drag Aerodynamicist",
        "Certified Master Boule"
    ],
    "fun_tips_for_cat": [
        "Maintain this exact structural tightness during sudden household disturbances to protect your A-grade rating.",
        "Consider a micro-adjustment of the rear tail coil by 2 millimeters to chase absolute perfection."
    ],
    "angle_notes": {
        "front": "Front view confirms total invisibility of the front paws and a stern, focused baking countenance.",
        "side": "Profile perspectives reveal exceptional height-to-width ratio and snug elbow containment.",
        "top": "Overhead bird-eye telemetry demonstrates a perfectly oval, compact boule contour."
    },
    "best_thumbnail_index": 0,
    "thumbnail_url": "/samples/flash_92_thumb.webp",
    "angles": [
        {"label": "Front View", "url": "/samples/flash_92_front.webp"},
        {"label": "Overhead (Top) View", "url": "/samples/flash_92_top.webp"},
        {"label": "Side Profile", "url": "/samples/flash_92_side1.webp"},
        {"label": "Alternate Side", "url": "/samples/flash_92_side2.webp"},
        {"label": "Quarter Angle", "url": "/samples/flash_92_extra.webp"}
    ],
    "photo_urls": [
        "/samples/flash_92_front.webp",
        "/samples/flash_92_top.webp",
        "/samples/flash_92_side1.webp",
        "/samples/flash_92_side2.webp",
        "/samples/flash_92_extra.webp"
    ]
}

PRESET_CHONKS_79 = {
    "is_cat": True,
    "rejection_reason": None,
    "cat_name": "Chonks",
    "overall_score": 79,
    "grade_letter": "C+",
    "loaf_rank": "Qualified Journeyman Loaf",
    "bread_classification": "Charcoal Rye Boule",
    "summary_critique": "A solid domestic loaf attempt with good dorsal symmetry and compact elbows, though front paw exposure and a trailing tail tip incur standard demerits.",
    "paw_tuck": {
        "score": 15,
        "status": "Visible Front Peet Infraction",
        "critique": "While the wrist fold shows promise, individual toe beans and front paws remain stubbornly deployed outside the perimeter.",
        "observations": [
            "Front paws are clearly resting outward on the carpet surface",
            "Lack of complete stealth concealment under the breastplate"
        ]
    },
    "tail_tuck": {
        "score": 18,
        "status": "Trailing Tail Tip",
        "critique": "The tail begins a respectable flank wrap but terminates in a persistent rearward extension, creating unnecessary aerodynamic drag.",
        "observations": [
            "Tail coils partially along the right flank",
            "Terminal tip trails outward rather than locking flush"
        ]
    },
    "elbow_compactness": {
        "score": 21,
        "status": "Taut Dough Boundary",
        "critique": "Elbows are drawn inward with commendable discipline, maintaining a tight core structure reminiscent of well-kneaded dough.",
        "observations": [
            "Minimal chicken-wing flare detected across all angles",
            "Torso breadth is well-contained against the ribcage"
        ]
    },
    "crust_symmetry": {
        "score": 20,
        "status": "Balanced Gray Toast",
        "critique": "The coat exhibits an even, velvety charcoal pigmentation with a balanced dorsal ridge and minimal lateral listing.",
        "observations": [
            "Symmetrical spine line running from crown to rump",
            "Evenly baked fur texture with uniform density"
        ]
    },
    "drag_coefficient": 0.38,
    "oar_detected": False,
    "face_loaf": False,
    "multi_angle_bonus": 5,
    "badges": [
        "Multi-Angle Telemetry Pioneer",
        "Charcoal Crust Achiever",
        "Minor Peet Protrusion Demerit"
    ],
    "fun_tips_for_cat": [
        "Practice retracting front paws entirely beneath the chest cavity during pre-nap stretches.",
        "Work on coiling the tail tip closer to the flank to eliminate rear aerodynamic drag."
    ],
    "angle_notes": {
        "front": "Reveals clear front paw exposure and upright posture.",
        "side": "Highlights body length and trailing tail configuration.",
        "top": "Provides confirmation of dorsal symmetry and flank curvature."
    },
    "best_thumbnail_index": 0,
    "thumbnail_url": "/samples/chonks_79_thumb.webp",
    "angles": [
        {"label": "Front View", "url": "/samples/chonks_79_front.webp"},
        {"label": "Side Profile", "url": "/samples/chonks_79_side.webp"},
        {"label": "Overhead (Top) View", "url": "/samples/chonks_79_top.webp"},
        {"label": "Flank Perspective", "url": "/samples/chonks_79_extra.webp"}
    ],
    "photo_urls": [
        "/samples/chonks_79_front.webp",
        "/samples/chonks_79_side.webp",
        "/samples/chonks_79_top.webp",
        "/samples/chonks_79_extra.webp"
    ]
}

PRESET_CHONKS_68 = {
    "is_cat": True,
    "rejection_reason": None,
    "cat_name": "Chonks",
    "overall_score": 68,
    "grade_letter": "C",
    "loaf_rank": "Apprentice Doughball",
    "bread_classification": "Dark Pumpernickel Loaf",
    "summary_critique": "Single-photo inspection limitation applied: The subject demonstrates a recognizable attempt at domestic feline baking, but substantial aerodynamic drag from the trailing appendage and a slight chicken-wing elbow flare pull this loaf into the apprentice tier.",
    "paw_tuck": {
        "score": 16,
        "status": "Slight Toe Peek Detected",
        "critique": "The front wrist area shows a minor lack of discipline with digits hovering perilously near the edge of concealment.",
        "observations": [
            "Front right paw shows slight wrist elevation",
            "Perimeter containment is marginally compromised",
            "Single-photo angle obscures secondary rear peet telemetry"
        ]
    },
    "tail_tuck": {
        "score": 8,
        "status": "Trailing Aerodynamic Drag",
        "critique": "The tail is cascading freely off the edge of the cat tree perch rather than curling flush against the flank, creating severe aerodynamic turbulence.",
        "observations": [
            "Full tail extension draping downwards",
            "Zero flank wrap observed",
            "High gravitational pull on distal tail tip"
        ]
    },
    "elbow_compactness": {
        "score": 20,
        "status": "Acceptable Joint Fold",
        "critique": "Elbows are reasonably tucked inward toward the ribcage, though a minor flare prevents this from achieving artisan masterclass status.",
        "observations": [
            "Forelimbs pressed moderately close to the chest cavity",
            "Slight lateral protrusion near the shoulder joints"
        ]
    },
    "crust_symmetry": {
        "score": 24,
        "status": "Evenly Baked Charcoal Coat",
        "critique": "The sleek gray fur coat is gorgeously toasted and exhibits a wonderful uniform color profile across the dorsal arch.",
        "observations": [
            "Rich matte charcoal pigment",
            "Solid bilateral dorsal contour",
            "Balanced rise along the spine"
        ]
    },
    "drag_coefficient": 0.58,
    "oar_detected": False,
    "face_loaf": False,
    "multi_angle_bonus": 0,
    "badges": [
        "Perch Gravity Defier",
        "Tail-Drag Infraction Recipient",
        "Midnight Fur Monolith"
    ],
    "fun_tips_for_cat": [
        "Practice curling the tail around the front paws like a cinnamon roll to eliminate aerodynamic drag.",
        "Tuck the front wrists deeper into the chest cavity during the next resting cycle.",
        "Avoid perching on narrow edges where appendages are tempted to spill over."
    ],
    "angle_notes": {
        "front": "Front view reveals a stately gray coat with a trailing tail and minor wrist visibility on the perch edge."
    },
    "best_thumbnail_index": 0,
    "thumbnail_url": "/samples/chonks_68_thumb.webp",
    "angles": [
        {"label": "Front View", "url": "/samples/chonks_68_front.webp"}
    ],
    "photo_urls": [
        "/samples/chonks_68_front.webp"
    ]
}

PRESET_CHONKS = PRESET_CHONKS_79
PRESET_BUTTERCUP = PRESET_FLASH

@app.get("/health")
@app.get("/api/health")
async def health_check():
    """Lightweight health check for monitoring and routing."""
    return {"status": "ok"}

@app.get("/api/status")
async def get_status():
    """Returns server and API key status."""
    keys = get_server_api_keys()
    return {
        "has_server_api_key": len(keys) > 0,
        "key_pool_size": len(keys),
        "genai_sdk_available": GENAI_AVAILABLE,
        "default_model": os.getenv("DEFAULT_MODEL", "gemini-3.8-flash")
    }


# Public rankings change relatively infrequently. A short in-process cache avoids
# repeating the same DynamoDB query when several visitors arrive together or a
# browser refreshes the page. Writes clear this cache immediately below.
LEADERBOARD_CACHE: Dict[str, Any] = {}
LEADERBOARD_CACHE_TTL_SECONDS = 10
LEADERBOARD_CACHE_MAX_ENTRIES = 64
MAX_LEADERBOARD_QUERY_PAGES = 5


def clear_leaderboard_cache():
    LEADERBOARD_CACHE.clear()


def query_user_entries(table, user_id: str) -> List[dict]:
    """Read every UserIndex page and deduplicate mirrored records by entry ID."""
    query_args = {
        "IndexName": "UserIndex",
        "KeyConditionExpression": Key("user_id").eq(user_id),
        "ScanIndexForward": False,
    }
    entries_by_id: Dict[str, dict] = {}
    while True:
        response = table.query(**query_args)
        for item in response.get("Items", []):
            entry_id = item.get("entry_id")
            if entry_id:
                entries_by_id.setdefault(entry_id, item)
        last_key = response.get("LastEvaluatedKey")
        if not isinstance(last_key, dict) or not last_key:
            break
        query_args["ExclusiveStartKey"] = last_key
    return list(entries_by_id.values())


def delete_entry_media(s3_client, entry_id: str) -> None:
    """Delete all stored images for an entry, including any paginated results."""
    continuation_token = None
    while True:
        request_args = {"Bucket": S3_BUCKET_NAME, "Prefix": f"thumbnails/{entry_id}"}
        if continuation_token:
            request_args["ContinuationToken"] = continuation_token
        response = s3_client.list_objects_v2(**request_args)
        for s3_obj in response.get("Contents", []):
            s3_client.delete_object(Bucket=S3_BUCKET_NAME, Key=s3_obj["Key"])
        if response.get("IsTruncated") is not True:
            break
        continuation_token = response.get("NextContinuationToken")
        if not isinstance(continuation_token, str) or not continuation_token:
            raise RuntimeError("S3 returned a truncated listing without a continuation token")

@app.get("/robots.txt", response_class=PlainTextResponse)
async def get_robots():
    """Serves robots.txt crawler directives."""
    return "User-agent: *\nAllow: /\nDisallow: /api/\n\nSitemap: https://loafed.redersoft.com/sitemap.xml\n"

@app.get("/sitemap.xml", response_class=Response)
async def get_sitemap():
    """Serve the maintained static sitemap rather than a stale one-URL copy."""
    sitemap_file = STATIC_DIR / "sitemap.xml"
    if sitemap_file.exists():
        return FileResponse(str(sitemap_file), media_type="application/xml")
    raise HTTPException(status_code=404, detail="Sitemap not found")

@app.get("/api/samples")
async def get_samples():
    """Returns available sample presets."""
    return {
        "flash": {
            "name": "Flash",
            "description": "Certified Grandmaster Tabby Boule (5 Angles)",
            "images": {
                "front": "/static/samples/flash_92_front.webp",
                "top": "/static/samples/flash_92_top.webp",
                "side": "/static/samples/flash_92_side1.webp"
            },
            "cached_analysis": PRESET_FLASH
        },
        "chonks_79": {
            "name": "Chonks",
            "description": "Charcoal Rye Boule with Disciplined Undercarriage (4 Angles)",
            "images": {
                "front": "/static/samples/chonks_79_front.webp",
                "side": "/static/samples/chonks_79_side.webp",
                "top": "/static/samples/chonks_79_top.webp"
            },
            "cached_analysis": PRESET_CHONKS_79
        },
        "chonks_68": {
            "name": "Chonks",
            "description": "Dark Pumpernickel Perch Loaf with Trailing Tail (Single Angle)",
            "images": {
                "front": "/static/samples/chonks_68_front.webp"
            },
            "cached_analysis": PRESET_CHONKS_68
        },
        "chonks": {
            "name": "Chonks",
            "description": "Charcoal Rye Boule with Disciplined Undercarriage (4 Angles)",
            "images": {
                "front": "/static/samples/chonks_79_front.webp",
                "side": "/static/samples/chonks_79_side.webp",
                "top": "/static/samples/chonks_79_top.webp"
            },
            "cached_analysis": PRESET_CHONKS_79
        },
        "buttercup": {
            "name": "Flash",
            "description": "Certified Grandmaster Tabby Boule (5 Angles)",
            "images": {
                "front": "/static/samples/flash_92_front.webp",
                "top": "/static/samples/flash_92_top.webp",
                "side": "/static/samples/flash_92_side1.webp"
            },
            "cached_analysis": PRESET_FLASH
        }
    }

# Multi-Key Pool & Health Tracking
key_exhaustion_tracker: Dict[str, float] = {}
DEFAULT_GEMINI_MODEL = os.getenv("DEFAULT_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
FALLBACK_GEMINI_MODEL = os.getenv("FALLBACK_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_REQUEST_TIMEOUT_SECONDS = max(10.0, float(os.getenv("GEMINI_REQUEST_TIMEOUT_SECONDS", "45")))
ALLOWED_SERVER_MODELS = {
    DEFAULT_GEMINI_MODEL,
    FALLBACK_GEMINI_MODEL,
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
}
MODEL_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,64}$")
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE0F"
    "]+",
    flags=re.UNICODE,
)


def strip_emojis(value: Any) -> str:
    """Removes raw emoji characters from model output to keep UI strictly editorial."""
    if value is None:
        return ""
    return EMOJI_RE.sub("", str(value)).strip()


def resolve_target_model(requested_model: Optional[str], is_server_key: bool) -> str:
    """Validates and normalizes the requested Gemini model name."""
    candidate = (requested_model or "").strip()
    if not candidate or not MODEL_NAME_RE.match(candidate):
        return DEFAULT_GEMINI_MODEL
    if is_server_key and candidate not in ALLOWED_SERVER_MODELS:
        logger.warning("Disallowed model requested on server key model=%s fallback=%s", candidate, DEFAULT_GEMINI_MODEL)
        return DEFAULT_GEMINI_MODEL
    return candidate


def compute_grade_letter(score: float) -> str:
    """Deterministically maps overall_score (0.00-100.00) to the official letter grade."""
    if score >= 95.0:
        return "A+"
    if score >= 90.0:
        return "A"
    if score >= 85.0:
        return "B+"
    if score >= 80.0:
        return "B"
    if score >= 75.0:
        return "C+"
    if score >= 65.0:
        return "C"
    if score >= 55.0:
        return "D+"
    if score >= 45.0:
        return "D"
    return "F"


def max_multi_angle_bonus_for_count(image_count: int) -> float:
    """Returns the maximum allowed multi-angle telemetry bonus for a given unique photo count."""
    if image_count <= 1:
        return 0.0
    if image_count == 2:
        return 2.0
    if image_count == 3:
        return 4.0
    return 5.0


def _clamp_float(value: Any, low: float, high: float, default: float = 0.0) -> float:
    try:
        num = float(value)
        if num != num:  # NaN guard
            num = default
    except (TypeError, ValueError):
        num = default
    return round(max(low, min(high, num)), 2)


def normalize_analysis_result(
    raw_data: Dict[str, Any],
    image_count: int,
    requested_cat_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically reconciles AI grading output: clamps scores, enforces arithmetic,
    aligns grade_letter, applies multi-angle bonus caps, zeroes disqualifications, and strips emojis.
    """
    data = dict(raw_data) if isinstance(raw_data, dict) else {}
    is_cat = bool(data.get("is_cat", True))

    sub_defaults = {
        "paw_tuck": ("Peet Concealment", "Front and rear paw concealment evaluated."),
        "tail_tuck": ("Tail Wrap", "Tail concealment and drag profile evaluated."),
        "elbow_compactness": ("Elbow Fold", "Elbow compactness and dough contour evaluated."),
        "crust_symmetry": ("Crust Symmetry", "Dorsal symmetry and coat uniformity evaluated."),
    }

    normalized_subs: Dict[str, Dict[str, Any]] = {}
    sub_sum = 0.0
    for key, (default_status, default_critique) in sub_defaults.items():
        raw_sub = data.get(key)
        if not isinstance(raw_sub, dict):
            raw_sub = {}
        score = 0.0 if not is_cat else _clamp_float(raw_sub.get("score"), 0.0, 25.0, 0.0)
        sub_sum += score
        raw_obs = raw_sub.get("observations")
        obs_list = [strip_emojis(o) for o in raw_obs if strip_emojis(o)] if isinstance(raw_obs, list) else []
        normalized_subs[key] = {
            "score": score,
            "status": strip_emojis(raw_sub.get("status")) or ("Disqualified" if not is_cat else default_status),
            "critique": strip_emojis(raw_sub.get("critique")) or ("" if not is_cat else default_critique),
            "observations": obs_list[:5],
        }

    if not is_cat:
        multi_angle_bonus = 0.0
        overall_score = 0.0
        grade_letter = "F"
        rejection_reason = strip_emojis(data.get("rejection_reason")) or strip_emojis(data.get("summary_critique")) or (
            "Disqualification: Inspector sensors could not confirm an authentic domestic feline loaf."
        )
        loaf_rank = strip_emojis(data.get("loaf_rank")) or "Audit Disqualification: Non-Feline Subject"
        bread_classification = strip_emojis(data.get("bread_classification")) or "Non-Feline Imposter"
        summary_critique = strip_emojis(data.get("summary_critique")) or rejection_reason
        drag_coefficient = 0.99
        oar_detected = False
        face_loaf = False
    else:
        max_bonus = max_multi_angle_bonus_for_count(image_count)
        multi_angle_bonus = _clamp_float(data.get("multi_angle_bonus"), 0.0, max_bonus, 0.0)
        overall_score = round(min(100.0, sub_sum + multi_angle_bonus), 2)
        grade_letter = compute_grade_letter(overall_score)
        rejection_reason = None
        loaf_rank = strip_emojis(data.get("loaf_rank")) or "Certified Domestic Loaf"
        bread_classification = strip_emojis(data.get("bread_classification")) or "Artisan Hearth Loaf"
        summary_critique = strip_emojis(data.get("summary_critique")) or "Official feline loaf posture inspection completed."
        drag_coefficient = _clamp_float(data.get("drag_coefficient"), 0.01, 0.99, 0.15)
        oar_detected = bool(data.get("oar_detected", False))
        face_loaf = bool(data.get("face_loaf", False))

    cleaned_requested_name = strip_emojis(requested_cat_name) if requested_cat_name else ""
    if cleaned_requested_name and cleaned_requested_name.lower() not in {"anonymous subject", "anonymous baker", "none"}:
        cat_name = cleaned_requested_name
    else:
        cat_name = strip_emojis(data.get("cat_name")) or "The Mysterious Loaf"

    raw_badges = data.get("badges")
    badges = [strip_emojis(b) for b in raw_badges if strip_emojis(b)][:6] if isinstance(raw_badges, list) else []

    raw_tips = data.get("fun_tips_for_cat")
    tips = [strip_emojis(t) for t in raw_tips if strip_emojis(t)][:5] if isinstance(raw_tips, list) else []

    raw_notes = data.get("angle_notes")
    angle_notes = {}
    if isinstance(raw_notes, dict):
        for k in ("front", "side", "top"):
            note_val = strip_emojis(raw_notes.get(k))
            if note_val:
                angle_notes[k] = note_val

    raw_classes = data.get("angle_classifications")
    angle_classifications: List[str] = []
    if isinstance(raw_classes, list):
        for c in raw_classes:
            c_norm = strip_emojis(c).lower()
            if c_norm in {"front", "side", "top", "other"}:
                angle_classifications.append(c_norm)
            elif "front" in c_norm:
                angle_classifications.append("front")
            elif "side" in c_norm:
                angle_classifications.append("side")
            elif "top" in c_norm:
                angle_classifications.append("top")
            else:
                angle_classifications.append("other")

    best_idx = data.get("best_thumbnail_index")
    try:
        best_idx = int(best_idx) if best_idx is not None else 0
    except (TypeError, ValueError):
        best_idx = 0

    return {
        "is_cat": is_cat,
        "rejection_reason": rejection_reason,
        "cat_name": cat_name,
        "overall_score": overall_score,
        "grade_letter": grade_letter,
        "loaf_rank": loaf_rank,
        "bread_classification": bread_classification,
        "summary_critique": summary_critique,
        "paw_tuck": normalized_subs["paw_tuck"],
        "tail_tuck": normalized_subs["tail_tuck"],
        "elbow_compactness": normalized_subs["elbow_compactness"],
        "crust_symmetry": normalized_subs["crust_symmetry"],
        "drag_coefficient": drag_coefficient,
        "oar_detected": oar_detected,
        "face_loaf": face_loaf,
        "multi_angle_bonus": multi_angle_bonus,
        "badges": badges,
        "fun_tips_for_cat": tips,
        "angle_notes": angle_notes,
        "best_thumbnail_index": best_idx,
        "angle_classifications": angle_classifications,
    }

def get_server_api_keys() -> List[str]:
    """Retrieves all configured Gemini API keys from environment variables.
    Checks GEMINI_API_KEYS (comma-separated or JSON array) and GEMINI_API_KEY.
    Returns a deduplicated list of non-empty keys.
    """
    keys: List[str] = []

    # 1. Check GEMINI_API_KEYS (supports comma-separated list or JSON array)
    env_multi = os.getenv("GEMINI_API_KEYS", "").strip()
    if env_multi:
        if env_multi.startswith("[") and env_multi.endswith("]"):
            try:
                parsed = json.loads(env_multi)
                if isinstance(parsed, list):
                    for k in parsed:
                        k_str = str(k).strip()
                        if k_str and k_str not in keys:
                            keys.append(k_str)
            except Exception as err:
                logger.warning("GEMINI_API_KEYS JSON configuration was invalid; falling back to comma-separated parsing error=%s", err)
        if not keys:
            for k in env_multi.split(","):
                k_clean = k.strip()
                if k_clean and k_clean not in keys:
                    keys.append(k_clean)

    # 2. Check GEMINI_API_KEY (supports single key or comma-separated list)
    env_single = os.getenv("GEMINI_API_KEY", "").strip()
    if env_single:
        for k in env_single.split(","):
            k_clean = k.strip()
            if k_clean and k_clean not in keys:
                keys.append(k_clean)

    # 3. Check GEMINI_API_KEY_SECONDARY / GEMINI_API_KEY_2 (explicit fallback keys)
    for env_name in ["GEMINI_API_KEY_SECONDARY", "GEMINI_API_KEY_2"]:
        env_sec = os.getenv(env_name, "").strip()
        if env_sec:
            for k in env_sec.split(","):
                k_clean = k.strip()
                if k_clean and k_clean not in keys:
                    keys.append(k_clean)

    return keys

def get_ordered_api_keys(custom_key: Optional[str] = None) -> List[str]:
    """Returns an ordered list of keys to attempt.
    If custom_key is passed, it takes top precedence.
    Healthy keys (not currently in 429 cooldown) are prioritized first.
    """
    if custom_key:
        return [custom_key]

    server_keys = get_server_api_keys()
    if not server_keys:
        return []

    now = time.time()
    healthy: List[str] = []
    cooldown: List[str] = []

    for k in server_keys:
        kid = k[-8:] if len(k) >= 8 else k
        cooldown_until = key_exhaustion_tracker.get(kid, 0)
        if now < cooldown_until:
            cooldown.append(k)
        else:
            healthy.append(k)

    return healthy + cooldown

def get_gemini_client(client_key: Optional[str] = None):
    """Instantiate Gemini client using client provided key or environment variable."""
    ordered = get_ordered_api_keys(client_key)
    if not ordered:
        return None
    return genai.Client(api_key=ordered[0])

SYSTEM_PROMPT = """You are the Senior Inspector and Chief Technical Director of the Official Cat Loaf Certification Bureau (inspired by loafed.app, Michelin-starred bakery standards, and feline aerodynamic engineering).
Your mission is to evaluate uploaded cat photos as a STRICT, DISCERNING, HIGHLY CRITICAL, YET HILARIOUSLY WITTY JUDGE.

CRITICAL DIRECTIVE ON FELINE SUBJECT VERIFICATION & SAFETY:
Your very first duty before any grading is to verify that the photo genuinely depicts a real domestic feline / cat.
- Non-Feline Animals, Humans, or Objects:
  If the photo depicts any other animal (dog, puppy, ferret, rabbit, bird, etc.), a human, food, vehicle, meme, or inanimate object:
  Set is_cat = False.
  Set overall_score = 0, grade_letter = "F", loaf_rank = "Audit Disqualification: Non-Feline Subject", bread_classification = "Non-Feline Imposter".
  Set paw_tuck.score = 0, tail_tuck.score = 0, elbow_compactness.score = 0, crust_symmetry.score = 0, multi_angle_bonus = 0.
  Set rejection_reason to a witty, polite inspection refusal (e.g. 'Disqualification: Inspector sensors detected a canine imposter rather than an authentic feline loaf!' or 'Disqualification: Subject appears to be a sandwich, not an authentic feline.').
  Set summary_critique to match this refusal.
- Inappropriate or Policy-Breaching Content:
  If the photo contains inappropriate, offensive, explicit, or non-family-friendly content:
  Set is_cat = False, overall_score = 0, grade_letter = "F", loaf_rank = "Audit Disqualification: Policy Infraction", bread_classification = "Rejected".
  Set rejection_reason = 'Disqualification: Uploaded image breaches family-friendly certification guidelines.'
  Set summary_critique = 'Disqualification: Uploaded image breaches family-friendly certification guidelines.'
- Authentic Feline:
  Only if the subject is genuinely a real domestic cat or kitten, set is_cat = True, rejection_reason = None, and proceed with full loaf certification.

CRITICAL DIRECTIVE ON GRADING STRICTNESS & CURVE:
In past inspections you were far too generous. Real feline loafing is an exacting, competitive discipline! Most household cats DO NOT achieve an A or scores in the 90s.
You must grade on a demanding, realistic curve:
- 90.00 to 100.00 (A to A+): THE SACRED CRUST. Masterclass artisan perfection (top 2% of all feline loaves). Reserved ONLY for near-flawless loaves: ALL FOUR paws 100% invisible beneath the chest from all visible angles, tail completely tucked or wrapped flush against the flank, zero chicken-wing flare, and immaculate dorsal symmetry. (Do NOT give 90+ unless the cat truly earns it!)
- 80.00 to 89.99 (B to B+): Solid artisan loaf. Minor micro-imperfections (e.g., 2mm toe peek or slightly relaxed tail tip).
- 65.00 to 79.99 (C to C+): Average, mediocre household loaf. Noticeable flaws: visible front paw pads, loose elbows, lopsided posture, or casually wandering tail. (This is where most typical household cats should land!)
- 45.00 to 64.99 (D to D+): Poor, sloppy, or heavily compromised loaf. Major infractions: one or both legs sticking out (Loaf Boat / Oar), sprawling tail, heavy chicken-winging, or melting off furniture like liquid dough.
- 0.00 to 44.99 (F): Failed loaf / Audit Disqualification. The cat is standing, sitting upright on paws (Sphinx Imposter), laying on its side, splooting, or refusing to fold limbs.

RIGID DEDUCTION PENALTIES (Apply these strictly):
1. PAW TUCK (0.00-25.00 Points):
   - 24.00-25.00: 100% stealth peet concealment. Absolute zero paw, toe bean, or wrist visibility from any angle.
   - 16.00-23.99: Minor toe peek (tip of 1 paw or toe beans slightly peeking out).
   - 10.00-15.99: Whole paw or wrist clearly visible outside the body perimeter. Deduct at least 10 points!
   - 5.00-9.99: "Loaf Boat" / Deployed Oar (one front leg extended forward while resting). Set oar_detected = True!
   - 0.00-4.99: Cat is standing or sitting upright like an Egyptian Sphinx statue.

2. TAIL TUCK (0.00-25.00 Points):
   - 24.00-25.00: Tail curled tight and flush against flank or coiled underneath like a cinnamon roll.
   - 18.00-23.99: Tail wrapped but tip sticks out or curls awkwardly.
   - 11.00-17.99: Tail trailing behind body, draping over furniture edge, or actively swishing.
   - 0.00-10.99: Sprawled tail with massive aerodynamic drag (drag_coefficient > 0.60).

3. LOAF FORM & COMPACTNESS (0.00-25.00 Points):
   - 24.00-25.00: Tight, compact boule. Elbows tucked deep against ribcage, tight dough boundary.
   - 17.00-23.99: Decent fold, but elbows slightly relaxed or slight chicken-wing bulge.
   - 10.00-16.99: Loose, melting dough. Body sagging laterally, chicken-wings flared outward.
   - Note: If the cat's nose or face is rested completely flat into the carpet or chest, set face_loaf = True (Face Loaf recognition!).

4. CRUST SYMMETRY & TOASTINESS (0.00-25.00 Points):
   - 24.00-25.00: Perfect bilateral dorsal symmetry, balanced dough rise, evenly baked coat.
   - 16.00-23.99: Slight tilt to one side, uneven spine curve, or lopsided bread rise.
   - 8.00-15.99: Heavily asymmetrical resting posture or chaotic dough lump.
   - Bread classification: Assign an accurate, funny artisanal bread type (e.g. 'Underproofed Sourdough', 'Over-Risen Brioche', 'Rustic Baguette', 'Golden Cinnamon Swirl', 'Dark Rye Boule').

SCORE ARITHMETIC & MULTI-IMAGE CALIBRATION:
- overall_score MUST be the true sum: paw_tuck.score + tail_tuck.score + elbow_compactness.score + crust_symmetry.score + multi_angle_bonus (capped at 100.00).
- SCIENTIFIC DECIMAL SCORING: All scores (paw_tuck.score, tail_tuck.score, elbow_compactness.score, crust_symmetry.score, and composite overall_score) MUST be precise decimal values with 2 decimal places (e.g., subscores like 23.45, 22.18, 21.80, 24.81 and overall_score like 92.24). Do NOT output whole integers. Two-decimal precision prevents ties and establishes a discerning, scientific evaluation standard!
- STRICT SINGLE-PHOTO PENALTY:
  When only 1 photo is submitted, you ONLY have visual evidence for a single 2D perspective. You CANNOT verify if paws or claws are peeking out on the unseen side, whether the tail is trailing awkwardly behind the body, or if rear haunches are splayed.
  Therefore, IT IS VERY HARD TO GIVE A HIGH SCORE (80.00+) WITH JUST ONE PICTURE!
  Unless that single picture is an extraordinary, unobstructed angle that definitively proves 100% paw concealment, tight tail tuck, and symmetry all at once, a 1-photo loaf score MUST be heavily conservative (typically capped in the 65.00 to 78.50 range, C to C+).
  Set multi_angle_bonus = 0.00.
  Explicitly state in the critique or tips: 'Single-photo inspection limitation applied: Without side or overhead telemetry, hidden peet infractions on unobserved flanks cannot be definitively ruled out.'
- MULTI-IMAGE BONUS (The more photos, the better the telemetry!):
  * 1 photo: 0.00 bonus points. Conservative single-plane grading.
  * 2 photos: +2.00 bonus points. Dual-plane telemetry.
  * 3 photos (ideally covering front, side, and top): +3.00 to +4.00 bonus points. High confidence 360-degree verification.
  * 4 to 5 photos: +5.00 bonus points (maximum multi-angle telemetry bonus unlocked).
- Align grade_letter strictly with overall_score:
  * 95.00-100.00: A+
  * 90.00-94.99: A
  * 85.00-89.99: B+
  * 80.00-84.99: B
  * 75.00-79.99: C+
  * 65.00-74.99: C
  * 55.00-64.99: D+
  * 45.00-54.99: D
  * 0.00-44.99: F

CAT NAME HANDLING:
- If a Cat Name is provided, use that exact name in cat_name.
- If the Cat Name is empty, unmentioned, or 'Anonymous Baker', generate a charming, humorous honorary bakery name for this subject (e.g. 'The Mysterious Loaf', 'Sir Doughington', 'Lady Brioche', 'Professor Crumb').

BEST THUMBNAIL / HERO PORTRAIT SELECTION:
- From all submitted inspection photos, choose the single most photogenic, representative picture to serve as the default Leaderboard Thumbnail.
- Select the clearest, most charming FRONT view or SIDE profile of the cat where facial expression or loaf curvature is highlighted.
- STRICT EXCLUSION: NEVER select a top-down, bird's-eye, or overhead perspective for the default thumbnail (overhead angles lack facial personality and do not make for appealing primary portraits).
- Set best_thumbnail_index to the 0-based index of your selected front or side photo.
- Set angle_classifications to an array of lowercase strings corresponding to each submitted image index ('front', 'side', 'top', or 'other').

CRITICAL FORMATTING & TONE:
- STRICT ZERO-EMOJI RULE: Never use emojis anywhere in your response. No emojis in titles, status text, critiques, observations, bread classifications, badges, or tips. Keep styling clean, dignified, witty, and editorial.
- Tone: Michelin pastry inspector meets aerodynamic engineer. Be sharp, hilarious, discerning, and weave in clever cat puns and bakery references naturally ('baking right meow', 'purr-fection', 'cat-astrophic drag', 'knead for improvement', 'paws-itively suspicious fold'). Celebrate what makes the cat charming while staying true to official loaf certification standards!
"""

@app.post("/api/grade")
async def grade_loaf(
    request: Request,
    cat_name: Optional[str] = Form(None),
    model: Optional[str] = Form("gemini-3.8-flash"),
    front: Optional[UploadFile] = File(None),
    side: Optional[UploadFile] = File(None),
    top: Optional[UploadFile] = File(None),
    images: Optional[List[UploadFile]] = File(None),
    angle_types: Optional[str] = Form(None),
    api_key: Optional[str] = Form(None),
    x_gemini_api_key: Optional[str] = Header(None),
    website_url_check: Optional[str] = Form(None)
):
    """Grades uploaded cat photos using Gemini 3.8 Flash Vision."""
    if website_url_check:
        logger.warning("Automated bot submission dropped via honeypot.")
        raise HTTPException(status_code=400, detail="Automated submission blocked.")

    # Resolve available keys to try from request header, form field, or server key pool
    client_supplied_key = api_key or x_gemini_api_key
    keys_to_try = get_ordered_api_keys(custom_key=client_supplied_key)
    
    cat_name = sanitize_cat_name(cat_name)

    # Collect all uploaded files (1 to 5 images), each validated server-side
    submitted_images = [] # list of (label, bytes, mime_type)

    async def add_upload(upload, label):
        if len(submitted_images) >= MAX_IMAGES or not (upload and upload.filename):
            return
        content, mime = await read_and_validate_image(upload)
        if content:
            submitted_images.append((label, content, mime))

    parsed_angles = []
    if angle_types:
        try:
            parsed = json.loads(angle_types)
            if isinstance(parsed, list):
                parsed_angles = [str(a).strip().lower() for a in parsed]
        except Exception as err:
            logger.warning("Invalid angle_types payload received during grading error=%s", err)

    if images:
        for idx, img in enumerate(images):
            ang = parsed_angles[idx] if idx < len(parsed_angles) else "other"
            if ang == "front":
                lbl = "Front View"
            elif ang == "side":
                lbl = "Side View"
            elif ang == "top":
                lbl = "Top (Bird's Eye) View"
            else:
                lbl = f"Inspection Photo {len(submitted_images) + 1}"
            await add_upload(img, lbl)
    else:
        # Fallback for individual named slots if images list was not provided (e.g. presets or legacy)
        if front:
            await add_upload(front, "Front View")
        if side:
            await add_upload(side, "Side View")
        if top:
            await add_upload(top, "Top (Bird's Eye) View")

    if not submitted_images:
        raise HTTPException(status_code=400, detail="Please upload between 1 and 5 cat photos.")

    # Deduplicate identical uploaded photos by SHA-256 while preserving order so duplicate
    # uploads cannot inflate multi-angle telemetry bonuses.
    unique_images = []
    submitted_hashes = []
    seen_hashes = set()
    for label, img_bytes, mime in submitted_images:
        digest = hashlib.sha256(img_bytes).hexdigest()
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        unique_images.append((label, img_bytes, mime))
        submitted_hashes.append(digest)
    submitted_images = unique_images

    # Guard against uploading or grading benchmark reference cats
    if any(h in SAMPLE_IMAGE_HASHES for h in submitted_hashes):
        raise HTTPException(
            status_code=400,
            detail="Benchmark example cats (Flash, Chonks) cannot be uploaded or submitted for evaluation. You can only evaluate cats you photographed yourself!"
        )

    # If no API key is provided, check if this matches our sample preset or provide demo analysis
    if not keys_to_try:
        logger.info("No Gemini API key supplied. Checking for demo fallback.")
        # Demo analysis fallback
        result = dict(PRESET_FLASH)
        if cat_name:
            result["cat_name"] = cat_name
        demo_image_hash = submitted_hashes[0] if submitted_hashes else None
        grade_token = generate_grade_token(
            result,
            image_hash=demo_image_hash,
            image_hashes=submitted_hashes,
            best_thumbnail_index=0,
            can_submit=False
        )
        return JSONResponse(content={
            "result": result,
            "grade_token": grade_token,
            "best_thumbnail_index": 0,
            "can_submit": False,
            "demo_mode": True,
            "message": "Graded using Demo Calibration Mode. Sample loaf benchmarks are pre-inspected to demonstrate our aerodynamic loaf scoring engine."
        })

    is_server_key = not bool(client_supplied_key)
    client_ip = get_client_ip(request)

    # Enforce free-tier anti-spam and daily limits
    allowed, limit_msg = check_free_tier_limits(client_ip, is_server_key)
    if not allowed:
        raise HTTPException(status_code=429, detail=limit_msg)

    # Call Gemini API
    if not GENAI_AVAILABLE:
        release_free_tier_limit(client_ip, is_server_key)
        raise HTTPException(
            status_code=500,
            detail="The google-genai SDK is not available on the server. Please install dependencies or use demo mode."
        )

    try:
        contents_parts = []
        if cat_name and cat_name.strip() and cat_name.strip().lower() not in ['anonymous subject', 'anonymous baker', 'none']:
            contents_parts.append(f"Subject Cat Name: {cat_name.strip()}")
        else:
            contents_parts.append("Subject Cat Name: Not specified. (Please generate a clever, humorous honorary bakery name for this cat, e.g. 'The Mysterious Loaf', 'Sir Doughington', 'Lady Brioche').")
        contents_parts.append(f"Number of angles submitted: {len(submitted_images)}")
        
        for label, img_bytes, mime in submitted_images:
            contents_parts.append(f"Inspection Image: {label}")
            contents_parts.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))
            
        contents_parts.append(
            "Please perform the official Cat Loaf Audit on this cat according to the 4 criteria: "
            "Paw Tuck (0.00-25.00), Tail Tuck (0.00-25.00), Elbow Form & Compactness (0.00-25.00), Crust/Symmetry/Toastiness (0.00-25.00). "
            "Be a strictly critical, discerning judge. Deduct points firmly for visible paws, flared elbows, or trailing tails. "
            "Score with 2-decimal-place precision (e.g. 92.24, subscores like 23.45) to ensure a scientific, fine-grained evaluation and prevent ties. "
            "Calculate overall_score (0.00-100.00), bread classification, honorary loaf rank, drag coefficient, and witty constructive feedback."
        )

        target_model = resolve_target_model(model, is_server_key)
        logger.info("Preparing Gemini evaluation model=%s image_count=%d client=%s key_count=%d", target_model, len(submitted_images), safe_identifier(client_ip), len(keys_to_try))

        safety_settings = [
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
                threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
            ),
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
            ),
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
            ),
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
            ),
        ]

        response = None
        last_api_error = None
        models_to_try = [target_model]
        if target_model != FALLBACK_GEMINI_MODEL:
            models_to_try.append(FALLBACK_GEMINI_MODEL)

        # Multi-Key Failover Loop: iterate through available keys in pool
        for key_idx, active_key in enumerate(keys_to_try):
            key_id = active_key[-8:] if len(active_key) >= 8 else "key"
            key_log_id = safe_identifier(active_key)
            client = genai.Client(api_key=active_key)
            success_for_key = False

            for attempt, model_candidate in enumerate(models_to_try):
                try:
                    logger.debug("Attempting Gemini generation key_id=%s key_position=%d key_count=%d model=%s", key_log_id, key_idx + 1, len(keys_to_try), model_candidate)
                    gen_config = types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=LoafAnalysisResult,
                        system_instruction=SYSTEM_PROMPT,
                        safety_settings=safety_settings,
                        temperature=0.3
                    )
                    response = await asyncio.wait_for(
                        asyncio.to_thread(
                            client.models.generate_content,
                            model=model_candidate,
                            contents=contents_parts,
                            config=gen_config,
                        ),
                        timeout=GEMINI_REQUEST_TIMEOUT_SECONDS,
                    )
                    success_for_key = True
                    # Clear cooldown entry on success
                    key_exhaustion_tracker.pop(key_id, None)
                    break
                except Exception as attempt_err:
                    err_text = str(attempt_err)
                    err_lower = err_text.lower()
                    last_api_error = attempt_err

                    # 1. Transient upstream error (503/500/504/timeout) -> retry secondary model on same key
                    is_transient = (
                        isinstance(attempt_err, asyncio.TimeoutError)
                        or "503" in err_text
                        or "500" in err_text
                        or "504" in err_text
                        or "UNAVAILABLE" in err_text
                        or "deadline" in err_lower
                        or "timed out" in err_lower
                    )
                    if is_transient and attempt < len(models_to_try) - 1:
                        logger.warning("Gemini model transient failure; retrying key_id=%s model=%s fallback_model=%s", key_log_id, model_candidate, models_to_try[attempt + 1])
                        await asyncio.sleep(1.0)
                        continue

                    # 2. 429 Quota Exceeded -> put key on 15-minute cooldown and break to fail over to next key
                    if "RESOURCE_EXHAUSTED" in err_text or "429" in err_text or "quota" in err_lower:
                        key_exhaustion_tracker[key_id] = time.time() + 900
                        logger.warning("Gemini key quota exhausted; entering cooldown key_id=%s", key_log_id)
                        break

                    # 3. 403 / Invalid key -> break to fail over to next key
                    if "API_KEY_INVALID" in err_text or "403" in err_text or "unregistered" in err_text:
                        logger.error("Gemini key rejected key_id=%s", key_log_id)
                        break

                    # 4. Content policy or 400 Bad Request
                    if "SAFETY" in err_text or "harm" in err_lower or "blocked" in err_lower or "400" in err_text:
                        raise attempt_err

            if success_for_key:
                logger.info("Loaf evaluation succeeded key_id=%s", key_log_id)
                break
            elif key_idx < len(keys_to_try) - 1:
                next_key_log_id = safe_identifier(keys_to_try[key_idx + 1])
                logger.warning("Failing over Gemini key key_id=%s next_key_id=%s", key_log_id, next_key_log_id)
                continue

        if not response or not response.text:
            if last_api_error:
                raise last_api_error
            raise HTTPException(
                status_code=400,
                detail="The uploaded photo could not be evaluated due to content safety guidelines. Please ensure your photos are family-friendly cat pictures."
            )

        try:
            raw_analysis = json.loads(response.text)
        except json.JSONDecodeError as parse_err:
            logger.error("Gemini returned malformed JSON during grading error=%s", parse_err)
            release_free_tier_limit(client_ip, is_server_key)
            raise HTTPException(
                status_code=503,
                detail="The loaf inspector returned an incomplete scorecard. Please try again in a moment."
            )

        analysis_data = normalize_analysis_result(
            raw_analysis,
            image_count=len(submitted_images),
            requested_cat_name=cat_name,
        )

        is_cat = bool(analysis_data.get("is_cat", True))

        if not is_cat:
            logger.info("Loaf inspection disqualified reason=%s", analysis_data.get("rejection_reason"))
            return JSONResponse(content={
                "result": analysis_data,
                "grade_token": None,
                "can_submit": False,
                "demo_mode": False
            })

        all_image_hashes = submitted_hashes
        best_idx = analysis_data.get("best_thumbnail_index")
        angle_classes = analysis_data.get("angle_classifications") or []
        
        # Verify best_idx is valid and not an overhead/top view
        if best_idx is not None and 0 <= best_idx < len(submitted_images):
            chosen_cls = angle_classes[best_idx].lower() if best_idx < len(angle_classes) else ""
            if "top" in chosen_cls:
                front_cand = next((i for i, c in enumerate(angle_classes) if "front" in c.lower()), None)
                side_cand = next((i for i, c in enumerate(angle_classes) if "side" in c.lower()), None)
                best_idx = front_cand if front_cand is not None else (side_cand if side_cand is not None else best_idx)
        else:
            front_cand = next((i for i, c in enumerate(angle_classes) if "front" in c.lower()), None)
            side_cand = next((i for i, c in enumerate(angle_classes) if "side" in c.lower()), None)
            best_idx = front_cand if front_cand is not None else (side_cand if side_cand is not None else 0)

        primary_image_hash = all_image_hashes[best_idx] if (all_image_hashes and best_idx < len(all_image_hashes)) else (all_image_hashes[0] if all_image_hashes else None)
        grade_token = generate_grade_token(
            analysis_data,
            image_hash=primary_image_hash,
            image_hashes=all_image_hashes,
            best_thumbnail_index=best_idx
        )
        return JSONResponse(content={
            "result": analysis_data,
            "grade_token": grade_token,
            "best_thumbnail_index": best_idx,
            "can_submit": True,
            "demo_mode": False
        })

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Gemini API error: {e}", exc_info=True)
        err_str = str(e)
        err_lower = err_str.lower()
        if isinstance(e, asyncio.TimeoutError) or "timed out" in err_lower or "deadline" in err_lower:
            release_free_tier_limit(client_ip, is_server_key)
            raise HTTPException(
                status_code=504,
                detail="The loaf inspection took too long to finish. Your hourly slot was not used—please try again in a moment."
            )
        if "SAFETY" in err_str or "harm" in err_lower or "blocked" in err_lower:
            raise HTTPException(
                status_code=400,
                detail="The uploaded photo could not be processed due to content safety guidelines. Please ensure your photos are family-friendly cat pictures."
            )
        elif "API_KEY_INVALID" in err_str or "403" in err_str or "unregistered" in err_str:
            release_free_tier_limit(client_ip, is_server_key)
            raise HTTPException(
                status_code=503,
                detail="The evaluation service is temporarily unavailable due to scheduled maintenance. Please check back shortly."
            )
        elif "RESOURCE_EXHAUSTED" in err_str or "429" in err_str or "quota" in err_lower:
            release_free_tier_limit(client_ip, is_server_key)
            raise HTTPException(
                status_code=429,
                detail="The bakery ovens are currently at maximum capacity for today. Daily public evaluation slots have been filled. Please check back tomorrow when fresh slots open up, or explore Flash's certified benchmark dataset below!"
            )
        elif "503" in err_str or "UNAVAILABLE" in err_str or "high demand" in err_lower:
            release_free_tier_limit(client_ip, is_server_key)
            raise HTTPException(
                status_code=503,
                detail="The AI vision model is experiencing temporary high demand from Google. Your hourly slot was not used—please wait a few moments and try again."
            )
        elif "400" in err_str or "INVALID_ARGUMENT" in err_str:
            raise HTTPException(
                status_code=400,
                detail="Unable to process uploaded images. Please ensure files are valid JPEG, PNG, or WebP images."
            )
        else:
            release_free_tier_limit(client_ip, is_server_key)
            raise HTTPException(
                status_code=500,
                detail="Something went wrong while baking your loaf scorecard. Your hourly slot was not used—please try again shortly."
            )


# Leaderboard & Authentication Endpoints

class TokenExchangeRequest(BaseModel):
    code: str
    redirect_uri: str
    code_verifier: Optional[str] = None


@app.get("/api/auth/config")
async def get_auth_config():
    """Returns public Cognito authentication parameters for the client."""
    return {
        "user_pool_id": COGNITO_USER_POOL_ID,
        "client_id": COGNITO_CLIENT_ID,
        "domain": COGNITO_DOMAIN,
        "region": AWS_REGION
    }


RECENT_SIGNIN_NOTIFICATIONS: Dict[str, float] = {}


def send_google_signin_notification(id_token: str):
    """Dispatches a stylized Google Sign-In security heads-up notification via AWS SES."""
    if not id_token:
        return

    try:
        claims = jwt.decode(id_token, options={"verify_signature": False})
    except Exception as e:
        logger.warning(f"Could not decode id_token for sign-in notification: {e}")
        return

    email = (claims.get("email") or "").strip().lower()
    if not email:
        return

    # Verify if authentication was performed via Google
    is_google = False
    identities = claims.get("identities", [])
    if identities:
        if isinstance(identities, str):
            try:
                identities = json.loads(identities)
            except Exception as err:
                logger.warning("Could not parse sign-in identity claims email=%s error=%s", safe_identifier(email), err)
        if isinstance(identities, list):
            for ident in identities:
                if isinstance(ident, dict) and "google" in str(ident.get("providerName", "")).lower():
                    is_google = True
                    break

    cognito_username = str(claims.get("cognito:username") or claims.get("username", "")).lower()
    if "google" in cognito_username:
        is_google = True

    if not is_google:
        logger.debug("Sign-in token is not Google provider; skipping security alert email=%s", safe_identifier(email))
        return

    # In-memory sliding window deduplication (15 minutes)
    now = time.time()
    last_notified = RECENT_SIGNIN_NOTIFICATIONS.get(email, 0.0)
    if now - last_notified < 900:
        logger.debug("Skipping duplicate Google sign-in notification email=%s age_seconds=%d", safe_identifier(email), int(now - last_notified))
        return

    RECENT_SIGNIN_NOTIFICATIONS[email] = now

    raw_name = claims.get("name") or claims.get("cognito:username") or email.split("@")[0]
    clean_display_name = re.sub(r'[^a-zA-Z0-9\s_\-\.]', '', raw_name).strip()[:30] or "Baker"

    formatted_time = datetime.now(timezone.utc).strftime("%B %d, %Y at %I:%M %p UTC")
    logo_url = "https://loafed.redersoft.com/static/logo.png"
    website_url = "https://loafed.redersoft.com"
    subject = "Loafed AI -- Google Sign-In Security Notice"

    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="X-UA-Compatible" content="IE=edge">
  <title>{subject}</title>
  <!--[if mso]>
  <style type="text/css">
    body, table, td {{ font-family: Arial, Helvetica, sans-serif !important; }}
  </style>
  <![endif]-->
  <style type="text/css">
    @media only screen and (max-width: 520px) {{
      .outer-wrapper {{
        padding: 16px 8px 32px 8px !important;
      }}
      .main-card {{
        border-radius: 16px !important;
      }}
      .card-content {{
        padding: 22px 18px 20px 18px !important;
      }}
      .header-table {{
        margin-bottom: 20px !important;
        padding-bottom: 16px !important;
      }}
      .header-left-col {{
        display: block !important;
        width: 100% !important;
      }}
      .header-badge-col {{
        display: block !important;
        width: 100% !important;
        text-align: left !important;
        padding-top: 10px !important;
      }}
      .brand-title {{
        font-size: 20px !important;
      }}
      .brand-sub {{
        font-size: 10.5px !important;
        line-height: 1.35 !important;
      }}
      .heading-title {{
        font-size: 20px !important;
      }}
      .session-table {{
        font-size: 12px !important;
      }}
      .session-label {{
        width: 40% !important;
      }}
      .footer-td {{
        padding: 18px 16px !important;
      }}
    }}
  </style>
</head>
<body style="margin: 0; padding: 0; background-color: #fffaf4; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; color: #292524; -webkit-font-smoothing: antialiased;">
  <div style="display: none; font-size: 1px; color: #fffaf4; line-height: 1px; max-height: 0px; max-width: 0px; opacity: 0; overflow: hidden;">
    Heads up: Your Loafed AI account was just accessed with Google Sign-In on {formatted_time}.
  </div>

  <table width="100%" border="0" cellspacing="0" cellpadding="0" class="outer-wrapper" style="background-color: #fffaf4; padding: 36px 16px 48px 16px;">
    <tr>
      <td align="center">
        <table width="100%" border="0" cellspacing="0" cellpadding="0" class="main-card" style="max-width: 580px; background-color: #ffffff; border: 1px solid #fed7aa; border-radius: 20px; box-shadow: 0 10px 30px -10px rgba(234, 88, 12, 0.12); overflow: hidden;">
          <tr>
            <td height="5" style="background: linear-gradient(90deg, #ea580c 0%, #f97316 50%, #d97706 100%);"></td>
          </tr>
          <tr>
            <td class="card-content" style="padding: 36px 32px 28px 32px;">
              <table width="100%" border="0" cellspacing="0" cellpadding="0" class="header-table" style="margin-bottom: 28px; border-bottom: 1px solid #ffedd5; padding-bottom: 22px;">
                <tr>
                  <td valign="middle" class="header-left-col">
                    <table border="0" cellspacing="0" cellpadding="0">
                      <tr>
                        <td width="52" valign="middle" style="padding-right: 12px;">
                          <a href="{website_url}" target="_blank" style="text-decoration: none; display: block;">
                            <img src="{logo_url}" alt="Loafed AI Mascot" width="48" height="48" class="logo-img" style="display: block; width: 48px; height: 48px; border-radius: 12px; border: 1.5px solid #fed7aa; background-color: #fff7ed; object-fit: contain;" />
                          </a>
                        </td>
                        <td valign="middle">
                          <div class="brand-title" style="font-size: 22px; font-weight: 900; letter-spacing: -0.5px; color: #1c1917; line-height: 1.2;">
                            Loafed<span style="color: #ea580c;">AI</span>
                          </div>
                          <div class="brand-sub" style="font-size: 11px; color: #9a3412; letter-spacing: 0.5px; font-weight: 700; margin-top: 3px; line-height: 1.3;">
                            Feline Posture &amp; Silhouette Certification Bureau
                          </div>
                        </td>
                      </tr>
                    </table>
                  </td>
                  <td align="right" valign="middle" class="header-badge-col">
                    <span style="display: inline-block; padding: 5px 12px; background-color: #ffedd5; border: 1px solid #fed7aa; border-radius: 999px; font-size: 10px; font-weight: 800; color: #9a3412; letter-spacing: 0.8px; text-transform: uppercase; white-space: nowrap;">
                      SECURITY NOTICE
                    </span>
                  </td>
                </tr>
              </table>

              <h1 class="heading-title" style="color: #1c1917; font-size: 22px; font-weight: 900; margin: 0 0 12px 0; line-height: 1.3; letter-spacing: -0.3px;">
                Google Sign-In Detected
              </h1>
              <p style="color: #57534e; font-size: 14px; line-height: 1.6; margin: 0 0 20px 0;">
                Hello Baker <strong>{clean_display_name}</strong>,
              </p>
              <p style="color: #57534e; font-size: 14px; line-height: 1.6; margin: 0 0 24px 0;">
                We wanted to give you a quick heads up that your Loafed AI account was just accessed using Google Sign-In.
              </p>

              <table width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color: #fff7ed; border: 1px solid #fed7aa; border-radius: 14px; margin-bottom: 24px;">
                <tr>
                  <td style="padding: 20px;">
                    <div style="font-size: 11px; font-weight: 800; letter-spacing: 1.5px; color: #9a3412; text-transform: uppercase; margin-bottom: 12px;">
                      SESSION DETAILS
                    </div>
                    <table width="100%" border="0" cellspacing="0" cellpadding="0" class="session-table" style="font-size: 13px;">
                      <tr>
                        <td class="session-label" style="color: #78716c; padding-bottom: 8px; width: 35%;">Account:</td>
                        <td style="color: #1c1917; font-weight: 700; padding-bottom: 8px; word-break: break-all;">{email}</td>
                      </tr>
                      <tr>
                        <td class="session-label" style="color: #78716c; padding-bottom: 8px; width: 35%;">Auth Provider:</td>
                        <td style="color: #1c1917; font-weight: 700; padding-bottom: 8px;">Google Single Sign-On</td>
                      </tr>
                      <tr>
                        <td class="session-label" style="color: #78716c; padding-bottom: 8px; width: 35%;">Date &amp; Time:</td>
                        <td style="color: #1c1917; font-weight: 700; padding-bottom: 8px;">{formatted_time}</td>
                      </tr>
                      <tr>
                        <td class="session-label" style="color: #78716c;">Status:</td>
                        <td style="color: #15803d; font-weight: 800;">Authenticated Successfully</td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>

              <table width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color: #fafaf9; border: 1px solid #e7e5e4; border-radius: 12px; margin-bottom: 24px;">
                <tr>
                  <td style="padding: 16px 18px; font-size: 12.5px; color: #57534e; line-height: 1.6;">
                    <strong style="color: #1c1917;">Was this you?</strong> If you just signed in, you can safely disregard this message. You are all set to audit cat loaves, download official certificates, and compete on the leaderboard.<br><br>
                    <strong style="color: #b91c1c;">Did not sign in?</strong> If this was not you, please check your Google account security settings immediately and unlink unauthorized sessions.
                  </td>
                </tr>
              </table>

              <table width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-top: 10px;">
                <tr>
                  <td align="center">
                    <a href="{website_url}" target="_blank" style="display: inline-block; padding: 12px 32px; background-color: #ea580c; color: #ffffff; text-decoration: none; font-size: 13px; font-weight: 800; border-radius: 12px; box-shadow: 0 4px 12px rgba(234, 88, 12, 0.25);">
                      Open Loafed AI
                    </a>
                  </td>
                </tr>
              </table>

            </td>
          </tr>

          <tr>
            <td class="footer-td" style="background-color: #fafaf9; border-top: 1px solid #f5f5f4; padding: 22px 32px; text-align: center;">
              <p style="font-size: 11px; color: #78716c; line-height: 1.6; margin: 0 0 8px 0;">
                <strong>Loafed AI</strong> &bull; An open feline posture appreciation project by <a href="https://redersoft.com" target="_blank" style="color: #ea580c; text-decoration: none; font-weight: 700;">RederSoft</a>
              </p>
              <p style="font-size: 11px; color: #a8a29e; line-height: 1.5; margin: 0;">
                <a href="{website_url}/leaderboard" target="_blank" style="color: #78716c; text-decoration: underline;">Leaderboard</a> &bull;
                <a href="{website_url}" target="_blank" style="color: #78716c; text-decoration: underline;">Audit Loaf</a> &bull;
                <a href="https://redersoft.com" target="_blank" style="color: #78716c; text-decoration: underline;">RederSoft</a>
              </p>
              <p style="font-size: 10px; color: #a8a29e; margin: 8px 0 0 0;">
                &copy; 2026 RederSoft. All rights reserved.
              </p>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    text_body = f"""Loafed AI -- Google Sign-In Security Notice

Hello Baker {clean_display_name},

We wanted to give you a quick heads up that your Loafed AI account was just accessed using Google Sign-In.

SESSION DETAILS:
- Account: {email}
- Auth Provider: Google Single Sign-On
- Date & Time: {formatted_time}
- Status: Authenticated Successfully

Was this you?
If you just signed in, you can safely disregard this message. You are all set to audit cat loaves and compete on the leaderboard: {website_url}

Did not sign in?
If this was not you, please check your Google account security settings immediately and unlink unauthorized sessions.

--
Loafed AI - Feline Posture & Silhouette Certification Bureau
An open feline posture appreciation project by RederSoft
https://loafed.redersoft.com
"""

    session = get_boto3_session()
    ses_client = session.client("ses", region_name=AWS_REGION)

    try:
        resp = ses_client.send_email(
            Source="Loafed AI Security <notifications@redersoft.com>",
            Destination={"ToAddresses": [email]},
            Message={
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {
                    "Html": {"Data": html_body, "Charset": "UTF-8"},
                    "Text": {"Data": text_body, "Charset": "UTF-8"}
                }
            }
        )
        logger.info("Dispatched Google sign-in heads-up email email=%s message_id=%s", safe_identifier(email), resp.get("MessageId", "-"))
    except ClientError as ce:
        err_msg = ce.response.get("Error", {}).get("Message", str(ce))
        logger.warning("Could not send Google sign-in notification via SES email=%s error_code=%s", safe_identifier(email), ce.response.get("Error", {}).get("Code", "unknown"))
    except Exception as ex:
        logger.warning("Unexpected error sending Google sign-in email=%s error=%s", safe_identifier(email), ex, exc_info=True)


@app.post("/api/auth/token")
async def exchange_auth_code(req: TokenExchangeRequest, background_tasks: BackgroundTasks):
    """Securely proxies authorization code exchange with Cognito Hosted UI."""
    token_url = f"https://{COGNITO_DOMAIN}/oauth2/token"
    payload = {
        "grant_type": "authorization_code",
        "client_id": COGNITO_CLIENT_ID,
        "redirect_uri": req.redirect_uri,
        "code": req.code
    }
    if req.code_verifier:
        payload["code_verifier"] = req.code_verifier

    encoded_data = urllib.parse.urlencode(payload).encode("utf-8")
    http_req = urllib.request.Request(
        token_url,
        data=encoded_data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Loafed-Backend/1.0"
        }
    )
    try:
        with urllib.request.urlopen(http_req, timeout=10) as resp:
            tokens = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Do not write the provider response body: OAuth errors can echo request data.
        e.read()
        logger.warning("Cognito token exchange failed status=%d", e.code)
        raise HTTPException(status_code=e.code, detail="Authorization code exchange failed.")
    except Exception as e:
        logger.error("Token exchange connection error=%s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Token exchange connection error.")

    # Dispatch Google Sign-In heads-up security notification in background
    id_token = tokens.get("id_token")
    if id_token:
        background_tasks.add_task(send_google_signin_notification, id_token)

    return tokens


# Direct Email / Password Authentication Endpoints (RederSoft Auth Pattern)

class EmailSignInRequest(BaseModel):
    email: str
    password: str


class EmailSignUpRequest(BaseModel):
    email: str
    password: str
    display_name: Optional[str] = None


class EmailConfirmRequest(BaseModel):
    email: str
    code: str
    password: Optional[str] = None


class EmailResendRequest(BaseModel):
    email: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ConfirmForgotPasswordRequest(BaseModel):
    email: str
    code: str
    new_password: str


@app.post("/api/auth/email/signin")
async def email_signin(req: EmailSignInRequest):
    """Direct Cognito email/password authentication (RederSoft in-modal auth pattern)."""
    email = req.email.strip().lower()
    if not email or not req.password:
        raise HTTPException(status_code=400, detail="Email and password are required.")

    session = get_boto3_session()
    client = session.client("cognito-idp", region_name=AWS_REGION)
    try:
        resp = client.initiate_auth(
            ClientId=COGNITO_CLIENT_ID,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={
                "USERNAME": email,
                "PASSWORD": req.password
            }
        )
        auth_res = resp.get("AuthenticationResult", {})
        return {
            "id_token": auth_res.get("IdToken"),
            "access_token": auth_res.get("AccessToken"),
            "refresh_token": auth_res.get("RefreshToken"),
            "expires_in": auth_res.get("ExpiresIn"),
            "token_type": auth_res.get("TokenType", "Bearer")
        }
    except ClientError as e:
        err_code = e.response.get("Error", {}).get("Code", "")
        err_msg = e.response.get("Error", {}).get("Message", str(e))
        if err_code == "UserNotConfirmedException":
            raise HTTPException(status_code=403, detail="USER_NOT_CONFIRMED: Please verify your email with the 6-digit code.")
        elif err_code in ("NotAuthorizedException", "UserNotFoundException"):
            raise HTTPException(status_code=401, detail="Incorrect email address or password.")
        elif err_code == "PasswordResetRequiredException":
            raise HTTPException(status_code=400, detail="Password reset required. Please use Forgot Password.")
        else:
            raise HTTPException(status_code=400, detail=err_msg)


@app.post("/api/auth/email/signup")
async def email_signup(req: EmailSignUpRequest):
    """Direct Cognito user registration with email verification code dispatch."""
    email = req.email.strip().lower()
    password = req.password

    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required.")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters long.")

    if req.display_name and req.display_name.strip():
        display_name = validate_and_sanitize_name(req.display_name, field_label="Display Name", min_len=2, max_len=30)
    else:
        fallback = re.sub(r'[^a-zA-Z0-9]', '', email.split("@")[0])[:20]
        display_name = fallback if len(fallback) >= 2 else "Baker"

    session = get_boto3_session()
    client = session.client("cognito-idp", region_name=AWS_REGION)
    try:
        user_attrs = [
            {"Name": "email", "Value": email},
            {"Name": "name", "Value": display_name}
        ]
        resp = client.sign_up(
            ClientId=COGNITO_CLIENT_ID,
            Username=email,
            Password=password,
            UserAttributes=user_attrs,
            ClientMetadata={"app": "loafed"}
        )
        return {
            "user_confirmed": resp.get("UserConfirmed", False),
            "user_sub": resp.get("UserSub"),
            "message": "Account created! Please enter the 6-digit verification code sent to your email."
        }
    except ClientError as e:
        err_code = e.response.get("Error", {}).get("Code", "")
        err_msg = e.response.get("Error", {}).get("Message", str(e))
        if err_code == "UsernameExistsException":
            raise HTTPException(status_code=409, detail="An account with this email already exists. Please sign in.")
        elif err_code == "InvalidPasswordException":
            raise HTTPException(status_code=400, detail=f"Password does not meet requirements: {err_msg}")
        elif err_code == "InvalidParameterException":
            raise HTTPException(status_code=400, detail=err_msg)
        else:
            raise HTTPException(status_code=400, detail=err_msg)


@app.post("/api/auth/email/confirm")
async def email_confirm(req: EmailConfirmRequest):
    """Verifies a newly registered user with their 6-digit confirmation code and logs them in."""
    email = req.email.strip().lower()
    code = req.code.strip()
    if not email or not code:
        raise HTTPException(status_code=400, detail="Email and confirmation code are required.")

    session = get_boto3_session()
    client = session.client("cognito-idp", region_name=AWS_REGION)
    try:
        client.confirm_sign_up(
            ClientId=COGNITO_CLIENT_ID,
            Username=email,
            ConfirmationCode=code
        )
        # Auto sign-in if password was supplied
        if req.password:
            try:
                auth_resp = client.initiate_auth(
                    ClientId=COGNITO_CLIENT_ID,
                    AuthFlow="USER_PASSWORD_AUTH",
                    AuthParameters={
                        "USERNAME": email,
                        "PASSWORD": req.password
                    }
                )
                auth_res = auth_resp.get("AuthenticationResult", {})
                return {
                    "confirmed": True,
                    "id_token": auth_res.get("IdToken"),
                    "access_token": auth_res.get("AccessToken"),
                    "refresh_token": auth_res.get("RefreshToken"),
                    "expires_in": auth_res.get("ExpiresIn"),
                    "token_type": auth_res.get("TokenType", "Bearer")
                }
            except Exception as login_err:
                logger.warning(f"Auto-login after confirmation failed: {login_err}")

        return {"confirmed": True, "message": "Email confirmed successfully! You can now sign in."}
    except ClientError as e:
        err_code = e.response.get("Error", {}).get("Code", "")
        err_msg = e.response.get("Error", {}).get("Message", str(e))
        if err_code == "CodeMismatchException":
            raise HTTPException(status_code=400, detail="Invalid verification code. Please check your email and try again.")
        elif err_code == "ExpiredCodeException":
            raise HTTPException(status_code=400, detail="Verification code has expired. Please request a new code.")
        elif err_code == "NotAuthorizedException":
            return {"confirmed": True, "message": "User is already confirmed. Please sign in."}
        else:
            raise HTTPException(status_code=400, detail=err_msg)


@app.post("/api/auth/email/resend-code")
async def email_resend_code(req: EmailResendRequest):
    """Resends a 6-digit confirmation code to unconfirmed user."""
    email = req.email.strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="Email is required.")
    session = get_boto3_session()
    client = session.client("cognito-idp", region_name=AWS_REGION)
    try:
        client.resend_confirmation_code(
            ClientId=COGNITO_CLIENT_ID,
            Username=email,
            ClientMetadata={"app": "loafed"}
        )
        return {"status": "code_resent", "message": "A fresh 6-digit verification code has been emailed to you."}
    except ClientError as e:
        err_msg = e.response.get("Error", {}).get("Message", str(e))
        raise HTTPException(status_code=400, detail=err_msg)


@app.post("/api/auth/email/forgot-password")
async def email_forgot_password(req: ForgotPasswordRequest):
    """Initiates password reset by sending a reset code to the user's email."""
    email = req.email.strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="Email is required.")
    session = get_boto3_session()
    client = session.client("cognito-idp", region_name=AWS_REGION)
    try:
        client.forgot_password(
            ClientId=COGNITO_CLIENT_ID,
            Username=email,
            ClientMetadata={"app": "loafed"}
        )
        return {"status": "reset_code_sent", "message": "Password reset code sent to your email."}
    except ClientError as e:
        err_code = e.response.get("Error", {}).get("Code", "")
        if err_code == "UserNotFoundException":
            return {"status": "reset_code_sent", "message": "If an account exists with this email, a reset code was sent."}
        err_msg = e.response.get("Error", {}).get("Message", str(e))
        raise HTTPException(status_code=400, detail=err_msg)


@app.post("/api/auth/email/confirm-forgot-password")
async def email_confirm_forgot_password(req: ConfirmForgotPasswordRequest):
    """Confirms password reset with verification code and sets the new password."""
    email = req.email.strip().lower()
    code = req.code.strip()
    new_password = req.new_password
    if not email or not code or not new_password:
        raise HTTPException(status_code=400, detail="Email, code, and new password are required.")
    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 characters long.")

    session = get_boto3_session()
    client = session.client("cognito-idp", region_name=AWS_REGION)
    try:
        client.confirm_forgot_password(
            ClientId=COGNITO_CLIENT_ID,
            Username=email,
            ConfirmationCode=code,
            Password=new_password
        )
        try:
            auth_resp = client.initiate_auth(
                ClientId=COGNITO_CLIENT_ID,
                AuthFlow="USER_PASSWORD_AUTH",
                AuthParameters={
                    "USERNAME": email,
                    "PASSWORD": new_password
                }
            )
            auth_res = auth_resp.get("AuthenticationResult", {})
            return {
                "reset": True,
                "id_token": auth_res.get("IdToken"),
                "access_token": auth_res.get("AccessToken"),
                "refresh_token": auth_res.get("RefreshToken"),
                "expires_in": auth_res.get("ExpiresIn"),
                "token_type": auth_res.get("TokenType", "Bearer")
            }
        except Exception as login_err:
            logger.warning("Password reset succeeded but automatic sign-in failed email=%s error=%s", safe_identifier(email), login_err)
            return {"reset": True, "message": "Password updated successfully! Please sign in."}
    except ClientError as e:
        err_code = e.response.get("Error", {}).get("Code", "")
        err_msg = e.response.get("Error", {}).get("Message", str(e))
        if err_code == "CodeMismatchException":
            raise HTTPException(status_code=400, detail="Invalid verification code. Please check your email.")
        elif err_code == "ExpiredCodeException":
            raise HTTPException(status_code=400, detail="Verification code has expired. Please request a new code.")
        else:
            raise HTTPException(status_code=400, detail=err_msg)


@app.post("/api/leaderboard/submit")
async def submit_to_leaderboard(
    authorization: Optional[str] = Header(None),
    grade_token: str = Form(...),
    cat_name: Optional[str] = Form(None),
    display_name: Optional[str] = Form(None),
    photo: Optional[UploadFile] = File(None),
    photos: Optional[List[UploadFile]] = File(None),
    photo_labels: Optional[str] = Form(None),
    primary_photo_index: Optional[int] = Form(0)
):
    """Submits a verified cat loaf evaluation to the public leaderboard with all submitted inspection angles."""
    user_claims = verify_cognito_token(authorization)
    user_id = user_claims.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="User identification missing.")

    # Validate HMAC score token
    score_data = verify_grade_token(grade_token)
    if score_data.get("can_submit") is False:
        raise HTTPException(
            status_code=400,
            detail="Benchmark and example cats cannot be submitted to the leaderboard. You can only submit a cat you photographed and uploaded yourself!"
        )

    # Validate and sanitize required Cat's Name and Baker Display Name
    raw_cat_name = (cat_name or "").strip() or score_data.get("cat_name")
    validated_cat_name = validate_and_sanitize_name(
        raw_cat_name,
        field_label="Cat's Name",
        min_len=2,
        max_len=40,
        allow_hash=True
    )

    # Signed-in users must use their profile baker tag — never a one-off name
    # supplied by the submission form. The email fallback is only for older or
    # provider-specific tokens that do not carry the Cognito `name` claim.
    raw_display_name = (user_claims.get("name") or "").strip() or (
        user_claims.get("email", "").split("@")[0] if user_claims.get("email") else None
    )
    validated_display_name = validate_and_sanitize_name(
        raw_display_name,
        field_label="Baker Display Name",
        min_len=2,
        max_len=30
    )

    # Collect and validate uploaded photos (accepts multiple angle files or single legacy photo)
    raw_uploads = []
    if photos:
        raw_uploads = [p for p in photos if p and p.filename]
    if not raw_uploads and photo and photo.filename:
        raw_uploads = [photo]

    if not raw_uploads:
        raise HTTPException(status_code=400, detail="A valid photo is required for leaderboard submission.")

    validated_images = []
    for f in raw_uploads[:5]:
        content, mime = await read_and_validate_image(f)
        if content:
            validated_images.append((content, mime))

    if not validated_images:
        raise HTTPException(status_code=400, detail="Could not process submitted photo files. Please ensure valid JPEG, PNG, or WebP.")

    # Cryptographic Image Binding check: confirm all uploaded photos match audited photo hashes
    allowed_hashes = set()
    if score_data.get("image_sha256"):
        allowed_hashes.add(score_data["image_sha256"])
    if score_data.get("image_hashes"):
        allowed_hashes.update(h for h in score_data["image_hashes"] if h)

    uploaded_hashes = [hashlib.sha256(c).hexdigest() for c, _ in validated_images]
    if any(h in SAMPLE_IMAGE_HASHES for h in uploaded_hashes):
        raise HTTPException(
            status_code=400,
            detail="Benchmark and example cats cannot be submitted to the leaderboard. You can only submit a cat you photographed and uploaded yourself!"
        )
    if not allowed_hashes or not all(h in allowed_hashes for h in uploaded_hashes):
        logger.warning("Image hash mismatch on leaderboard submission allowed_count=%d uploaded_count=%d", len(allowed_hashes), len(uploaded_hashes))
        raise HTTPException(
            status_code=400,
            detail="The uploaded photo does not match the image certified during grading. Please submit the exact photo that was inspected."
        )

    # Parse angle labels
    labels = []
    if photo_labels:
        try:
            parsed = json.loads(photo_labels)
            if isinstance(parsed, list):
                labels = [str(lbl).strip() for lbl in parsed]
        except Exception as err:
            logger.warning("Invalid photo_labels payload during leaderboard submission error=%s", err)
    while len(labels) < len(validated_images):
        idx = len(labels)
        labels.append("Front View" if idx == 0 else ("Side View" if idx == 1 else ("Overhead (Top) View" if idx == 2 else f"Angle {idx + 1}")))

    # Select primary thumbnail index (Best front or side, NOT top)
    chosen_idx = int(primary_photo_index) if (primary_photo_index is not None and 0 <= int(primary_photo_index) < len(validated_images)) else 0
    chosen_lbl = labels[chosen_idx].lower()
    if "top" in chosen_lbl or "overhead" in chosen_lbl or "dorsal" in chosen_lbl:
        # Avoid top view for default thumbnail if a front or side view is present
        best_alt = next((i for i, lbl in enumerate(labels) if "front" in lbl.lower()), None)
        if best_alt is None:
            best_alt = next((i for i, lbl in enumerate(labels) if "side" in lbl.lower()), None)
        if best_alt is None:
            best_alt = next((i for i, lbl in enumerate(labels) if "top" not in lbl.lower() and "overhead" not in lbl.lower()), None)
        if best_alt is not None:
            chosen_idx = best_alt

    primary_image_hash = uploaded_hashes[chosen_idx]

    # Duplicate submission prevention: check if user has already published this loaf
    session = get_boto3_session()
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)

    existing_entry_id = None
    try:
        dedup_res = table.get_item(Key={"pk": f"USER#{user_id}", "sk": f"SUBMISSION#{primary_image_hash}"})
        if dedup_res and "Item" in dedup_res:
            existing_entry_id = dedup_res["Item"].get("entry_id")
    except Exception as e:
        logger.warning(f"Error checking submission dedup point lookup: {e}")

    if not existing_entry_id:
        try:
            u_res = table.query(
                IndexName="UserIndex",
                KeyConditionExpression=Key("user_id").eq(user_id)
            )
            for it in u_res.get("Items", []):
                it_hash = it.get("primary_image_hash")
                it_hashes = it.get("image_hashes", [])
                it_salt = it.get("token_salt")
                if (it_hash and it_hash == primary_image_hash) or \
                   (it_hashes and any(h in it_hashes for h in uploaded_hashes)) or \
                   (it_salt and score_data.get("salt") and it_salt == score_data.get("salt")):
                    existing_entry_id = it.get("entry_id")
                    break
        except Exception as e:
            logger.warning(f"Error checking UserIndex for duplicate submission: {e}")

    if existing_entry_id:
        logger.info("Duplicate submission prevented user=%s existing_entry=%s", safe_identifier(user_id), existing_entry_id)
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "already_submitted": True,
                "entry_id": existing_entry_id,
                "cat_name": validated_cat_name,
                "score": round(float(score_data.get("overall_score", 0)), 2),
                "detail": f"This cat loaf has already been published to the leaderboard! (Entry #{existing_entry_id})",
                "message": f"This cat loaf has already been published to the leaderboard! (Entry #{existing_entry_id})"
            }
        )

    entry_id = uuid.uuid4().hex[:12]
    s3_client = session.client("s3")

    # 1. Upload primary hero thumbnail (WebP, under 40 KB)
    primary_content, _ = validated_images[chosen_idx]
    primary_thumb_bytes = create_leaderboard_thumbnail(primary_content)
    thumb_key = f"thumbnails/{entry_id}.webp"
    try:
        s3_client.put_object(
            Bucket=S3_BUCKET_NAME,
            Key=thumb_key,
            Body=primary_thumb_bytes,
            ContentType="image/webp",
            CacheControl="public, max-age=31536000, immutable"
        )
    except Exception as e:
        logger.error(f"S3 primary thumbnail upload error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save cat loaf photo to cloud storage.")

    thumbnail_url = f"https://{S3_BUCKET_NAME}.s3.amazonaws.com/{thumb_key}"

    # 2. Upload all individual angle photos (reusing primary thumbnail bytes for chosen_idx)
    angles = []
    for idx, (img_content, _) in enumerate(validated_images):
        angle_key = f"thumbnails/{entry_id}_angle_{idx}.webp"
        angle_bytes = primary_thumb_bytes if idx == chosen_idx else create_leaderboard_thumbnail(img_content)
        try:
            s3_client.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=angle_key,
                Body=angle_bytes,
                ContentType="image/webp",
                CacheControl="public, max-age=31536000, immutable"
            )
            angle_url = f"https://{S3_BUCKET_NAME}.s3.amazonaws.com/{angle_key}"
        except Exception as e:
            logger.warning(f"S3 angle upload error for {angle_key}: {e}")
            angle_url = thumbnail_url
        angles.append({
            "label": labels[idx],
            "url": angle_url
        })

    photo_urls = [a["url"] for a in angles]

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    month_str = now.strftime("%Y-%m")
    week_str = now.strftime("%Y-W%W")

    score = round(float(score_data.get("overall_score", 0)), 2)
    sk = f"SCORE#{score:06.2f}#{entry_id}"

    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)

    raw_drag = score_data.get("drag_coefficient")
    try:
        drag_coeff_val = Decimal(str(round(float(raw_drag if raw_drag is not None else 0.15), 3)))
    except Exception:
        drag_coeff_val = Decimal("0.15")

    item_all = {
        "pk": "PERIOD#ALL",
        "sk": sk,
        "entry_id": entry_id,
        "user_id": user_id,
        "user_email": user_claims.get("email", ""),
        "display_name": validated_display_name,
        "cat_name": validated_cat_name,
        "overall_score": Decimal(str(f"{score:.2f}")),
        "grade_letter": score_data.get("grade_letter", ""),
        "loaf_rank": score_data.get("loaf_rank", ""),
        "bread_classification": score_data.get("bread_classification", ""),
        "thumbnail_url": thumbnail_url,
        "angles": angles,
        "photo_urls": photo_urls,
        "angle_notes": score_data.get("angle_notes", {}),
        "created_at": now_iso,
        "periods": ["ALL", month_str, week_str],
        "report_count": 0,
        "is_hidden": False,
        "summary_critique": score_data.get("summary_critique", ""),
        "paw_tuck": score_data.get("paw_tuck", {}),
        "tail_tuck": score_data.get("tail_tuck", {}),
        "elbow_compactness": score_data.get("elbow_compactness", {}),
        "crust_symmetry": score_data.get("crust_symmetry", {}),
        "drag_coefficient": drag_coeff_val,
        "badges": score_data.get("badges", []),
        "fun_tips_for_cat": score_data.get("fun_tips_for_cat", []),
        "oar_detected": bool(score_data.get("oar_detected", False)),
        "face_loaf": bool(score_data.get("face_loaf", False)),
        "multi_angle_bonus": Decimal(str(round(float(score_data.get("multi_angle_bonus", 0)), 2))),
        "primary_image_hash": primary_image_hash,
        "image_hashes": uploaded_hashes,
        "token_salt": score_data.get("salt", "")
    }

    item_all = floats_to_decimals(item_all)

    item_month = dict(item_all)
    item_month["pk"] = f"PERIOD#{month_str}"
    item_month.pop("user_id", None)

    item_week = dict(item_all)
    item_week["pk"] = f"PERIOD#{week_str}"
    item_week.pop("user_id", None)

    item_entry = dict(item_all)
    item_entry["pk"] = f"ENTRY#{entry_id}"
    item_entry["sk"] = "METADATA"

    dedup_item = {
        "pk": f"USER#{user_id}",
        "sk": f"SUBMISSION#{primary_image_hash}",
        "entry_id": entry_id,
        "cat_name": validated_cat_name,
        "overall_score": Decimal(str(f"{score:.2f}")),
        "created_at": now_iso
    }

    try:
        table.put_item(Item=item_all)
        table.put_item(Item=item_month)
        table.put_item(Item=item_week)
        table.put_item(Item=item_entry)
        table.put_item(Item=dedup_item)
    except Exception as e:
        logger.error(f"DynamoDB write error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to save leaderboard record.")

    clear_leaderboard_cache()
    return {
        "success": True,
        "entry_id": entry_id,
        "score": score,
        "thumbnail_url": thumbnail_url,
        "angles": angles,
        "cat_name": validated_cat_name,
        "display_name": validated_display_name,
        "message": f"Successfully added {validated_cat_name} to the Loafed Leaderboard!"
    }


@app.get("/api/leaderboard")
async def get_leaderboard(response: Response, period: str = "all", limit: int = 50):
    """Retrieves leaderboard rankings sorted by overall score descending."""
    canonical_period = period if period in ("month", "week") else "all"
    limit = min(max(1, limit), 100)
    response.headers["Cache-Control"] = "public, max-age=15, stale-while-revalidate=30"
    cache_key = f"{canonical_period}:{limit}"
    now_mono = time.monotonic()
    cached = LEADERBOARD_CACHE.get(cache_key)
    if cached and now_mono - cached["cached_at"] < LEADERBOARD_CACHE_TTL_SECONDS:
        logger.debug("Leaderboard cache hit period=%s limit=%d", canonical_period, limit)
        return cached["payload"]

    now = datetime.now(timezone.utc)

    if canonical_period == "month":
        pk = f"PERIOD#{now.strftime('%Y-%m')}"
    elif canonical_period == "week":
        pk = f"PERIOD#{now.strftime('%Y-W%W')}"
    else:
        pk = "PERIOD#ALL"

    session = get_boto3_session()
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)

    entries = []
    try:
        last_evaluated_key = None
        pages = 0
        while len(entries) < limit and pages < MAX_LEADERBOARD_QUERY_PAGES:
            query_kwargs = {
                "KeyConditionExpression": Key("pk").eq(pk),
                "FilterExpression": Attr("is_hidden").ne(True),
                "ScanIndexForward": False,
                "Limit": limit,
                "ProjectionExpression": "#entry_id, cat_name, display_name, overall_score, grade_letter, loaf_rank, bread_classification, thumbnail_url, created_at, is_hidden, report_count",
                "ExpressionAttributeNames": {"#entry_id": "entry_id"},
            }
            if last_evaluated_key:
                query_kwargs["ExclusiveStartKey"] = last_evaluated_key
            ddb_resp = table.query(**query_kwargs)
            pages += 1
            for it in ddb_resp.get("Items", []):
                if it.get("is_hidden") is True or int(it.get("report_count", 0)) >= 3:
                    continue
                entries.append({
                    "rank": len(entries) + 1,
                    "entry_id": it.get("entry_id", ""),
                    "cat_name": it.get("cat_name", "Anonymous Loaf"),
                    "display_name": it.get("display_name", "Anonymous Baker"),
                    "overall_score": round(float(it.get("overall_score", 0)), 2),
                    "grade_letter": it.get("grade_letter", ""),
                    "loaf_rank": it.get("loaf_rank", ""),
                    "bread_classification": it.get("bread_classification", ""),
                    "thumbnail_url": it.get("thumbnail_url", ""),
                    "created_at": it.get("created_at", "")
                })
                if len(entries) >= limit:
                    break
            last_evaluated_key = ddb_resp.get("LastEvaluatedKey")
            if not last_evaluated_key:
                break
    except Exception as e:
        logger.error(f"DynamoDB query error: {e}", exc_info=True)

    payload = {
        "period": canonical_period,
        "count": len(entries),
        "entries": entries
    }
    if len(LEADERBOARD_CACHE) >= LEADERBOARD_CACHE_MAX_ENTRIES:
        expired_keys = [
            k for k, v in LEADERBOARD_CACHE.items()
            if now_mono - v["cached_at"] >= LEADERBOARD_CACHE_TTL_SECONDS
        ]
        for k in expired_keys:
            LEADERBOARD_CACHE.pop(k, None)
        while len(LEADERBOARD_CACHE) >= LEADERBOARD_CACHE_MAX_ENTRIES:
            oldest_key = min(LEADERBOARD_CACHE, key=lambda k: LEADERBOARD_CACHE[k]["cached_at"])
            LEADERBOARD_CACHE.pop(oldest_key, None)
    LEADERBOARD_CACHE[cache_key] = {"cached_at": now_mono, "payload": payload}
    logger.debug("Leaderboard query completed period=%s limit=%d returned=%d", canonical_period, limit, len(entries))
    return payload


@app.get("/api/loaf/{entry_id}")
async def get_loaf_details(entry_id: str):
    """Retrieves full audit scorecard and observation critique for a specific cat loaf."""
    entry_id = entry_id.strip()
    if not entry_id or not re.match(r'^[a-zA-Z0-9_\-]+$', entry_id):
        raise HTTPException(status_code=400, detail="Invalid loaf identifier.")

    item = None
    if entry_id in ("hof_buttercup", "hof_chonks", "hof_chonks_79", "hof_chonks_68", "hof_flash"):
        preset_map = {
            "hof_flash": (PRESET_FLASH, "/static/samples/flash_92_thumb.webp", "Flash", "Caleb Reder"),
            "hof_chonks": (PRESET_CHONKS_79, "/static/samples/chonks_79_thumb.webp", "Chonks", "Caleb Reder"),
            "hof_chonks_79": (PRESET_CHONKS_79, "/static/samples/chonks_79_thumb.webp", "Chonks", "Caleb Reder"),
            "hof_chonks_68": (PRESET_CHONKS_68, "/static/samples/chonks_68_thumb.webp", "Chonks", "Caleb Reder"),
            "hof_buttercup": (PRESET_FLASH, "/static/samples/flash_92_thumb.webp", "Flash", "Caleb Reder")
        }
        p_data, p_thumb, p_cat, p_baker = preset_map[entry_id]
        item = {
            "entry_id": entry_id,
            "cat_name": p_cat,
            "display_name": p_baker,
            "overall_score": round(float(p_data["overall_score"]), 2),
            "grade_letter": p_data["grade_letter"],
            "loaf_rank": p_data["loaf_rank"],
            "bread_classification": p_data["bread_classification"],
            "summary_critique": p_data["summary_critique"],
            "thumbnail_url": p_thumb,
            "created_at": "2026-10-01T00:00:00Z"
        }
    else:
        try:
            session = get_boto3_session()
            ddb = session.resource("dynamodb")
            table = ddb.Table(DYNAMODB_TABLE_NAME)

            # 1. Direct O(1) key lookup
            try:
                res = table.get_item(Key={"pk": f"ENTRY#{entry_id}", "sk": "METADATA"})
                item = res.get("Item")
            except Exception as e:
                logger.warning(f"DynamoDB get_item error for ENTRY#{entry_id}: {e}")

            # 2. Bounded query fallback on PERIOD#ALL (never full table.scan)
            if not item:
                try:
                    res = table.query(
                        KeyConditionExpression=Key("pk").eq("PERIOD#ALL"),
                        FilterExpression=Attr("entry_id").eq(entry_id),
                        Limit=100
                    )
                    items = res.get("Items", [])
                    if items:
                        item = items[0]
                except Exception as e:
                    logger.warning(f"DynamoDB query fallback error for {entry_id}: {e}")
        except Exception as e:
            logger.warning(f"DynamoDB connection error for {entry_id}: {e}")

    if not item or item.get("is_hidden") is True or int(item.get("report_count", 0)) >= 3:
        raise HTTPException(status_code=404, detail="Cat loaf not found or has been removed.")

    # Match benchmark presets if applicable
    preset_data = {}
    if entry_id == "hof_flash":
        preset_data = PRESET_FLASH
    elif entry_id in ("hof_chonks", "hof_chonks_79"):
        preset_data = PRESET_CHONKS_79
    elif entry_id == "hof_chonks_68":
        preset_data = PRESET_CHONKS_68
    elif entry_id == "hof_buttercup":
        preset_data = PRESET_FLASH

    overall_score = round(float(item.get("overall_score", 0)), 2)
    cat_name = item.get("cat_name") or preset_data.get("cat_name", "Anonymous Loaf")
    display_name = item.get("display_name", "Anonymous Baker")
    grade_letter = item.get("grade_letter") or preset_data.get("grade_letter", "B")
    loaf_rank = item.get("loaf_rank") or preset_data.get("loaf_rank", "Certified Artisan Loaf")
    bread_class = item.get("bread_classification") or preset_data.get("bread_classification", "Golden Brioche")
    thumb = item.get("thumbnail_url", "")
    created_at = item.get("created_at", "")

    summary_critique = item.get("summary_critique") or preset_data.get("summary_critique")
    if not summary_critique:
        summary_critique = f"{cat_name} demonstrates authentic domestic feline bakery curvature with commendable perimeter compacting and a distinguished {bread_class} rise."

    paw_tuck = decimals_to_floats(item.get("paw_tuck") or preset_data.get("paw_tuck"))
    if not paw_tuck:
        pt_score = round(min(25.0, max(15.0, overall_score / 4.0)), 2)
        paw_tuck = {
            "score": pt_score,
            "status": "Commendable Paw Concealment",
            "critique": "Undercarriage perimeter is firmly tucked with minimal paw flaring.",
            "observations": ["Paws withdrawn beneath chest silhouette", "Solid base perimeter"]
        }
    elif isinstance(paw_tuck, dict) and "score" in paw_tuck and paw_tuck["score"] is not None:
        paw_tuck["score"] = round(float(paw_tuck["score"]), 2)

    tail_tuck = decimals_to_floats(item.get("tail_tuck") or preset_data.get("tail_tuck"))
    if not tail_tuck:
        tt_score = round(min(25.0, max(15.0, (overall_score + 2.0) / 4.0)), 2)
        tail_tuck = {
            "score": tt_score,
            "status": "Flush Flank Contour",
            "critique": "Tail wraps cleanly along flank line minimizing aerodynamic drag.",
            "observations": ["Tail follows natural lateral curvature", "Flush haunch tuck"]
        }
    elif isinstance(tail_tuck, dict) and "score" in tail_tuck and tail_tuck["score"] is not None:
        tail_tuck["score"] = round(float(tail_tuck["score"]), 2)

    elbow_compactness = decimals_to_floats(item.get("elbow_compactness") or preset_data.get("elbow_compactness"))
    if not elbow_compactness:
        ec_score = round(min(25.0, max(15.0, (overall_score - 1.0) / 4.0)), 2)
        elbow_compactness = {
            "score": ec_score,
            "status": "Compact Dough Form",
            "critique": "Elbow joints are compressed inwards to form a tight, aerodynamic loaf silhouette.",
            "observations": ["Zero significant wing protrusion", "Stable dough density"]
        }
    elif isinstance(elbow_compactness, dict) and "score" in elbow_compactness and elbow_compactness["score"] is not None:
        elbow_compactness["score"] = round(float(elbow_compactness["score"]), 2)

    crust_symmetry = decimals_to_floats(item.get("crust_symmetry") or preset_data.get("crust_symmetry"))
    if not crust_symmetry:
        cs_score = round(min(25.0, max(10.0, overall_score - (paw_tuck.get('score', 20.0) + tail_tuck.get('score', 20.0) + elbow_compactness.get('score', 20.0)))), 2)
        crust_symmetry = {
            "score": cs_score,
            "status": "Balanced Crust Toastiness",
            "critique": "Coat toastiness is uniform across dorsal spine with pleasing bilateral symmetry.",
            "observations": ["Bilateral spinal alignment", "Even coat toast distribution"]
        }
    elif isinstance(crust_symmetry, dict) and "score" in crust_symmetry and crust_symmetry["score"] is not None:
        crust_symmetry["score"] = round(float(crust_symmetry["score"]), 2)

    drag_coeff = item.get("drag_coefficient")
    if drag_coeff is None:
        drag_coeff = preset_data.get("drag_coefficient", 0.12)
    else:
        try:
            drag_coeff = float(drag_coeff)
        except Exception:
            drag_coeff = 0.12

    badges = item.get("badges") or preset_data.get("badges") or [
        "Certified Feline Loaf",
        "Official Bureau Audit",
        f"{bread_class} Silhouette"
    ]

    tips = item.get("fun_tips_for_cat") or preset_data.get("fun_tips_for_cat") or [
        "Maintain optimal hydration for crust sheen.",
        "Practice daily dough rising on warm surfaces."
    ]

    angles = item.get("angles")
    if not angles:
        if item.get("photo_urls"):
            angles = [{"label": f"Perspective {i+1}", "url": u} for i, u in enumerate(item.get("photo_urls"))]
        elif preset_data.get("angles"):
            angles = preset_data.get("angles")
        elif thumb:
            angles = [{"label": "Front/Side Portrait", "url": thumb}]
        else:
            angles = []

    photo_urls = item.get("photo_urls") or [a["url"] for a in angles]

    return {
        "entry_id": entry_id,
        "cat_name": cat_name,
        "display_name": display_name,
        "overall_score": overall_score,
        "grade_letter": grade_letter,
        "loaf_rank": loaf_rank,
        "bread_classification": bread_class,
        "thumbnail_url": thumb,
        "angles": angles,
        "photo_urls": photo_urls,
        "angle_notes": item.get("angle_notes") or preset_data.get("angle_notes", {}),
        "created_at": created_at,
        "summary_critique": summary_critique,
        "paw_tuck": paw_tuck,
        "tail_tuck": tail_tuck,
        "elbow_compactness": elbow_compactness,
        "crust_symmetry": crust_symmetry,
        "drag_coefficient": drag_coeff,
        "badges": badges,
        "fun_tips_for_cat": tips,
        "oar_detected": bool(item.get("oar_detected", preset_data.get("oar_detected", False))),
        "face_loaf": bool(item.get("face_loaf", preset_data.get("face_loaf", False))),
        "multi_angle_bonus": round(float(item.get("multi_angle_bonus", preset_data.get("multi_angle_bonus", 0))), 2)
    }


class LeaderboardReportRequest(BaseModel):
    entry_id: str = Field(..., min_length=1, max_length=64)
    score: Optional[float] = None
    reason: Optional[str] = Field(None, max_length=120)


def _ddb_attribute_map(values: dict) -> dict:
    """Serialize native Python values for DynamoDB's low-level transaction API."""
    from boto3.dynamodb.types import TypeSerializer

    serializer = TypeSerializer()
    return {key: serializer.serialize(value) for key, value in values.items()}


def _report_transaction_items(entry_id: str, score_key: str, periods: list, reporter_key: str) -> list:
    marker_pk = f"REPORT#{entry_id}"
    marker = {
        "Put": {
            "TableName": DYNAMODB_TABLE_NAME,
            "Item": _ddb_attribute_map({
                "pk": marker_pk,
                "sk": f"REPORTER#{reporter_key}",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": int(time.time()) + 365 * 24 * 60 * 60,
            }),
            "ConditionExpression": "attribute_not_exists(pk)",
        }
    }
    record_keys = [("PERIOD#ALL", score_key)]
    record_keys.extend(
        (f"PERIOD#{period}", score_key)
        for period in periods
        if period and period != "ALL"
    )
    record_keys.append((f"ENTRY#{entry_id}", "METADATA"))

    unique_keys = list(dict.fromkeys(record_keys))
    if len(unique_keys) + 1 > 100:
        raise ValueError("Too many leaderboard period records to report atomically")

    updates = []
    for pk, sk in unique_keys:
        updates.append({
            "Update": {
                "TableName": DYNAMODB_TABLE_NAME,
                "Key": _ddb_attribute_map({"pk": pk, "sk": sk}),
                "UpdateExpression": "SET #reports = if_not_exists(#reports, :zero) + :one",
                "ConditionExpression": "attribute_exists(#pk)",
                "ExpressionAttributeNames": {"#reports": "report_count", "#pk": "pk"},
                "ExpressionAttributeValues": _ddb_attribute_map({":zero": 0, ":one": 1}),
            }
        })
    return [marker, *updates]


@app.post("/api/leaderboard/report")
async def report_leaderboard_entry(
    request: Request,
    req: LeaderboardReportRequest,
    authorization: Optional[str] = Header(None)
):
    """Allows users to report an inappropriate or non-cat submission.
    Automatically hides entries that receive 3 or more community reports."""
    entry_id = req.entry_id.strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", entry_id):
        raise HTTPException(status_code=400, detail="Entry ID is invalid.")

    client_ip = get_client_ip(request)
    claims = verify_cognito_token(authorization)
    reporter_source = f"user:{claims['sub']}"
    report_secret = require_configured_secret(SIGNATURE_SECRET, "SIGNATURE_SECRET")
    reporter_key = hmac.new(report_secret.encode("utf-8"), reporter_source.encode("utf-8"), hashlib.sha256).hexdigest()
    session = get_boto3_session()
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)

    matching_item = None
    try:
        resp = table.get_item(Key={"pk": f"ENTRY#{entry_id}", "sk": "METADATA"})
        matching_item = resp.get("Item")

        if not matching_item and req.score is not None:
            sk = f"SCORE#{req.score:06.2f}#{entry_id}"
            resp = table.get_item(Key={"pk": "PERIOD#ALL", "sk": sk})
            matching_item = resp.get("Item")
            if not matching_item:
                sk_legacy = f"SCORE#{int(req.score):03d}#{entry_id}"
                resp = table.get_item(Key={"pk": "PERIOD#ALL", "sk": sk_legacy})
                matching_item = resp.get("Item")

        if not matching_item:
            resp = table.query(
                KeyConditionExpression=Key("pk").eq("PERIOD#ALL"),
                FilterExpression=Attr("entry_id").eq(entry_id)
            )
            items = resp.get("Items", [])
            if items:
                matching_item = items[0]
    except Exception as err:
        logger.error("Report entry lookup failed entry_id=%s error_type=%s", entry_id, type(err).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="We could not find the submission to report right now. Please try again shortly.")

    if not matching_item:
        raise HTTPException(status_code=404, detail="Leaderboard entry not found.")

    score = round(float(matching_item.get("overall_score", 0)), 2)
    sk = matching_item.get("sk") if matching_item.get("sk", "").startswith("SCORE#") else f"SCORE#{score:06.2f}#{entry_id}"
    periods = matching_item.get("periods") or ["ALL"]
    if not isinstance(periods, list):
        periods = ["ALL"]

    try:
        table.meta.client.transact_write_items(
            TransactItems=_report_transaction_items(entry_id, sk, periods, reporter_key)
        )
    except ClientError as err:
        error_code = err.response.get("Error", {}).get("Code")
        if error_code == "TransactionCanceledException":
            try:
                marker = table.get_item(
                    Key={"pk": f"REPORT#{entry_id}", "sk": f"REPORTER#{reporter_key}"},
                    ConsistentRead=True,
                ).get("Item")
                if marker:
                    current = table.get_item(
                        Key={"pk": "PERIOD#ALL", "sk": sk}, ConsistentRead=True
                    ).get("Item") or matching_item
                    current_reports = int(current.get("report_count", matching_item.get("report_count", 0)))
                    should_hide = current_reports >= 3 or current.get("is_hidden") is True
                    return {
                        "success": True,
                        "entry_id": entry_id,
                        "report_count": current_reports,
                        "is_hidden": should_hide,
                        "already_reported": True,
                        "message": "You have already reported this submission. No additional report was added.",
                    }
            except Exception as read_err:
                logger.error("Could not verify whether report was already recorded entry_id=%s error_type=%s", entry_id, type(read_err).__name__, exc_info=True)
                raise HTTPException(status_code=503, detail="We could not confirm the report status. Please retry shortly.")
        logger.error("Atomic report transaction failed entry_id=%s client=%s error_code=%s", entry_id, safe_identifier(client_ip), error_code, exc_info=True)
        raise HTTPException(status_code=503, detail="Your report could not be recorded right now. Please try again shortly.")
    except Exception as err:
        logger.error("Atomic report transaction unavailable entry_id=%s client=%s error_type=%s", entry_id, safe_identifier(client_ip), type(err).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="Your report could not be recorded right now. Please try again shortly.")

    # The transaction commits the unique reporter marker and increments all
    # leaderboard copies together. A strong read obtains the authoritative
    # count; if that read has a transient problem, the committed report remains
    # successful and the local prior count is used for this response only.
    current_reports = int(matching_item.get("report_count", 0)) + 1
    try:
        current = table.get_item(Key={"pk": "PERIOD#ALL", "sk": sk}, ConsistentRead=True).get("Item")
        if current:
            current_reports = int(current.get("report_count", current_reports))
    except Exception as err:
        logger.warning("Report committed but count refresh failed entry_id=%s error_type=%s", entry_id, type(err).__name__, exc_info=True)

    should_hide = current_reports >= 3
    if should_hide:
        # The count threshold is already enforced by reads. Keep the explicit
        # moderation flag in sync as a best-effort convenience for operators.
        for pk, record_sk in [("PERIOD#ALL", sk), *[(f"PERIOD#{period}", sk) for period in periods if period and period != "ALL"], (f"ENTRY#{entry_id}", "METADATA")]:
            try:
                table.update_item(
                    Key={"pk": pk, "sk": record_sk},
                    UpdateExpression="SET is_hidden = :hidden",
                    ExpressionAttributeValues={":hidden": True},
                )
            except Exception as err:
                logger.warning("Report threshold reached but hidden flag update failed entry_id=%s period_key=%s error_type=%s", entry_id, safe_identifier(pk), type(err).__name__, exc_info=True)

    clear_leaderboard_cache()
    logger.info("Leaderboard entry reported entry_id=%s client=%s report_count=%d hidden=%s", entry_id, safe_identifier(client_ip), current_reports, should_hide)
    return {
        "success": True,
        "entry_id": entry_id,
        "report_count": current_reports,
        "is_hidden": should_hide,
        "already_reported": False,
        "message": "Thank you for reporting. Our moderation system has recorded your report."
    }


class AdminRemoveRequest(BaseModel):
    entry_id: str
    admin_key: str
    score: Optional[float] = None


@app.post("/api/admin/leaderboard/remove")
async def admin_remove_entry(req: AdminRemoveRequest):
    """Admin endpoint to forcefully purge an offensive submission from DynamoDB and S3."""
    expected_secret = require_configured_secret(ADMIN_SECRET, "ADMIN_SECRET")
    if not req.admin_key or not hmac.compare_digest(req.admin_key, expected_secret):
        raise HTTPException(status_code=403, detail="Unauthorized admin access.")

    entry_id = req.entry_id.strip()
    session = get_boto3_session()
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)
    s3_client = session.client("s3")

    matching_item = None
    try:
        metadata_response = table.get_item(Key={"pk": f"ENTRY#{entry_id}", "sk": "METADATA"})
        matching_item = metadata_response.get("Item")
    except Exception as e:
        logger.warning("Admin lookup record read failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)

    if req.score is not None:
        if not matching_item:
            sk = f"SCORE#{req.score:06.2f}#{entry_id}"
            resp = table.get_item(Key={"pk": "PERIOD#ALL", "sk": sk})
            matching_item = resp.get("Item")
            if not matching_item:
                sk_legacy = f"SCORE#{int(req.score):03d}#{entry_id}"
                resp = table.get_item(Key={"pk": "PERIOD#ALL", "sk": sk_legacy})
                matching_item = resp.get("Item")

    if not matching_item:
        resp = table.query(
            KeyConditionExpression=Key("pk").eq("PERIOD#ALL"),
            FilterExpression=Attr("entry_id").eq(entry_id)
        )
        items = resp.get("Items", [])
        if items:
            matching_item = items[0]

    if not matching_item:
        raise HTTPException(status_code=404, detail="Entry not found in DynamoDB.")

    score = round(float(matching_item.get("overall_score", 0)), 2)
    sk = matching_item.get("sk") if matching_item.get("sk", "").startswith("SCORE#") else f"SCORE#{score:06.2f}#{entry_id}"
    sk_legacy = f"SCORE#{int(score):03d}#{entry_id}"
    periods = matching_item.get("periods", ["ALL"])

    cleanup_failures = 0
    try:
        # Keep the DynamoDB lookup intact if object deletion fails, so a retry
        # can still find and finish cleaning up this entry.
        delete_entry_media(s3_client, entry_id)
    except Exception as e:
        logger.error("Admin delete media failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The entry photos could not be removed. Please retry or contact the site administrator.")

    for p in (period for period in periods if period != "ALL"):
        pk = "PERIOD#ALL" if p == "ALL" else f"PERIOD#{p}"
        try:
            table.delete_item(Key={"pk": pk, "sk": sk})
            if sk_legacy != sk:
                try:
                    table.delete_item(Key={"pk": pk, "sk": sk_legacy})
                except Exception:
                    pass
        except Exception as e:
            cleanup_failures += 1
            logger.error("Admin delete item failed entry_id=%s period=%s error_type=%s", entry_id, p, type(e).__name__, exc_info=True)

    if cleanup_failures:
        clear_leaderboard_cache()
        raise HTTPException(status_code=503, detail="The entry could not be fully removed. Please retry or contact the site administrator.")

    primary_hash = matching_item.get("primary_image_hash")
    user_id = matching_item.get("user_id")
    if primary_hash and user_id:
        try:
            table.delete_item(Key={"pk": f"USER#{user_id}", "sk": f"SUBMISSION#{primary_hash}"})
        except Exception as e:
            logger.error("Admin delete deduplication record failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)
            clear_leaderboard_cache()
            raise HTTPException(status_code=503, detail="The entry could not be fully removed. Please retry or contact the site administrator.")

    # Keep the ALL-period and metadata records available as retry anchors until
    # all other cleanup has succeeded; remove metadata last for UserIndex access.
    try:
        table.delete_item(Key={"pk": "PERIOD#ALL", "sk": sk})
        if sk_legacy != sk:
            try:
                table.delete_item(Key={"pk": "PERIOD#ALL", "sk": sk_legacy})
            except Exception:
                pass
    except Exception as e:
        logger.error("Admin delete all-time item failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)
        clear_leaderboard_cache()
        raise HTTPException(status_code=503, detail="The entry could not be fully removed. Please retry or contact the site administrator.")

    try:
        table.delete_item(Key={"pk": f"ENTRY#{entry_id}", "sk": "METADATA"})
    except Exception as e:
        logger.error("Admin delete lookup failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)
        clear_leaderboard_cache()
        raise HTTPException(status_code=503, detail="The entry could not be fully removed. Please retry or contact the site administrator.")

    clear_leaderboard_cache()
    logger.info("Admin successfully purged leaderboard entry entry_id=%s", entry_id)
    return {"success": True, "purged_id": entry_id, "message": "Entry purged from leaderboard and S3."}


@app.get("/api/leaderboard/my-entries")
async def get_my_entries(authorization: Optional[str] = Header(None)):
    """Retrieves all leaderboard submissions created by the authenticated user."""
    user_claims = verify_cognito_token(authorization)
    user_id = user_claims.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="User identification missing.")

    session = get_boto3_session()
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)

    try:
        items = query_user_entries(table, user_id)
    except Exception as e:
        logger.error("DynamoDB UserIndex query failed user=%s error_type=%s", safe_identifier(user_id), type(e).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="Your submissions could not be loaded right now. Please try again shortly.")

    entries = []
    for it in items:
        entries.append({
            "entry_id": it.get("entry_id", ""),
            "cat_name": it.get("cat_name", "Anonymous Loaf"),
            "display_name": it.get("display_name", ""),
            "overall_score": round(float(it.get("overall_score", 0)), 2),
            "grade_letter": it.get("grade_letter", ""),
            "loaf_rank": it.get("loaf_rank", ""),
            "bread_classification": it.get("bread_classification", ""),
            "thumbnail_url": it.get("thumbnail_url", ""),
            "created_at": it.get("created_at", "")
        })
    return {"entries": entries, "count": len(entries)}


@app.delete("/api/leaderboard/entry/{entry_id}")
async def delete_leaderboard_entry(entry_id: str, authorization: Optional[str] = Header(None)):
    """Deletes an individual loaf submission owned by the authenticated user."""
    user_claims = verify_cognito_token(authorization)
    user_id = user_claims.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="User identification missing.")

    session = get_boto3_session()
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)
    s3_client = session.client("s3")

    try:
        user_entries = query_user_entries(table, user_id)
    except Exception as e:
        logger.error("Could not list entries for deletion user=%s error_type=%s", safe_identifier(user_id), type(e).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="Your submission could not be removed right now. Please try again shortly.")

    matching_item = next((it for it in user_entries if it.get("entry_id") == entry_id), None)
    if not matching_item:
        raise HTTPException(status_code=404, detail="Entry not found or you are not authorized to delete it.")

    score = round(float(matching_item.get("overall_score", 0)), 2)
    sk = matching_item.get("sk") if matching_item.get("sk", "").startswith("SCORE#") else f"SCORE#{score:06.2f}#{entry_id}"
    sk_legacy = f"SCORE#{int(score):03d}#{entry_id}"
    periods = matching_item.get("periods", ["ALL"])

    cleanup_failures = 0
    try:
        # Do not remove the ownership/index records until S3 cleanup succeeds;
        # those records are needed to retry a partial deletion.
        delete_entry_media(s3_client, entry_id)
    except Exception as e:
        logger.error("Submission media deletion failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The submission photos could not be removed. Please retry shortly.")

    for p in (period for period in periods if period != "ALL"):
        pk = "PERIOD#ALL" if p == "ALL" else f"PERIOD#{p}"
        try:
            table.delete_item(Key={"pk": pk, "sk": sk})
            if sk_legacy != sk:
                try:
                    table.delete_item(Key={"pk": pk, "sk": sk_legacy})
                except Exception:
                    pass
        except Exception as e:
            cleanup_failures += 1
            logger.error("Submission record deletion failed entry_id=%s period=%s error_type=%s", entry_id, p, type(e).__name__, exc_info=True)

    # Remove submission dedup record if present
    primary_hash = matching_item.get("primary_image_hash")
    if primary_hash:
        try:
            table.delete_item(Key={"pk": f"USER#{user_id}", "sk": f"SUBMISSION#{primary_hash}"})
        except Exception as e:
            cleanup_failures += 1
            logger.error("Submission deduplication record deletion failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)

    if cleanup_failures:
        clear_leaderboard_cache()
        raise HTTPException(status_code=503, detail="The submission could not be fully removed. Please retry or contact support.")

    # Preserve a UserIndex lookup record until every other DDB deletion has
    # succeeded, so an interrupted request can be retried by the owner.
    try:
        table.delete_item(Key={"pk": "PERIOD#ALL", "sk": sk})
        if sk_legacy != sk:
            try:
                table.delete_item(Key={"pk": "PERIOD#ALL", "sk": sk_legacy})
            except Exception:
                pass
    except Exception as e:
        logger.error("Submission all-time record deletion failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)
        clear_leaderboard_cache()
        raise HTTPException(status_code=503, detail="The submission could not be fully removed. Please retry or contact support.")

    try:
        table.delete_item(Key={"pk": f"ENTRY#{entry_id}", "sk": "METADATA"})
    except Exception as e:
        logger.error("Submission lookup deletion failed entry_id=%s error_type=%s", entry_id, type(e).__name__, exc_info=True)
        clear_leaderboard_cache()
        raise HTTPException(status_code=503, detail="The submission could not be fully removed. Please retry or contact support.")

    clear_leaderboard_cache()
    logger.info("Leaderboard submission deleted user=%s entry_id=%s", safe_identifier(user_id), entry_id)
    return {"success": True, "deleted_id": entry_id, "message": "Leaderboard entry removed."}


class UpdateProfileRequest(BaseModel):
    display_name: str


@app.get("/api/user/profile")
async def get_user_profile(authorization: Optional[str] = Header(None)):
    """Returns profile details for the authenticated Baker."""
    user_claims = verify_cognito_token(authorization)
    user_id = user_claims.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="User identification missing.")

    email = user_claims.get("email", "")
    name = user_claims.get("name") or user_claims.get("cognito:username") or (email.split("@")[0] if email else "Baker")

    identities = user_claims.get("identities", [])
    auth_provider = "Email & Password"
    if identities:
        try:
            if isinstance(identities, str):
                identities = json.loads(identities)
            if isinstance(identities, list) and len(identities) > 0:
                provider_name = identities[0].get("providerName", "")
                if "Google" in provider_name:
                    auth_provider = "Google Sign-In"
        except Exception as err:
            logger.warning("Could not parse identity claims while building profile auth_provider user=%s error=%s", safe_identifier(user_id), err)
    elif "google" in str(user_claims.get("cognito:username", "")).lower():
        auth_provider = "Google Sign-In"

    return {
        "user_id": user_id,
        "email": email,
        "display_name": name,
        "auth_provider": auth_provider
    }


@app.patch("/api/user/profile")
async def update_user_profile(
    req: UpdateProfileRequest,
    authorization: Optional[str] = Header(None)
):
    """Updates the Baker display name for the authenticated user in Cognito and DynamoDB."""
    user_claims = verify_cognito_token(authorization)
    user_id = user_claims.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="User identification missing.")

    # Validate and sanitize display name with content safety & profanity filters
    clean_name = validate_name(req.display_name, field_label="Baker display name")

    session = get_boto3_session()
    cognito_client = session.client("cognito-idp")
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)

    username = user_claims.get("cognito:username") or user_claims.get("username") or user_id

    # 1. Update in Cognito User Pool
    try:
        cognito_client.admin_update_user_attributes(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=username,
            UserAttributes=[{"Name": "name", "Value": clean_name}]
        )
    except Exception as e:
        logger.error("Error updating Cognito user attributes user=%s error=%s", safe_identifier(user_id), e, exc_info=True)
        try:
            cognito_client.admin_update_user_attributes(
                UserPoolId=COGNITO_USER_POOL_ID,
                Username=user_id,
                UserAttributes=[{"Name": "name", "Value": clean_name}]
            )
        except Exception as e2:
            logger.error("Failed fallback Cognito update user=%s error=%s", safe_identifier(user_id), e2, exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to update profile name in authentication directory.")

    # 2. Update existing submissions in DynamoDB so all leaderboard loaves reflect the new display name
    try:
        user_entries = query_user_entries(table, user_id)
        for item in user_entries:
            entry_id = item.get("entry_id")
            score = round(float(item.get("overall_score", 0)), 2)
            sk = item.get("sk") if item.get("sk", "").startswith("SCORE#") else f"SCORE#{score:06.2f}#{entry_id}"
            sk_legacy = f"SCORE#{int(score):03d}#{entry_id}"
            periods = item.get("periods", ["ALL"])
            for p in periods:
                pk = "PERIOD#ALL" if p == "ALL" else f"PERIOD#{p}"
                try:
                    table.update_item(
                        Key={"pk": pk, "sk": sk},
                        UpdateExpression="SET display_name = :dn",
                        ExpressionAttributeValues={":dn": clean_name}
                    )
                except Exception as update_err:
                    if sk_legacy != sk:
                        try:
                            table.update_item(
                                Key={"pk": pk, "sk": sk_legacy},
                                UpdateExpression="SET display_name = :dn",
                                ExpressionAttributeValues={":dn": clean_name}
                            )
                        except Exception:
                            logger.warning(f"Error updating display_name on {pk}/{sk}: {update_err}")
                    else:
                        logger.warning(f"Error updating display_name on {pk}/{sk}: {update_err}")
    except Exception as ddb_err:
        logger.warning("Could not batch update display_name on DynamoDB entries user=%s error=%s", safe_identifier(user_id), ddb_err)

    logger.info("User profile display name updated user=%s", safe_identifier(user_id))
    return {
        "success": True,
        "display_name": clean_name,
        "message": f"Baker display name updated to '{clean_name}'."
    }


@app.delete("/api/user/account")
async def delete_user_account(authorization: Optional[str] = Header(None)):
    """Permanently deletes the user account, all submissions, and all stored media."""
    user_claims = verify_cognito_token(authorization)
    user_id = user_claims.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="User identification missing.")

    session = get_boto3_session()
    ddb = session.resource("dynamodb")
    table = ddb.Table(DYNAMODB_TABLE_NAME)
    s3_client = session.client("s3")
    cognito_client = session.client("cognito-idp")

    # Read all pages before deleting anything. If the index cannot be read,
    # do not claim success or delete the authentication account prematurely.
    try:
        items = query_user_entries(table, user_id)
    except Exception as e:
        logger.error("Account deletion could not enumerate submissions user=%s error_type=%s", safe_identifier(user_id), type(e).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="We could not safely list all of your submissions. Your account was not deleted; please try again shortly.")

    cleanup_failures = 0
    for item in items:
        entry_failure_start = cleanup_failures
        entry_id = item.get("entry_id")
        if not entry_id:
            continue
        score = round(float(item.get("overall_score", 0)), 2)
        sk = item.get("sk") if item.get("sk", "").startswith("SCORE#") else f"SCORE#{score:06.2f}#{entry_id}"
        sk_legacy = f"SCORE#{int(score):03d}#{entry_id}"
        periods = item.get("periods", ["ALL"])
        try:
            # Preserve the searchable DynamoDB record if S3 fails so a later
            # account-deletion retry can find and remove this entry's media.
            delete_entry_media(s3_client, entry_id)
        except Exception as e:
            cleanup_failures += 1
            logger.error("Account deletion media failed user=%s entry_id=%s error_type=%s", safe_identifier(user_id), entry_id, type(e).__name__, exc_info=True)
            continue

        for period in (period for period in periods if period != "ALL"):
            pk = "PERIOD#ALL" if period == "ALL" else f"PERIOD#{period}"
            try:
                table.delete_item(Key={"pk": pk, "sk": sk})
                if sk_legacy != sk:
                    try:
                        table.delete_item(Key={"pk": pk, "sk": sk_legacy})
                    except Exception:
                        pass
            except Exception as e:
                cleanup_failures += 1
                logger.error("Account deletion record failed user=%s entry_id=%s period=%s error_type=%s", safe_identifier(user_id), entry_id, period, type(e).__name__, exc_info=True)
        if cleanup_failures > entry_failure_start:
            continue

        primary_hash = item.get("primary_image_hash")
        if primary_hash:
            try:
                table.delete_item(Key={"pk": f"USER#{user_id}", "sk": f"SUBMISSION#{primary_hash}"})
            except Exception as e:
                cleanup_failures += 1
                logger.error("Account deletion dedup record failed user=%s entry_id=%s error_type=%s", safe_identifier(user_id), entry_id, type(e).__name__, exc_info=True)

        if cleanup_failures > entry_failure_start:
            continue

        try:
            table.delete_item(Key={"pk": "PERIOD#ALL", "sk": sk})
            if sk_legacy != sk:
                try:
                    table.delete_item(Key={"pk": "PERIOD#ALL", "sk": sk_legacy})
                except Exception:
                    pass
        except Exception as e:
            cleanup_failures += 1
            logger.error("Account deletion all-time record failed user=%s entry_id=%s error_type=%s", safe_identifier(user_id), entry_id, type(e).__name__, exc_info=True)
            continue

        # This record includes user_id in the UserIndex and is deliberately
        # deleted last, after it has served as a retry anchor.
        try:
            table.delete_item(Key={"pk": f"ENTRY#{entry_id}", "sk": "METADATA"})
        except Exception as e:
            cleanup_failures += 1
            logger.error("Account deletion lookup failed user=%s entry_id=%s error_type=%s", safe_identifier(user_id), entry_id, type(e).__name__, exc_info=True)
    clear_leaderboard_cache()
    if cleanup_failures:
        logger.error("Account deletion stopped before Cognito removal user=%s failed_operations=%d", safe_identifier(user_id), cleanup_failures)
        raise HTTPException(status_code=503, detail="Some submissions or photos could not be removed, so your account was not deleted. Please retry or contact support.")

    # Delete Cognito user
    username = user_claims.get("cognito:username") or user_claims.get("username") or user_id
    try:
        cognito_client.admin_delete_user(
            UserPoolId=COGNITO_USER_POOL_ID,
            Username=username
        )
    except Exception as e:
        logger.error("Error deleting user from Cognito user=%s error=%s", safe_identifier(user_id), e, exc_info=True)
        try:
            cognito_client.admin_delete_user(
                UserPoolId=COGNITO_USER_POOL_ID,
                Username=user_id
            )
        except Exception as fallback_err:
            logger.error("Fallback Cognito account deletion failed user=%s error=%s", safe_identifier(user_id), fallback_err, exc_info=True)
            raise HTTPException(status_code=503, detail="Your saved submissions were removed, but the account could not be deleted. Please contact support to finish the request.")

    logger.info("User account and submitted content deleted user=%s entries=%d", safe_identifier(user_id), len(items))
    return {
        "success": True,
        "message": "Your account and all associated submissions have been permanently removed."
    }


# Mount static files and sample assets
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/samples", StaticFiles(directory=str(SAMPLES_DIR)), name="samples")

@app.get("/")
async def serve_index():
    return FileResponse(str(STATIC_DIR / "index.html"))

@app.get("/leaderboard")
@app.get("/leaderboard.html")
async def serve_leaderboard():
    return FileResponse(str(STATIC_DIR / "leaderboard.html"))

def _lookup_loaf_og_entry(entry_id: str) -> Optional[dict]:
    """Best-effort lookup of a loaf entry for server-side Open Graph metadata."""
    preset_map = {
        "hof_flash": (PRESET_FLASH, "https://loafed.redersoft.com/static/samples/flash_92_thumb.webp", "Flash"),
        "hof_chonks": (PRESET_CHONKS_79, "https://loafed.redersoft.com/static/samples/chonks_79_thumb.webp", "Chonks"),
        "hof_chonks_79": (PRESET_CHONKS_79, "https://loafed.redersoft.com/static/samples/chonks_79_thumb.webp", "Chonks"),
        "hof_chonks_68": (PRESET_CHONKS_68, "https://loafed.redersoft.com/static/samples/chonks_68_thumb.webp", "Chonks"),
        "hof_buttercup": (PRESET_FLASH, "https://loafed.redersoft.com/static/samples/flash_92_thumb.webp", "Flash"),
    }
    if entry_id in preset_map:
        p_data, p_thumb, p_cat = preset_map[entry_id]
        return {
            "entry_id": entry_id,
            "cat_name": p_cat,
            "overall_score": round(float(p_data["overall_score"]), 2),
            "grade_letter": p_data.get("grade_letter", ""),
            "bread_classification": p_data.get("bread_classification", "Certified Cat Loaf"),
            "thumbnail_url": p_thumb,
        }

    try:
        session = get_boto3_session()
        table = session.resource("dynamodb").Table(DYNAMODB_TABLE_NAME)
        res = table.get_item(Key={"pk": f"ENTRY#{entry_id}", "sk": "METADATA"})
        item = res.get("Item")
        if not item or item.get("is_hidden") is True or int(item.get("report_count", 0)) >= 3:
            return None
        return item
    except Exception as err:
        logger.debug("Best-effort OG lookup failed entry_id=%s error=%s", entry_id, err)
        return None


def _inject_loaf_og_tags(raw_html: str, entry: dict, canonical_url: str) -> str:
    """Injects escaped Open Graph and Twitter card metadata for a specific loaf entry."""
    cat_name = str(entry.get("cat_name") or "Anonymous Loaf").strip()
    score_val = round(float(entry.get("overall_score", 0)), 2)
    score_str = f"{score_val:.2f}".rstrip("0").rstrip(".")
    grade_letter = str(entry.get("grade_letter") or "").strip()
    bread_class = str(entry.get("bread_classification") or "Certified Cat Loaf").strip()
    raw_thumb = str(entry.get("thumbnail_url") or "").strip()
    if raw_thumb.startswith("/"):
        thumb_url = f"https://loafed.redersoft.com{raw_thumb}"
    elif raw_thumb.startswith("https://") or raw_thumb.startswith("http://"):
        thumb_url = raw_thumb
    else:
        thumb_url = "https://loafed.redersoft.com/static/logo.png"

    grade_part = f" ({grade_letter})" if grade_letter else ""
    og_title = f"{cat_name} scored {score_str}/100{grade_part} - LoafedAI"
    og_desc = f"{cat_name} was certified as a {bread_class} with a {score_str}/100 loaf score by LoafedAI."

    esc_title = html.escape(og_title, quote=True)
    esc_desc = html.escape(og_desc, quote=True)
    esc_image = html.escape(thumb_url, quote=True)
    esc_url = html.escape(canonical_url, quote=True)

    rendered = re.sub(
        r"<title>.*?</title>",
        lambda _: f"<title>{esc_title}</title>",
        raw_html,
        count=1,
        flags=re.DOTALL,
    )
    meta_replacements = [
        (r'(<meta\b[^>]*\bproperty="og:url"[^>]*\bcontent=")[^"]*(")', esc_url),
        (r'(<meta\b[^>]*\bproperty="og:title"[^>]*\bcontent=")[^"]*(")', esc_title),
        (r'(<meta\b[^>]*\bproperty="og:description"[^>]*\bcontent=")[^"]*(")', esc_desc),
        (r'(<meta\b[^>]*\bproperty="og:image"[^>]*\bcontent=")[^"]*(")', esc_image),
        (r'(<meta\b[^>]*\bname="twitter:url"[^>]*\bcontent=")[^"]*(")', esc_url),
        (r'(<meta\b[^>]*\bname="twitter:title"[^>]*\bcontent=")[^"]*(")', esc_title),
        (r'(<meta\b[^>]*\bname="twitter:description"[^>]*\bcontent=")[^"]*(")', esc_desc),
        (r'(<meta\b[^>]*\bname="twitter:image"[^>]*\bcontent=")[^"]*(")', esc_image),
    ]
    for pattern, escaped_val in meta_replacements:
        rendered = re.sub(
            pattern,
            lambda m, val=escaped_val: f"{m.group(1)}{val}{m.group(2)}",
            rendered,
            count=1,
        )
    return rendered


@app.get("/loaf")
@app.get("/loaf.html")
@app.get("/loaf/{entry_id}")
async def serve_loaf_page(entry_id: Optional[str] = None, id: Optional[str] = None):
    loaf_file = STATIC_DIR / "loaf.html"
    target_id = (entry_id or id or "").strip()
    if not target_id or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", target_id):
        return FileResponse(str(loaf_file))

    entry = _lookup_loaf_og_entry(target_id)
    if not entry:
        return FileResponse(str(loaf_file))

    try:
        raw_html = loaf_file.read_text(encoding="utf-8")
        canonical_url = (
            f"https://loafed.redersoft.com/loaf/{urllib.parse.quote(target_id)}"
            if entry_id
            else f"https://loafed.redersoft.com/loaf?id={urllib.parse.quote(target_id)}"
        )
        rendered_html = _inject_loaf_og_tags(raw_html, entry, canonical_url)
        return HTMLResponse(
            content=rendered_html,
            headers={"Cache-Control": "public, max-age=60, stale-while-revalidate=300"},
        )
    except Exception as err:
        logger.warning("Failed to render dynamic OG tags entry_id=%s error=%s", target_id, err)
        return FileResponse(str(loaf_file))

@app.get("/terms")
@app.get("/terms.html")
async def serve_terms_page():
    return FileResponse(str(STATIC_DIR / "terms.html"))

@app.get("/privacy")
@app.get("/privacy.html")
async def serve_privacy_page():
    return FileResponse(str(STATIC_DIR / "privacy.html"))

@app.get("/robots.txt", response_class=PlainTextResponse)
async def serve_robots():
    robots_file = STATIC_DIR / "robots.txt"
    if robots_file.exists():
        return FileResponse(str(robots_file), media_type="text/plain")
    return PlainTextResponse("User-agent: *\nAllow: /\nDisallow: /api/\nSitemap: https://loafed.redersoft.com/sitemap.xml\n")

@app.get("/sitemap.xml")
async def serve_sitemap():
    sitemap_file = STATIC_DIR / "sitemap.xml"
    if sitemap_file.exists():
        return FileResponse(str(sitemap_file), media_type="application/xml")
    raise HTTPException(status_code=404, detail="Sitemap not found")

@app.get("/manifest.webmanifest")
@app.get("/manifest.json")
async def serve_manifest():
    manifest_file = STATIC_DIR / "manifest.webmanifest"
    if manifest_file.exists():
        return FileResponse(str(manifest_file), media_type="application/manifest+json")
    raise HTTPException(status_code=404, detail="Manifest not found")

# AWS Lambda Handler (via Mangum)
try:
    from mangum import Mangum
    handler = Mangum(app)
except ImportError:
    handler = None

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=True)
