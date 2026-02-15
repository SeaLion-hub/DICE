# DICE Backend

FastAPI 기반 공지/장학·취업 API. PostgreSQL, Redis, Apify, Gemini 연동.

## 배포 시 .env 설정

1. **`.env` 파일 생성**  
   `cp .env.example .env` 후 실제 값으로 채우세요.

2. **필수 변수**  
   - `DATABASE_URL`: PostgreSQL 연결 문자열  
   - `JWT_SECRET`: JWT 서명용 비밀키 (절대 기본값 `change_me` 그대로 두지 마세요)

3. **Production 시 반드시 변경**  
   - `JWT_SECRET`: 강한 랜덤 문자열로 설정  
   - `ALLOWED_ORIGINS`: 실제 프론트 도메인(쉼표 구분)  
   - `APIFY_WEBHOOK_TOKEN`: 웹훅 검증용 비밀값  
   - `ENV=production`  
   - `JWT_EXPIRES_MIN`: 60~120 권장 (production에서는 1440 초과 시 앱 기동 실패)

4. **`.env`는 저장소에 커밋하지 마세요.**  
   이미 `.gitignore`에 포함되어 있습니다.  
   커밋 전 확인: `backend/scripts/check_no_env_committed.ps1` (Windows) 또는 `backend/scripts/check_no_env_committed.sh` (Unix).

## 최초 배포 및 스키마 업데이트

마이그레이션을 순서대로 적용하려면:

```bash
cd backend
python run_migrations.py
```

이미 수동으로 017, 018 등을 적용했다면 DB의 `schema_migrations` 테이블에 해당 filename을 INSERT해 두면 스크립트가 스킵합니다.  
시딩은 마이그레이션 후: `python seed_colleges.py`

## 실행

- API 서버: `uvicorn main:app --reload --host 0.0.0.0 --port 8000`
- Redis 워커(웹훅 처리): `python redis_worker.py`
