"""
FastAPI backend for AI Travel Planner
Serves REST endpoints for AI generation, map data, and persistence
"""

import hmac
import logging
import os
import re
import time
import unicodedata
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Dict, Optional
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator, model_validator

# Import core modules
from ai import generate_guide, get_intel_model, run_chat_response
from geo import GeocoderUnavailable, find_destination, verify_locations
from maps import compose_guide, create_pdf, extract_map_data, guide_is_complete, is_current_format
from db import (
    cache_guide, close_pool, consume_rate_limit, ensure_schema, find_saved_itinerary, get_cached_guide, get_connection, get_history,
    get_itinerary_details, save_itinerary, update_itinerary, delete_itinerary,
)

# Load environment variables
load_dotenv()
log = logging.getLogger("travel-planner")


@asynccontextmanager
async def lifespan(_app):
    # Create the tables (including the new guide_cache) if they are missing.
    if os.getenv("DATABASE_URL"):
        try:
            ensure_schema()
        except Exception:
            log.exception("Could not initialise the database schema")
    yield
    close_pool()


app = FastAPI(
    title="AI Travel Planner API",
    description="Generate travel intelligence and get location coordinates",
    version="1.1.0",
    lifespan=lifespan,
)

# The API has no cookies or sessions, so any origin may call it; write access
# to shared data is protected by the admin token instead.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Browsers must always use HTTPS for the API and never guess a response's type."""
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=31536000"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response

# ============================================================================
# RATE LIMITING (in Postgres, so it survives restarts and is shared by every instance)
# ============================================================================

# Each limit applies per IP and, as a backstop on API spend, across all visitors combined.
# The counts are rows in the rate_limit_hits table (db.consume_rate_limit). Only with no
# DATABASE_URL (local development) are they kept in memory, per process.
RATE_LIMIT = 5  # new guide generations per IP per hour
GLOBAL_RATE_LIMIT = 60  # new guide generations per hour, all visitors
CHAT_RATE_LIMIT = 20  # questions per IP per hour
GLOBAL_CHAT_RATE_LIMIT = 300  # questions per hour, all visitors
SAVE_RATE_LIMIT = 10  # saved trips per IP per hour
GLOBAL_SAVE_RATE_LIMIT = 100  # saved trips per hour, all visitors
PDF_RATE_LIMIT = 20  # PDF exports per IP per hour
GLOBAL_PDF_RATE_LIMIT = 200  # PDF exports per hour, all visitors
HEALTH_DB_PING_SECONDS = 60  # /health pings the database at most this often
RATE_WINDOW = 3600  # 1 hour in seconds

# Local development only: scope -> key -> [timestamp, ...]
_local_hits: Dict[str, Dict[str, list]] = defaultdict(lambda: defaultdict(list))


def _allow(storage: Dict[str, list], key: str, limit: int, now: float) -> bool:
    recent = [ts for ts in storage.get(key, ()) if now - ts < RATE_WINDOW]
    if recent:
        storage[key] = recent
    else:
        storage.pop(key, None)  # forget visitors with nothing in the window, so the table doesn't keep growing
    return len(recent) < limit


def check_rate_limit(ip: str, scope: str = "generate", limit: int = RATE_LIMIT, global_limit: int = GLOBAL_RATE_LIMIT) -> bool:
    """Returns True (and records the request) if both the IP and global limits allow it.

    If the database can't be reached the request is refused with a 503 rather than allowed: these limits
    protect the paid APIs, so they fail closed."""
    if os.getenv("DATABASE_URL"):
        try:
            return consume_rate_limit(scope, ip, limit, global_limit, RATE_WINDOW)
        except Exception:
            log.exception("Rate limit check failed")
            raise HTTPException(status_code=503, detail="Please try again in a moment")
    storage = _local_hits[scope]
    now = time.time()
    if not (_allow(storage, ip, limit, now) and _allow(storage, "*", global_limit, now)):
        return False
    storage[ip].append(now)
    storage["*"].append(now)
    return True


