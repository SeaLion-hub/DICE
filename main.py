# main.py (프로젝트 루트 / DB풀 + 인증 + AI + FTS + majors API 통합 버전, Redis 큐 enqueue 포함)
import os
import logging
import uuid
import psycopg2
from psycopg2.extras import RealDictCursor, Json
from fastapi import FastAPI, Query, HTTPException, Body, Request, Header, status, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded

from rate_limit import limiter
from dotenv import load_dotenv
from datetime import datetime, timezone
import datetime as dt
import requests
from typing import Optional, Any, Dict, List, Tuple
import time
import threading
import json
import re
from pydantic import BaseModel, Field, ConfigDict
import jwt
import redis

# [신규] 전공 메타데이터 import
from majors import MAJORS_BY_COLLEGE

# AI processor import (현재 파일셋 기준)
from ai_processor import (
    classify_notice_category,
    extract_structured_info,
)

# [신규] 적합도 검증 로직 import
from comparison_logic import check_suitability

# [신규] 일정 추출 유틸리티 import
from calendar_utils import ensure_utc_datetime

# 인증 라우터 및 의존성 import
from auth_routes import router as auth_router
from admin_routes import router as admin_router
from auth_deps import get_current_user
from auth_security import decode_token

# DB Pool import (신규 표준)
from db_pool import init_pool, close_pool, get_conn

# 1) .env 로드 및 설정 (Config 검증은 config 모듈 로드 시 수행됨)
load_dotenv(encoding="utf-8")
from config import settings

ENV = settings.env
DATABASE_URL = settings.database_url
ALLOWED_ORIGINS = settings.allowed_origins_list
HEALTH_REQUIRE_SEEDED = settings.health_require_seeded
APIFY_WEBHOOK_TOKEN = settings.apify_webhook_token
APIFY_TOKEN = settings.apify_token
CACHE_TTL = settings.cache_ttl
AI_IN_PIPELINE = settings.ai_in_pipeline.lower() == "true"
REDIS_URL = settings.redis_url
QUEUE_NAME = settings.queue_name

# Redis 클라이언트 초기화
redis_client = None
if REDIS_URL:
    try:
        redis_client = redis.from_url(REDIS_URL, decode_responses=True)
        redis_client.ping()
        logging.info("Redis connected successfully")
    except Exception as e:
        logging.warning(f"Redis connection failed, will retry on demand: {e}")
        redis_client = None

# Production에서 REDIS_URL 없으면 캐시가 워커 간 공유되지 않음
if ENV == "production" and not REDIS_URL:
    logging.warning("Production: REDIS_URL not set; cache will not be shared across workers.")

# 3) colleges.py import
from colleges import COLLEGES

# 4) 로깅
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("dice-api")

# 5) FastAPI 앱
app = FastAPI(title="DICE API", version="0.2.1 (Schema-Aligned + Redis Enqueue)", docs_url="/docs", redoc_url="/redoc")
app.state.limiter = limiter

# --- DB 풀 이벤트 핸들러 ---
@app.on_event("startup")
async def startup_event():
    logger.info("Initializing database connection pool...")
    init_pool(
        settings.database_url,
        minconn=settings.db_pool_min,
        maxconn=settings.db_pool_max,
        connect_timeout=settings.db_connect_timeout,
    )
    # 배포 시 기본값 사용 경고 (JWT_SECRET은 config 모듈 production validator에서 검증됨)
    if ENV == "production":
        if ALLOWED_ORIGINS == ["http://localhost:3000"] or not ALLOWED_ORIGINS:
            logger.warning("Production: ALLOWED_ORIGINS is default or empty; set ALLOWED_ORIGINS for production domains.")
        if APIFY_WEBHOOK_TOKEN in ("change-me", "change-me-webhook-secret"):
            logger.warning("Using default APIFY_WEBHOOK_TOKEN; change APIFY_WEBHOOK_TOKEN in production.")

@app.on_event("shutdown")
async def shutdown_event():
    logger.info("Closing database connection pool...")
    close_pool()

# 6) CORS (ALLOWED_ORIGINS 환경변수 사용)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],         # GET, POST, OPTIONS 등 전부 허용
    allow_headers=["*"],         # Authorization, Content-Type 등
)


# 6a) Request ID 미들웨어 (로그 추적용)
@app.middleware("http")
async def add_request_id(request: Request, call_next):
    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response

# 6b) 공통 에러 응답 형식 (error.code, error.message, details)
def _error_response(status_code: int, code: str, message: str, details: Any = None) -> JSONResponse:
    body: Dict[str, Any] = {"error": {"code": code, "message": message}}
    if details is not None:
        body["details"] = details
    return JSONResponse(status_code=status_code, content=body)

# HTTP 상태별 기본 코드 매핑
_HTTP_STATUS_TO_CODE = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    422: "VALIDATION_ERROR",
    500: "INTERNAL_SERVER_ERROR",
    502: "BAD_GATEWAY",
    503: "SERVICE_UNAVAILABLE",
}
# health 등에서 사용하는 status 값 -> 한글 메시지
_STATUS_TO_MESSAGE = {
    "migrations_pending": "마이그레이션이 적용되지 않았습니다.",
    "seeding_pending": "초기 데이터가 준비되지 않았습니다.",
    "db_unavailable": "데이터베이스를 사용할 수 없습니다.",
}

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        logger.warning("HTTPException status=%s request_id=%s", exc.status_code, request_id)
    detail = exc.detail
    if isinstance(detail, dict):
        status_key = detail.get("status")
        code = status_key if status_key in _STATUS_TO_MESSAGE else _HTTP_STATUS_TO_CODE.get(exc.status_code, "ERROR")
        message = _STATUS_TO_MESSAGE.get(status_key) or detail.get("message") or "오류가 발생했습니다."
        return _error_response(exc.status_code, code, message, details=detail)
    code = _HTTP_STATUS_TO_CODE.get(exc.status_code, "ERROR")
    message = str(detail) if detail else "오류가 발생했습니다."
    return _error_response(exc.status_code, code, message)

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        logger.warning("ValidationError request_id=%s errors=%s", request_id, exc.errors())
    errors = exc.errors()
    message = "입력값 검증에 실패했습니다."
    details = [{"loc": e.get("loc"), "msg": e.get("msg")} for e in errors]
    return _error_response(422, "VALIDATION_ERROR", message, details=details)