def client_ip(request: Request) -> str:
    """The visitor's IP address, for rate limiting.

    Behind Render's proxy, request.client is the proxy, not the visitor. Proxies
    append to X-Forwarded-For, so entries on the right were added by
    infrastructure and can't be forged by the visitor. FORWARDED_IP_INDEX picks
    the entry counting from the right (default 1, the last one); CLIENT_IP_HEADER
    names a header the proxy sets instead (e.g. cf-connecting-ip). Use
    GET /api/admin/request-info to see what the deployment actually receives.
    """
    header = os.getenv("CLIENT_IP_HEADER", "").strip().lower()
    if header and request.headers.get(header):
        return request.headers[header].strip()
    forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    try:
        index = max(1, int(os.getenv("FORWARDED_IP_INDEX", "1")))
    except ValueError:
        index = 1
    if len(forwarded) >= index:
        return forwarded[-index]
    return request.client.host if request.client else "unknown"


# ============================================================================
# ADMIN
# ============================================================================

def require_admin(x_admin_token: Optional[str] = Header(default=None)):
    """Editing, deleting and schema changes need the ADMIN_TOKEN secret.
    With no ADMIN_TOKEN configured, these endpoints are switched off."""
    expected = os.getenv("ADMIN_TOKEN")
    if not expected or not x_admin_token or not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Admin token required")


# ============================================================================
# PYDANTIC MODELS
# ============================================================================

MONTHS = ("January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December")
# Letters (any language), spaces and a little punctuation; nothing that can
# smuggle instructions into the prompt or markup into the page.
DESTINATION_RE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ '’.,-]){0,79}$")
MAX_GUIDE_CHARS = 50_000


def _destination(value: str) -> str:
    if any(ch in value for ch in "\r\n\t") or not value.isprintable():
        raise ValueError("Use a place name of up to 80 letters")
    value = re.sub(" +", " ", value).strip()
    if not DESTINATION_RE.match(value):
        raise ValueError("Use a place name of up to 80 letters")
    return value


def _month(value: str) -> str:
    value = value.strip().capitalize()
    if value not in MONTHS:
        raise ValueError("Use a month name such as March")
    return value


class TravelRequest(BaseModel):
    # Any other fields (such as the old model_name / temperature) are ignored:
    # the server decides which model to use.
    destination: str
    month: str
    # True: write a new guide even if one is cached ("Write a fresh one"). Still rate limited.
    fresh: bool = False

    _check_destination = field_validator("destination")(_destination)
    _check_month = field_validator("month")(_month)


class ChatRequest(BaseModel):
    """Ask about a saved trip (trip_id) or a generated guide (destination + month).
    The guide text always comes from the database, never from the client."""
    user_query: str = Field(min_length=1, max_length=500)
    trip_id: Optional[int] = None
    destination: Optional[str] = None
    month: Optional[str] = None

    @field_validator("destination")
    @classmethod
    def _check_destination(cls, v):
        return None if v is None else _destination(v)

    @field_validator("month")
    @classmethod
    def _check_month(cls, v):
        return None if v is None else _month(v)

    @model_validator(mode="after")
    def _needs_a_guide(self):
        if self.trip_id is None and not (self.destination and self.month):
            raise ValueError("Say which guide: trip_id, or destination and month")
        return self


class SaveRequest(BaseModel):
    """Saves the guide the server generated for this destination and month.
    Any guide_text sent by older clients is ignored."""
    destination: str
    month: str

    _check_destination = field_validator("destination")(_destination)
    _check_month = field_validator("month")(_month)


class PdfRequest(BaseModel):
    destination: str = Field(min_length=1, max_length=255)
    month: str = Field(default="", max_length=20)
    guide_text: str = Field(min_length=1, max_length=MAX_GUIDE_CHARS)


class UpdateRequest(BaseModel):
    guide_text: str = Field(min_length=1, max_length=MAX_GUIDE_CHARS)