@app.exception_handler(RateLimitExceeded)
async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        logger.warning("RateLimitExceeded request_id=%s", request_id)
    return _error_response(429, "RATE_LIMIT_EXCEEDED", "요청 한도를 초과했습니다. 잠시 후 다시 시도해 주세요.")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    logger.error("Unhandled exception request_id=%s: %s", request_id, exc, exc_info=True)
    return _error_response(500, "INTERNAL_SERVER_ERROR", "서버 오류가 발생했습니다.")

# 7) 인증 라우터 등록
app.include_router(auth_router, tags=["auth"])
app.include_router(admin_router, tags=["admin"])

# --- (신규) 메타데이터 API ---
@app.get("/meta/majors")
def get_majors_list():
    """
    프론트엔드 프로필 설정용으로, 단과대학별 표준 전공 목록을 반환합니다.
    데이터 소스: majors.py (MAJORS_BY_COLLEGE 딕셔너리)
    """
    formatted_list = [
        {"college": college_name, "majors": major_list}
        for college_name, major_list in MAJORS_BY_COLLEGE.items()
    ]
    return {"items": formatted_list}
# --- 메타데이터 API 끝 ---

# 8) 캐시 시스템 (Redis 우선, 실패 시 메모리 캐시 fallback)
_cache = {}
_cache_lock = threading.Lock()
MAX_CACHE_SIZE = 500  # 메모리 캐시 최대 크기 제한 (MVP 안정성)

def cache_get(key: str) -> Any:
    """만료되지 않은 캐시 값 반환, 없거나 만료 시 None (Redis 우선, production에서는 fallback 없음)"""
    global redis_client
    if redis_client:
        try:
            cached_value = redis_client.get(f"cache:{key}")
            if cached_value:
                logger.debug(f"Redis cache hit for key: {key}")
                return json.loads(cached_value)
        except Exception as e:
            logger.warning(f"Redis cache get failed: {e}")
            if ENV == "production":
                return None
    elif ENV == "production":
        return None
    # 메모리 캐시 fallback (dev만)
    with _cache_lock:
        if key in _cache:
            expire_time, value = _cache[key]
            if time.time() < expire_time:
                logger.debug(f"Memory cache hit for key: {key}")
                return value
            else:
                del _cache[key]
                logger.debug(f"Memory cache expired for key: {key}")
    return None

def cache_set(key: str, value: Any, ttl: int = None):
    """캐시 저장 (기본 TTL은 CACHE_TTL 환경변수, Redis 우선, production에서는 fallback 없음)"""
    if ttl is None:
        ttl = CACHE_TTL
    global redis_client
    if redis_client:
        try:
            redis_client.setex(f"cache:{key}", ttl, json.dumps(value))
            logger.debug(f"Redis cache set for key: {key}, TTL: {ttl}s")
            return
        except Exception as e:
            logger.warning(f"Redis cache set failed: {e}")
            if ENV == "production":
                return
    if ENV == "production":
        return
    # 메모리 캐시 fallback (dev만)
    expire_time = time.time() + ttl
    with _cache_lock:
        if len(_cache) >= MAX_CACHE_SIZE:
            now = time.time()
            expired_keys = [k for k, (exp, _) in _cache.items() if exp < now]
            if expired_keys:
                for k in expired_keys[:10]:
                    del _cache[k]
                logger.debug(f"Removed {len(expired_keys)} expired cache entries")
            if len(_cache) >= MAX_CACHE_SIZE:
                oldest_key = min(_cache.items(), key=lambda x: x[1][0])[0]
                del _cache[oldest_key]
                logger.debug(f"Cache size limit reached, removed oldest entry: {oldest_key[:50]}...")
        _cache[key] = (expire_time, value)
        logger.debug(f"Memory cache set for key: {key}, TTL: {ttl}s")

# 9) 헬퍼 함수들
def _to_utc_ts(date_yyyy_mm_dd: str | None):
    """'YYYY-MM-DD' -> aware UTC midnight; None 유지 (방어적 파싱)"""
    if not date_yyyy_mm_dd:
        return None
    try:
        d = dt.date.fromisoformat(date_yyyy_mm_dd)
        return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
    except (ValueError, TypeError):
        logger.warning(f"Invalid date format: {date_yyyy_mm_dd}. Returning None.")
        return None

def _process_hashtags(hashtags: List[str]) -> List[str]:
    """해시태그 리스트를 정규화하고 중복 제거"""
    processed: List[str] = []
    for raw in hashtags:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        processed.append(cleaned)
        stripped = cleaned.lstrip("#")
        if stripped and stripped != cleaned:
            processed.append(stripped)
        if not cleaned.startswith("#") and stripped:
            processed.append(f"#{stripped}")
    return list(dict.fromkeys(processed))