def _server_error(what: str) -> HTTPException:
    # Details go to the server log, never to the browser.
    log.exception("%s failed", what)
    return HTTPException(status_code=500, detail=f"Something went wrong while trying to {what}. Please try again.")


def _locations(text: str):
    return extract_map_data(text)


def _require_database():
    if not os.getenv("DATABASE_URL"):
        raise HTTPException(status_code=503, detail="Saved guides are not available right now")


# ============================================================================
# HEALTH CHECK & INITIALIZATION
# ============================================================================

_health_cache = {"at": None, "status": None}


@app.api_route("/health", methods=["GET", "POST", "HEAD"])
def health_check():
    """Check API health and keep Supabase active by pinging the database"""
    from datetime import datetime

    status_info = {"status": "healthy", "timestamp": datetime.now().isoformat()}

    # Ping the database to keep Supabase active, but at most once a minute:
    # anyone can call /health, and each ping opens a new connection.
    now = time.monotonic()
    if _health_cache["at"] is not None and now - _health_cache["at"] < HEALTH_DB_PING_SECONDS:
        status_info["database_status"] = _health_cache["status"]
        return status_info
    conn = get_connection()
    try:
        if conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            status_info["database_status"] = "active"
        else:
            status_info["database_status"] = "unavailable"
    except Exception:
        log.exception("Health check database ping failed")
        status_info["database_status"] = "error"
    finally:
        if conn:
            conn.close()

    _health_cache.update(at=now, status=status_info["database_status"])
    return status_info


@app.get("/api/admin/request-info", dependencies=[Depends(require_admin)])
def request_info(request: Request):
    """Shows which address and proxy headers reach the API, to configure
    CLIENT_IP_HEADER / FORWARDED_IP_INDEX (admin only)."""
    names = ("x-forwarded-for", "x-real-ip", "true-client-ip", "cf-connecting-ip", "forwarded")
    return {
        "client_host": request.client.host if request.client else None,
        "headers": {name: request.headers.get(name) for name in names if request.headers.get(name)},
        "rate_limit_key": client_ip(request),
        "model": _model_in_use(),
    }


def _model_in_use():
    try:
        return get_intel_model()
    except Exception as error:
        return f"unavailable: {type(error).__name__}"


@app.post("/api/init-db", dependencies=[Depends(require_admin)])
def initialize_database():
    """Initialize database tables (admin only)"""
    _require_database()
    try:
        ensure_schema()
    except Exception:
        raise _server_error("initialise the database")
    return {"success": True, "message": "Database tables initialized successfully"}


# ============================================================================
# TRAVEL INTELLIGENCE ENDPOINTS
# ============================================================================