def calculate_is_closed(start_at_ai: Any, end_at_ai: Any, now: Optional[datetime] = None) -> bool:
    """
    일정이 추출된 공지의 마감 여부를 계산합니다.
    
    Args:
        start_at_ai: 시작일 (datetime 객체, ISO 문자열, 또는 None)
        end_at_ai: 종료일 (datetime 객체, ISO 문자열, 또는 None)
        now: 현재 시각 (기본값: UTC now)
    
    Returns:
        마감 여부 (True: 마감됨, False: 마감 안 됨)
    """
    if now is None:
        now = datetime.now(timezone.utc)
    
    # 일정이 추출되지 않은 경우 False 반환
    if not (start_at_ai or end_at_ai):
        return False
    
    # end_at_ai 우선, 없으면 start_at_ai 사용
    deadline_dt = end_at_ai if end_at_ai else start_at_ai
    
    # UTC datetime으로 정규화
    deadline_utc = ensure_utc_datetime(deadline_dt)
    
    if not deadline_utc:
        return False
    
    # 04:23은 일회성 이벤트 표시용 (프론트엔드에서 시간 숨김용)
    # end_at_ai가 04:23이고 start_at_ai가 없으면 → 일회성 이벤트 (마감 여부 판단 불가)
    # end_at_ai가 04:23이고 start_at_ai가 있으면 → 마감일로 간주하고 23:59로 보정
    if end_at_ai and deadline_utc.hour == 4 and deadline_utc.minute == 23:
        if not start_at_ai:
            # 일회성 이벤트는 마감 여부를 판단할 수 없음
            return False
        else:
            # start_at_ai가 있으면 마감일로 간주하고 23:59로 보정
            deadline_utc = deadline_utc.replace(hour=23, minute=59)
    
    return deadline_utc < now

def _get_user_keywords(request: Request) -> List[str] | None:
    """요청에서 사용자 키워드를 추출 (인증 필요)"""
    try:
        auth = request.headers.get("Authorization", "")
        parts = auth.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(status_code=401, detail="Not authenticated")
        
        token = parts[1]
        payload = decode_token(token)
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="Invalid token")

        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT keywords FROM user_profiles WHERE user_id = %s", [user_id])
            profile_row = cur.fetchone()
            return profile_row['keywords'] if profile_row else []
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, HTTPException):
        raise
    except Exception as e:
        logger.error(f"DB error fetching user keywords: {e}")
        raise HTTPException(status_code=500, detail="Database error fetching profile")

def _build_search_clauses(tokens: List[str], q_raw: str, search_mode: str, op: str, rank: str, params: Dict[str, Any], select_extra: List[str]) -> Tuple[List[str], List[str]]:
    """검색 조건과 정렬 조건을 생성"""
    where_clauses = []
    order_clauses = []
    
    if not tokens:
        return where_clauses, order_clauses
    
    # ILIKE (Substring)
    like_conditions = []
    for i, token in enumerate(tokens):
        param_name = f"like_token_{i}"
        params[param_name] = f"%{token}%"
        like_conditions.append(f"(title ILIKE %({param_name})s OR body_text ILIKE %({param_name})s)")
    op_join_like = " AND " if op == "and" else " OR "
    like_clause = f"({op_join_like.join(like_conditions)})"

    # FTS
    fts_clause = "FALSE"
    if search_mode in ("fts", "websearch"):
        if search_mode == "fts":
            if op == "and":
                tsquery_str = " & ".join(tokens)
            else:
                tsquery_str = " | ".join(tokens)
            tsquery_str = re.sub(r'[^0-9A-Za-z가-힣\|\&\s]', '', tsquery_str)
            if tsquery_str:
                params["tsquery"] = tsquery_str
                fts_clause = "search_vector @@ to_tsquery('simple', %(tsquery)s)"
                if rank == "fts":
                    select_extra.append("ts_rank(search_vector, to_tsquery('simple', %(tsquery)s), 1) AS rank_score")
        elif search_mode == "websearch":
            if q_raw:
                params["websearch_query"] = q_raw
                try:
                    fts_clause = "search_vector @@ websearch_to_tsquery('simple', %(websearch_query)s)"
                    if rank == "fts":
                        select_extra.append("ts_rank(search_vector, websearch_to_tsquery('simple', %(websearch_query)s), 1) AS rank_score")
                except psycopg2.Error as e:
                    logger.warning(f"websearch_to_tsquery failed, falling back to plainto_tsquery: {e}")
                    params["fallback_query"] = q_raw
                    fts_clause = "search_vector @@ plainto_tsquery('simple', %(fallback_query)s)"
                    if rank == "fts":
                        select_extra.append("ts_rank(search_vector, plainto_tsquery('simple', %(fallback_query)s), 1) AS rank_score")

        # FTS와 ILIKE를 OR로 결합
        where_clauses.append(f"({fts_clause} OR {like_clause})")
        if rank == "fts":
            order_clauses.append("rank_score DESC")

    elif search_mode in ("like", "trgm"):
        where_clauses.append(like_clause)
        if rank == "trgm":
            params["q_raw"] = q_raw
            select_extra.append("GREATEST(similarity(title, %(q_raw)s), similarity(body_text, %(q_raw)s)) AS rank_score")
            order_clauses.append("rank_score DESC")

    return where_clauses, order_clauses

# 10) Crawler 헬퍼 함수들
def normalize_item(item: dict, base_url: str = None) -> dict:
    """Apify 아이템을 정규화"""
    normalized = {
        "title": item.get("title", "").strip(),
        "url": item.get("url", ""),
        "body_html": item.get("body_html", "").strip() if item.get("body_html") else None,
        "body_text": item.get("body_text", "").strip() if item.get("body_text") else None,
        "published_at": None
    }

    if normalized["url"] and not normalized["url"].startswith(("http://", "https://")):
        if base_url:
            normalized["url"] = base_url.rstrip("/") + "/" + normalized["url"].lstrip("/")

    if item.get("published_at"):
        try:
            normalized["published_at"] = datetime.fromisoformat(item["published_at"].replace("Z", "+00:00"))
        except (ValueError, TypeError, AttributeError) as e:
            logger.debug(f"Failed to parse published_at '{item.get('published_at')}': {e}")
            pass
    elif item.get("date"):
        try:
            d = dt.date.fromisoformat(item["date"])
            normalized["published_at"] = dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
        except (ValueError, TypeError, AttributeError) as e:
            logger.debug(f"Failed to parse date '{item.get('date')}': {e}")
            pass

    return normalized

def validate_normalized_item(item: dict) -> bool:
    """정규화된 아이템이 유효한지 검증"""
    if not item.get("title") or not item.get("url"):
        return False
    if not item["url"].startswith(("http://", "https://")):
        return False
    return True

# UPSERT SQL (search_vector 사용) — summary_ai 제거
UPSERT_SQL = """
INSERT INTO notices (
    college_key, title, url, body_html, body_text, raw_text, -- raw_text 추가
    published_at, source_site, content_hash,
    category_ai, start_at_ai, end_at_ai, qualification_ai, hashtags_ai, detailed_hashtags
    -- search_vector 제거
) VALUES (
    %(college_key)s, %(title)s, %(url)s,
    %(body_html)s, %(body_text)s, %(raw_text)s, -- raw_text 추가
    %(published_at)s, %(source_site)s, %(content_hash)s,
    %(category_ai)s, %(start_at_ai)s, %(end_at_ai)s, %(qualification_ai)s, %(hashtags_ai)s,
    %(detailed_hashtags)s
    -- search_vector 값 계산 제거
)
ON CONFLICT (content_hash)
DO UPDATE SET
    title = EXCLUDED.title,
    url = EXCLUDED.url,
    
    -- [핵심 수정] 수동 편집 플래그(body_edited_manually)가 True이면 기존 값을 유지
    body_html = CASE 
        WHEN notices.body_edited_manually = TRUE THEN notices.body_html 
        ELSE EXCLUDED.body_html 
    END,
    body_text = CASE 
        WHEN notices.body_edited_manually = TRUE THEN notices.body_text 
        ELSE EXCLUDED.body_text 
    END,
    raw_text = CASE 
        WHEN notices.body_edited_manually = TRUE THEN notices.raw_text 
        ELSE EXCLUDED.raw_text 
    END,
    
    published_at = EXCLUDED.published_at,
    category_ai = EXCLUDED.category_ai,
    start_at_ai = EXCLUDED.start_at_ai,
    end_at_ai = EXCLUDED.end_at_ai,
    qualification_ai = EXCLUDED.qualification_ai,
    hashtags_ai = EXCLUDED.hashtags_ai,
    detailed_hashtags = EXCLUDED.detailed_hashtags,
    updated_at = CURRENT_TIMESTAMP
    -- search_vector 업데이트 로직 제거 (DB 트리거가 처리)
RETURNING id; -- crawler_apify.py가 RETURNING id를 사용하므로 유지
"""