@app.post("/api/generate-intel")
def generate_travel_intel(request: TravelRequest, http_request: Request):
    """
    Generate comprehensive travel intelligence for a destination.

    - **destination**: City or region (e.g., "Paris")
    - **month**: Month of travel (e.g., "March")

    Returns: Markdown-formatted intelligence with embedded coordinates
    Rate limited to 5 new guides per hour per IP
    """
    has_db = bool(os.getenv("DATABASE_URL"))

    # Check cache first to avoid unnecessary API calls
    if has_db and not request.fresh:
        try:
            cached = get_cached_guide(request.destination, request.month)
        except Exception:
            log.exception("Cache lookup failed")
            cached = None
        if cached and not guide_is_complete(cached):
            log.warning("Ignoring an empty cached guide for %s / %s", request.destination, request.month)
            cached = None
        if cached and not is_current_format(cached):
            cached = None  # written before the checked format (31 Oct 2026): write it again
        if cached:
            return {"destination": request.destination, "month": request.month,
                    "intel": cached, "locations": _locations(cached), "cached": True}

    # Rate limit check (only for non-cached requests to save API costs)
    if not check_rate_limit(client_ip(http_request)):
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded. Maximum {RATE_LIMIT} new guide generations per hour. Try again later or search for a previously generated destination."
        )

    if not os.getenv("GROQ_API_KEY") or not os.getenv("TAVILY_API_KEY"):
        raise HTTPException(status_code=503, detail="Guide generation is not available right now")

    # The destination must be somewhere on the map before any paid search runs: a typo or made-up name would
    # otherwise get a confident guide, and its name would show in the shared list of trips. If the map service
    # itself is down, carry on.
    try:
        known = find_destination(request.destination) is not None
    except GeocoderUnavailable:
        known = True
    if not known:
        raise HTTPException(
            status_code=404,
            detail=f"We couldn’t find a city or region called “{request.destination}”. Check the spelling, or add the country, such as “Córdoba, Spain”.")

    try:
        text, sources, places = generate_guide(request.destination, request.month)
        # Pins come from OpenStreetMap: the neighbourhoods, then restaurants and markets named for the dishes.
        locations = verify_locations(request.destination, places)
        full_intel = compose_guide(text, sources, locations)
    except Exception:
        raise _server_error("generate the guide")

    if has_db and guide_is_complete(full_intel):
        try:
            cache_guide(request.destination, request.month, full_intel)
        except Exception:
            log.exception("Could not cache the guide")  # Don't fail the request

    return {"destination": request.destination, "month": request.month,
            "intel": full_intel, "locations": _locations(full_intel), "cached": False}


# ============================================================================
# CHAT ENDPOINTS
# ============================================================================

@app.post("/api/chat")
def chat_with_guide(request: ChatRequest, http_request: Request):
    """
    Ask a follow-up question about a saved trip or a generated guide.
    """
    _require_database()
    try:
        if request.trip_id is not None:
            row = get_itinerary_details(request.trip_id)
            guide = row[1] if row else None
        else:
            guide = get_cached_guide(request.destination, request.month)
    except Exception:
        raise _server_error("load the guide")
    if not guide:
        raise HTTPException(status_code=404, detail="Guide not found. Generate it first.")

    if not check_rate_limit(client_ip(http_request), "chat", CHAT_RATE_LIMIT, GLOBAL_CHAT_RATE_LIMIT):
        raise HTTPException(status_code=429, detail=f"You can ask up to {CHAT_RATE_LIMIT} questions an hour. Please try again later.")
    if not os.getenv("GROQ_API_KEY"):
        raise HTTPException(status_code=503, detail="Questions are not available right now")

    try:
        response = run_chat_response(guide, request.user_query)
    except Exception:
        raise _server_error("answer the question")
    return {"query": request.user_query, "response": response}


# ============================================================================
# PERSISTENCE ENDPOINTS
# ============================================================================

@app.post("/api/save-itinerary")
def save_guide(request: SaveRequest, http_request: Request):
    """
    Save the guide the server generated for this destination and month to the
    shared list of trips. Saving the same guide again returns the existing trip.
    """
    _require_database()
    if not check_rate_limit(client_ip(http_request), "save", SAVE_RATE_LIMIT, GLOBAL_SAVE_RATE_LIMIT):
        raise HTTPException(status_code=429, detail=f"You can save up to {SAVE_RATE_LIMIT} guides an hour. Please try again later.")
    try:
        guide = get_cached_guide(request.destination, request.month)
        if not guide or not guide_is_complete(guide):
            raise HTTPException(status_code=404, detail="Generate this guide before saving it")
        existing = find_saved_itinerary(request.destination, request.month, guide)
        if existing is not None:
            return {"success": True, "message": "Guide already saved", "id": existing}
        trip_id = save_itinerary(request.destination, request.month, guide)
    except HTTPException:
        raise
    except Exception:
        raise _server_error("save the guide")
    return {"success": True, "message": "Guide saved successfully", "id": trip_id}