# 11) Apify Webhook Models
class ApifyResource(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: Optional[str] = None
    defaultDatasetId: Optional[str] = None
    status: Optional[str] = None
    actorTaskId: Optional[str] = None  # taskId 지원
    startedAt: Optional[str] = None    # 추가 필드 지원
    finishedAt: Optional[str] = None   # 추가 필드 지원

class ApifyWebhookPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    eventType: str = Field(...)
    resource: Optional[ApifyResource] = None

# 12) 라우트들
@app.get("/health")
def health():
    base = {"env": ENV, "service": "dice-api"}
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT 1 AS ok;")
            tbl = cur.fetchone()
            if not tbl or tbl["ok"] != 1:
                raise Exception("DB query failed")

            cur.execute("SELECT COUNT(*) AS c FROM information_schema.tables WHERE table_name = 'colleges';")
            tbl_check = cur.fetchone()
            have_colleges = tbl_check and tbl_check["c"] == 1
            if not have_colleges:
                raise HTTPException(status_code=503, detail={"status": "migrations_pending", **base})

            if HEALTH_REQUIRE_SEEDED == "1":
                cur.execute("SELECT COUNT(*) AS c FROM colleges;")
                seeded_result = cur.fetchone()
                seeded = seeded_result["c"] > 0 if seeded_result else False
                if not seeded:
                    raise HTTPException(status_code=503, detail={"status": "seeding_pending", **base})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Health check DB error: {e}")
        raise HTTPException(status_code=503, detail={"status": "db_unavailable", **base})

    if REDIS_URL:
        try:
            if redis_client:
                redis_client.ping()
                base["redis"] = "ok"
            else:
                base["redis"] = "unavailable"
        except Exception as e:
            logger.warning(f"Health check Redis ping failed: {e}")
            base["redis"] = "unavailable"

    return {"status": "ok", **base}

@app.get("/notices")
def list_notices(
    request: Request,
    college: str | None = Query(None),
    q: str | None = Query(None),
    search_mode: str = Query("websearch", pattern="^(like|trgm|fts|websearch)$", description="검색 모드: like|trgm|fts|websearch"),
    op: str = Query("and", pattern="^(and|or)$", description="키워드 결합 방식: and|or (fts 모드 전용)"),
    rank: str | None = Query(None, pattern="^(off|trgm|fts)$", description="랭킹 모드: off|trgm|fts (기본값: fts/websearch 모드일 때 fts)"),
    date_from: str | None = Query(None, description="YYYY-MM-DD"),
    date_to: str | None = Query(None, description="YYYY-MM-DD"),
    sort: str = Query("recent", pattern="^(recent|oldest)$"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    my: bool = Query(False, description="내 키워드와 일치하는 공지만 보기 (인증 필요)"),
    count: bool = Query(True, description="전체 카운트 포함 여부 (false로 설정 시 성능 향상)"),
    no_cache: bool = Query(False, description="캐시 무시 (디버그용)"),
    hashtags: List[str] = Query(default_factory=list, description="필터링할 해시태그(대분류/세부 키워드) 목록"),
):
    """
    공지사항 목록 조회 - 고급 검색 기능 포함
    [수정] FTS 컬럼명을 `search_vector`로, trgm 대상 컬럼을 `body_text`로 변경
    [수정] FTS/Websearch 모드에서 ILIKE (단어 내 부분검색) OR 조건 추가
    """

    if rank is None:
        rank = "fts" if search_mode in ("fts", "websearch") else "off"

    # 캐시 키 생성 (my=true는 캐시 안 함)
    cache_key = None
    hashtags = _process_hashtags(hashtags)

    if not no_cache and not my:
        cache_key_parts = [
            f"notices:v3-hybrid", f"c={college or 'all'}", f"q={q or ''}", f"sm={search_mode}",
            f"op={op}", f"r={rank}", f"df={date_from or ''}", f"dt={date_to or ''}",
            f"s={sort}", f"l={limit}", f"o={offset}", f"cnt={count}",
            f"hashtags={','.join(sorted(hashtags)) or 'none'}"
        ]
        cache_key = ":".join(cache_key_parts)
        cached_response = cache_get(cache_key)
        if cached_response is not None:
            logger.info(f"Cache hit for notices query: {cache_key[:50]}...")
            return cached_response

    user_keywords = None
    if my:
        user_keywords = _get_user_keywords(request)
        if not user_keywords:
            return {"meta": {"returned": 0, "total_count": 0}, "items": []}

    # 검색어 토큰화
    tokens = []
    q_raw = ""
    if q:
        q_raw = q.strip()
        if q_raw:
            tokens = [t for t in re.split(r'\s+', q_raw) if len(t) >= 2]  # 2글자 이상

    where_clauses = []
    order_clauses = []
    params: Dict[str, Any] = {}
    select_extra = []

    if college and college != "all":
        where_clauses.append("college_key = %(college)s")
        params["college"] = college

    if hashtags:
        params["filter_hashtags"] = hashtags
        where_clauses.append(
            "((coalesce(hashtags_ai, ARRAY[]::text[]) && %(filter_hashtags)s::text[]) "
            "OR (coalesce(detailed_hashtags, ARRAY[]::text[]) && %(filter_hashtags)s::text[]))"
        )

    if date_from:
        try:
            params["date_from"] = datetime.fromisoformat(date_from)
        except (ValueError, TypeError) as e:
            logger.warning(f"Invalid date_from format: {date_from}, error: {e}")
            raise HTTPException(status_code=400, detail=f"Invalid date_from format: {date_from}. Expected YYYY-MM-DD")
        where_clauses.append("published_at >= %(date_from)s")

    if date_to:
        try:
            params["date_to"] = datetime.fromisoformat(date_to) + dt.timedelta(days=1)
        except (ValueError, TypeError) as e:
            logger.warning(f"Invalid date_to format: {date_to}, error: {e}")
            raise HTTPException(status_code=400, detail=f"Invalid date_to format: {date_to}. Expected YYYY-MM-DD")
        where_clauses.append("published_at < %(date_to)s")

    if my and user_keywords:
        # [수정] 사용자의 keywords를 공지의 detailed_hashtags와 비교
        where_clauses.append("(detailed_hashtags && %(user_keywords)s::text[])") 
        params["user_keywords"] = user_keywords

    # 검색 로직 (FTS + ILIKE 하이브리드)
    search_where_clauses, search_order_clauses = _build_search_clauses(
        tokens, q_raw, search_mode, op, rank, params, select_extra
    )
    where_clauses.extend(search_where_clauses)
    order_clauses.extend(search_order_clauses)

    # 기본 정렬
    if sort == "oldest":
        order_clauses.append("published_at ASC NULLS FIRST, created_at ASC")
    else:
        order_clauses.append("published_at DESC NULLS LAST, created_at DESC")

    # SQL 구성
    where_sql = " WHERE " + " AND ".join(where_clauses) if where_clauses else ""
    order_sql = " ORDER BY " + ", ".join(order_clauses) if order_clauses else ""
    select_extra_sql = ", " + ", ".join(select_extra) if select_extra else ""

    total_count = None
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            # COUNT
            if count:
                count_sql = f"SELECT COUNT(*) AS total FROM notices{where_sql}"
                cur.execute(count_sql, params)
                total_count = cur.fetchone()["total"]

            # SELECT
            params["limit"] = min(limit, 100)
            params["offset"] = offset
            
            # 중복 방지: 정렬 기준에 id 추가하여 일관된 결과 보장
            # DISTINCT ON을 사용하지 않고, 정렬 기준에 id를 추가하여 중복 방지
            order_sql_with_id = order_sql
            if order_sql and "id" not in order_sql.lower():
                order_sql_with_id = order_sql + ", id DESC"
            elif not order_sql:
                order_sql_with_id = "ORDER BY id DESC"
            
            sql = f"""
                SELECT 
                    id, college_key, title, url,
                    category_ai, start_at_ai, end_at_ai, qualification_ai, hashtags_ai,
                    detailed_hashtags, -- [추가] 세부 해시태그
                    published_at, created_at
                    {select_extra_sql}
                FROM notices
                {where_sql}
                {order_sql_with_id}
                LIMIT %(limit)s OFFSET %(offset)s
            """
            cur.execute(sql, params)
            rows = cur.fetchall()
            
            # Python 레벨에서 중복 제거 및 마감 여부 계산
            seen_ids = set()
            unique_rows = []
            now = datetime.now(timezone.utc)
            
            for row in rows:
                row_id = row.get("id")
                if row_id and row_id not in seen_ids:
                    seen_ids.add(row_id)
                    
                    # 마감 여부 계산 (일정이 추출된 공지에 대하여만)
                    start_at_ai = row.get("start_at_ai")
                    end_at_ai = row.get("end_at_ai")
                    row["is_closed"] = calculate_is_closed(start_at_ai, end_at_ai, now)
                    unique_rows.append(row)
            rows = unique_rows
    except Exception as e:
        logger.error(f"DB error searching notices: {e}")
        raise HTTPException(status_code=500, detail="Database error executing search")

    # 응답
    response = {
        "meta": {
            "search_mode": search_mode, "op": op, "rank": rank,
            "limit": params["limit"], "offset": offset, "returned": len(rows)
        },
        "items": rows
    }
    if count and total_count is not None:
        response["meta"]["total_count"] = total_count

    # 캐시 저장
    if cache_key:
        cache_ttl = 60 if q else 30
        cache_set(cache_key, response, ttl=cache_ttl)
        logger.info(f"Cached notices response for {cache_ttl}s: {cache_key[:50]}...")

    return response

@app.get("/stats")
def stats():
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT college_key, COUNT(*) AS cnt
                FROM notices GROUP BY college_key ORDER BY cnt DESC
            """)
            by_college = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS total FROM notices;")
            total = cur.fetchone()["total"]
    except Exception as e:
        logger.error(f"DB error fetching stats: {e}")
        raise HTTPException(status_code=500, detail="Database error fetching stats")
    return {"total": total, "by_college": by_college}

@app.get("/colleges")
def list_colleges():
    cache_key = "colleges_list_v1"
    cached_data = cache_get(cache_key)
    if cached_data:
        return cached_data
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT key AS college_key, name, url, color, icon FROM colleges ORDER BY name")
            rows = cur.fetchall()
        result = {"items": rows}
        cache_set(cache_key, result, ttl=3600)
        return result
    except Exception as e:
        logger.error(f"DB error fetching colleges: {e}")
        raise HTTPException(status_code=500, detail="Database error fetching colleges")

@app.get("/notices/{notice_id}")
def get_notice(notice_id: str):
    cache_key = f"notice_v1_{notice_id}"
    cached_data = cache_get(cache_key)
    if cached_data:
        return cached_data
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            # 프론트엔드가 기대하는 필드들을 모두 포함하여 조회
            # raw_text, posted_at (published_at 별칭), source_college (source_site 별칭) 추가
            cur.execute("""
              SELECT 
                n.id, 
                n.college_key, 
                n.title, 
                n.url, 
                n.body_html, 
                n.body_text,
                n.raw_text,
                n.category_ai, 
                n.start_at_ai, 
                n.end_at_ai, 
                n.qualification_ai, 
                n.hashtags_ai,
                n.detailed_hashtags,
                n.published_at,
                n.published_at AS posted_at,
                n.source_site,
                n.source_site AS source_college,
                n.created_at, 
                n.updated_at
              FROM notices n
              WHERE n.id = %s
            """, [notice_id])
            notice = cur.fetchone()
            
            # 마감 여부 계산 (일정이 추출된 공지에 대하여만)
            if notice:
                start_at_ai = notice.get("start_at_ai")
                end_at_ai = notice.get("end_at_ai")
                notice["is_closed"] = calculate_is_closed(start_at_ai, end_at_ai)
    except Exception as e:
        logger.error(f"DB error fetching notice {notice_id}: {e}")
        raise HTTPException(status_code=500, detail="Database error fetching notice")
    if not notice:
        raise HTTPException(status_code=404, detail="Notice not found")
    cache_set(cache_key, notice)
    return notice

@app.post("/apify/webhook")
@limiter.limit("30/minute")
def apify_webhook_redis(
    request: Request,
    payload: ApifyWebhookPayload = Body(...)
):
    """
    Apify webhook endpoint - Redis Queue version
    token 검증 → dataset_id 추출 → Redis 큐에 job enqueue
    """
    token = request.headers.get("x-apify-token")
    if not APIFY_WEBHOOK_TOKEN or token != APIFY_WEBHOOK_TOKEN:
        logger.warning(f"[apify] Invalid webhook token attempt")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid token")

    resource = payload.resource

    logger.info(
        "[apify] received event=%s run=%s dataset=%s task=%s",
        payload.eventType,
        resource.id if resource else None,
        resource.defaultDatasetId if resource else None,
        resource.actorTaskId if resource else None
    )

    if payload.eventType != "ACTOR.RUN.SUCCEEDED":
        return {"ok": True, "queued": False, "reason": "ignored eventType"}

    dataset_id = resource.defaultDatasetId if resource else None
    if not dataset_id:
        raise HTTPException(status_code=400, detail="defaultDatasetId missing")

    # 작업 큐 페이로드
    job = {
        "dataset_id": dataset_id,
        "source": "apify",
        "run_id": resource.id if resource else None,
        "actor_task_id": resource.actorTaskId if resource else None,
        "started_at": resource.startedAt if resource else None,
        "finished_at": resource.finishedAt if resource else None,
        "created_at": datetime.utcnow().isoformat()
    }

    # Redis 연결 보장
    global redis_client
    if not redis_client:
        if not REDIS_URL:
            logger.error("[apify] REDIS_URL not configured")
            raise HTTPException(status_code=500, detail="Redis not configured")
        try:
            redis_client = redis.from_url(REDIS_URL, decode_responses=True)
            redis_client.ping()
            logger.info("[apify] Redis reconnected")
        except Exception as e:
            logger.error(f"[apify] Redis connection failed: {e}")
            raise HTTPException(status_code=500, detail="enqueue failed")

    # 실제 enqueue
    try:
        redis_client.rpush(QUEUE_NAME, json.dumps(job))
        logger.info("[apify] enqueued dataset=%s run=%s queue=%s", dataset_id, job["run_id"], QUEUE_NAME)
        return {"ok": True, "dataset_id": dataset_id, "queued": True}
    except Exception as e:
        logger.exception("[apify] Redis enqueue failed")
        raise HTTPException(status_code=500, detail="enqueue failed")

# 13) 실시간 자격검증 엔드포인트
class UserProfile(BaseModel):
    model_config = ConfigDict(extra="ignore")  # 추가 필드 무시 (하위 호환성)
    grade: int | None = None
    major: str | None = None
    gpa: float | None = None
    lang: str | None = None  # 하위 호환성을 위해 유지
    language_scores: Dict[str, Any] | None = None  # 실제 사용되는 필드
    gender: str | None = None
    age: int | None = None
    keywords: List[str] | None = None
    military_service: str | None = None
    income_bracket: int | None = None

@app.post("/notices/{notice_id}/verify-eligibility")
def verify_eligibility_endpoint(notice_id: str, profile: UserProfile):
    """사용자 프로필을 기반으로 공지 자격요건 검증"""
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
              SELECT qualification_ai
              FROM notices
              WHERE id=%(id)s
            """, {"id": notice_id})
            row = cur.fetchone()
    except Exception as e:
        logger.error(f"Database error in verify_eligibility: {e}")
        raise HTTPException(status_code=500, detail="Database error")

    if not row:
        raise HTTPException(status_code=404, detail="notice not found")

    qa = row.get("qualification_ai") # qa는 None, str, 또는 dict일 수 있습니다.

    # [수정] 
    # 'if not qa:' 블록을 제거하고, qa의 타입을 확인하여
    # check_suitability에 항상 dict를 전달하도록 보장합니다.
    
    notice_data_for_check = {} # 기본값 = 빈 딕셔너리 (정보성 공지 처리용)
    
    if isinstance(qa, str):
        try:
            # 문자열일 경우 JSON 파싱 시도
            parsed_json = json.loads(qa)
            if isinstance(parsed_json, dict):
                notice_data_for_check = parsed_json
        except Exception:
            pass # 파싱 실패 시 빈 딕셔너리 유지
    elif isinstance(qa, dict):
        # 이미 딕셔너리인 경우 그대로 사용
        notice_data_for_check = qa
    # qa가 None인 경우, notice_data_for_check는 기본값 {} 를 유지합니다.

    try:
        # [수정] 가공된 notice_data_for_check를 전달합니다.
        # qa가 None이었으면 빈 딕셔너리 {}가 전달되어
        # comparison_logic.py의 "정보성 공지" 로직이 실행됩니다.
        result = check_suitability(profile.model_dump(), notice_data_for_check)
        return result
    
    except Exception as e:
        logger.error(f"AI verification failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Eligibility check failed")

# =========================
# 검색어 제안 API (오타 교정 + 연관 검색어)
# =========================

@app.get("/search/suggest")
def suggest_search(
    q: str = Query(..., min_length=1, description="검색어"),
    limit: int = Query(5, ge=1, le=20, description="제안 개수")
):
    """
    검색어 제안 API
    - 오타 교정: 유사한 인기 검색어 제안
    - 연관 검색어: 함께 검색된 키워드 제안
    """
    if not q or len(q.strip()) < 1:
        return {"corrections": [], "related": []}
    
    query = q.strip()
    results = {"corrections": [], "related": []}
    
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            # 1. 오타 교정: 인기 검색어에서 유사도 검색 (pg_trgm 사용)
            cur.execute("""
                SELECT 
                    keyword,
                    similarity(keyword, %s) as sim_score
                FROM popular_keywords
                WHERE similarity(keyword, %s) > 0.3
                  AND keyword != %s
                ORDER BY sim_score DESC, search_count DESC
                LIMIT %s
            """, [query, query, query, limit])
            
            corrections = cur.fetchall()
            results["corrections"] = [
                {
                    "keyword": row["keyword"],
                    "score": float(row["sim_score"]),
                    "type": "correction"
                }
                for row in corrections
            ]
            
            # 2. 연관 검색어: 검색 로그에서 함께 검색된 키워드
            cur.execute("""
                SELECT DISTINCT
                    s2.query as keyword,
                    COUNT(*) as cooccurrence
                FROM search_logs s1
                JOIN search_logs s2 ON s1.user_id = s2.user_id
                WHERE s1.query = %s
                  AND s2.query != %s
                  AND s1.created_at > NOW() - INTERVAL '30 days'
                  AND s2.created_at > NOW() - INTERVAL '30 days'
                GROUP BY s2.query
                ORDER BY cooccurrence DESC
                LIMIT %s
            """, [query, query, limit])
            
            related_from_logs = cur.fetchall()
            
            # 3. 인기 검색어 기반 연관 검색어 (검색 로그가 부족할 경우)
            if len(related_from_logs) < limit:
                # 간단한 연관 검색어 매핑 (하드코딩)
                related_keywords_map = {
                    "장학금": ["장학", "국가장학", "성적우수"],
                    "장학": ["장학금", "국가장학"],
                    "인턴십": ["인턴", "채용", "취업"],
                    "인턴": ["인턴십", "채용"],
                    "공모전": ["대회", "경진대회"],
                    "취업": ["채용", "인턴십"],
                    "채용": ["취업", "인턴십"],
                }
                
                related_hardcoded = []
                for key, values in related_keywords_map.items():
                    if query.startswith(key) or key in query:
                        related_hardcoded.extend(values)
                
                # 이미 corrections에 포함된 것은 제외
                correction_keywords = {r["keyword"] for r in results["corrections"]}
                related_hardcoded = [kw for kw in related_hardcoded if kw not in correction_keywords and kw != query]
                
                # 검색 로그 결과와 합치기
                related_keywords = {row["keyword"] for row in related_from_logs}
                for kw in related_hardcoded[:limit - len(related_from_logs)]:
                    if kw not in related_keywords:
                        related_keywords.add(kw)
                        results["related"].append({
                            "keyword": kw,
                            "type": "related"
                        })
            
            # 검색 로그 결과 추가
            for row in related_from_logs:
                if row["keyword"] not in {r["keyword"] for r in results["corrections"]}:
                    results["related"].append({
                        "keyword": row["keyword"],
                        "cooccurrence": row["cooccurrence"],
                        "type": "related"
                    })
            
            # 4. 검색 로그 기록 (비동기로 처리하는 것이 좋지만, 간단하게 동기 처리)
            # 실제 검색 실행 시에만 기록하므로 여기서는 기록하지 않음
            
    except Exception as e:
        logger.error(f"Error in search suggest: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="Search suggest temporarily unavailable")
    
    return results

@app.post("/search/log")
def log_search(
    request: Request,
    query: str = Body(..., embed=True),
    results_count: int = Body(None, embed=True),
    clicked_notice_id: str = Body(None, embed=True)
):
    """
    검색 로그 기록 (연관 검색어 분석용)
    """
    user_id = None
    try:
        auth = request.headers.get("Authorization", "")
        if auth:
            parts = auth.split()
            if len(parts) == 2 and parts[0].lower() == "bearer":
                token = parts[1]
                payload = decode_token(token)
                user_id = payload.get("sub")
    except Exception:
        pass  # 인증 실패 시 user_id는 None (익명 검색 로그)
    
    try:
        with get_conn() as conn, conn.cursor() as cur:
            # 검색 로그 기록
            cur.execute("""
                INSERT INTO search_logs (user_id, query, results_count, clicked_notice_id)
                VALUES (%s, %s, %s, %s)
            """, [user_id, query.strip(), results_count, clicked_notice_id])
            
            # 인기 검색어 업데이트 (검색 횟수 증가)
            cur.execute("""
                INSERT INTO popular_keywords (keyword, search_count, last_searched_at)
                VALUES (%s, 1, NOW())
                ON CONFLICT (keyword) 
                DO UPDATE SET 
                    search_count = popular_keywords.search_count + 1,
                    last_searched_at = NOW()
            """, [query.strip()])
            
            conn.commit()
    except Exception as e:
        logger.error(f"Error logging search: {e}", exc_info=True)
        # 로그 기록 실패해도 검색은 계속 진행
    
    return {"ok": True}

# =========================
# 알림 설정 API
# =========================

class NotificationSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True
    deadline_days: List[int] = Field(default=[3, 7], description="마감 N일 전 알림")
    categories: List[str] = Field(default_factory=list, description="알림 받을 카테고리 (빈 배열이면 전체)")
    email_notifications: bool = False
    push_notifications: bool = True

@app.get("/notifications/settings")
def get_notification_settings(user: dict = Depends(get_current_user)):
    """알림 설정 조회"""
    try:
        user_id = user["id"]
        
        with get_conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT enabled, deadline_days, categories, email_notifications, push_notifications
                FROM user_notification_settings
                WHERE user_id = %s
            """, [user_id])
            
            row = cur.fetchone()
            
            if row:
                return {
                    "enabled": row["enabled"],
                    "deadline_days": row["deadline_days"] or [3, 7],
                    "categories": row["categories"] or [],
                    "email_notifications": row["email_notifications"],
                    "push_notifications": row["push_notifications"]
                }
            else:
                # 기본값 반환
                return {
                    "enabled": True,
                    "deadline_days": [3, 7],
                    "categories": [],
                    "email_notifications": False,
                    "push_notifications": True
                }
    except Exception as e:
        logger.error(f"Error fetching notification settings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Database error")

@app.put("/notifications/settings")
def update_notification_settings(
    settings: NotificationSettings,
    user: dict = Depends(get_current_user)
):
    """알림 설정 업데이트"""
    try:
        user_id = user["id"]
        
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO user_notification_settings 
                    (user_id, enabled, deadline_days, categories, email_notifications, push_notifications)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id) 
                DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    deadline_days = EXCLUDED.deadline_days,
                    categories = EXCLUDED.categories,
                    email_notifications = EXCLUDED.email_notifications,
                    push_notifications = EXCLUDED.push_notifications,
                    updated_at = NOW()
            """, [
                user_id,
                settings.enabled,
                settings.deadline_days,
                settings.categories,
                settings.email_notifications,
                settings.push_notifications
            ])
            
            conn.commit()
            
        return {"ok": True, "message": "알림 설정이 업데이트되었습니다."}
    except Exception as e:
        logger.error(f"Error updating notification settings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Database error")