@app.post("/api/export-pdf")
def export_pdf(request: PdfRequest, http_request: Request):
    """
    Export a travel guide as a PDF document.
    """
    if not check_rate_limit(client_ip(http_request), "pdf", PDF_RATE_LIMIT, GLOBAL_PDF_RATE_LIMIT):
        raise HTTPException(status_code=429, detail=f"You can download up to {PDF_RATE_LIMIT} PDFs an hour. Please try again later.")
    try:
        pdf_bytes = create_pdf(request.destination, request.guide_text)
    except Exception:
        raise _server_error("create the PDF")

    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "", f"{request.destination} {request.month}").strip() or "Travel guide"
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    ascii_name = re.sub(r"[^A-Za-z0-9_-]+", "_", ascii_name).strip("_") or "travel_guide"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        # Plain ASCII for old browsers, plus the real name (RFC 6266) for the rest.
        headers={"Content-Disposition": f"attachment; filename=\"{ascii_name[:80]}.pdf\"; filename*=UTF-8''{quote(name[:80] + '.pdf')}"},
    )


@app.get("/api/itineraries")
def get_all_itineraries():
    """
    Get the most recent saved itineraries.
    """
    _require_database()
    try:
        trips = get_history()
    except Exception:
        raise _server_error("load saved trips")
    return {
        "trips": [
            {"id": trip[0], "destination": trip[1], "created_at": trip[2].isoformat() if trip[2] else None,
             # False for trips saved before briefings were checked (31 Oct 2026): the first screen doesn't offer them as examples.
             "current_format": bool(trip[3]) if len(trip) > 3 else True}
            for trip in trips
        ]
    }


@app.get("/api/itinerary/{trip_id}")
def get_itinerary(trip_id: int):
    """
    Get details of a specific itinerary.
    """
    _require_database()
    try:
        details = get_itinerary_details(trip_id)
    except Exception:
        raise _server_error("load the trip")
    if not details:
        raise HTTPException(status_code=404, detail="Itinerary not found")
    return {"destination": details[0], "guide_text": details[1], "locations": _locations(details[1]),
            "saved_at": details[2].isoformat() if len(details) > 2 and details[2] else None,
            # Saved before briefings were checked section by section (31 Oct 2026): the page says so.
            "current_format": is_current_format(details[1])}


@app.put("/api/itinerary/{trip_id}", dependencies=[Depends(require_admin)])
def update_trip(trip_id: int, request: UpdateRequest):
    """
    Update an existing itinerary (admin only).
    """
    _require_database()
    try:
        changed = update_itinerary(trip_id, request.guide_text)
    except Exception:
        raise _server_error("update the trip")
    if not changed:
        raise HTTPException(status_code=404, detail="Itinerary not found")
    return {"success": True, "message": "Itinerary updated successfully"}


@app.delete("/api/itinerary/{trip_id}", dependencies=[Depends(require_admin)])
def delete_trip(trip_id: int):
    """
    Delete an itinerary (admin only).
    """
    _require_database()
    try:
        changed = delete_itinerary(trip_id)
    except Exception:
        raise _server_error("delete the trip")
    if not changed:
        raise HTTPException(status_code=404, detail="Itinerary not found")
    return {"success": True, "message": "Itinerary deleted successfully"}


# ============================================================================
# ROOT ENDPOINT
# ============================================================================

@app.get("/")
def root():
    """API documentation and endpoint overview"""
    return {
        "name": "AI Travel Planner API",
        "version": "1.1.0",
        "docs": "/docs",
        "endpoints": {
            "health": "GET /health",
            "generate_intel": "POST /api/generate-intel",
            "chat": "POST /api/chat",
            "save_itinerary": "POST /api/save-itinerary",
            "export_pdf": "POST /api/export-pdf",
            "get_itineraries": "GET /api/itineraries",
            "get_itinerary": "GET /api/itinerary/{trip_id}",
            "update_itinerary": "PUT /api/itinerary/{trip_id} (admin)",
            "delete_itinerary": "DELETE /api/itinerary/{trip_id} (admin)",
        }
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
