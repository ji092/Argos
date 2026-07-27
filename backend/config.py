import os
from dotenv import load_dotenv

load_dotenv()


def _get_db_uri():
    # TiDB (MySQL 호환) 전용
    from urllib.parse import quote_plus
    host = os.getenv("TIDB_HOST")
    if not host:
        raise RuntimeError("TIDB_HOST가 설정되지 않았습니다. .env에 TIDB_* 값을 채워주세요.")
    user = os.getenv("TIDB_USER", "")
    pwd = quote_plus(os.getenv("TIDB_PASSWORD", ""))
    port = os.getenv("TIDB_PORT", "4000")
    dbname = os.getenv("TIDB_DB", "test")
    return f"mysql+pymysql://{user}:{pwd}@{host}:{port}/{dbname}"


def _get_engine_options():
    # TiDB Serverless는 TLS 필수 + 유휴 연결을 끊으므로 pool 재활용/헬스체크 필요
    import certifi
    return {
        "pool_recycle": 300,
        "pool_pre_ping": True,
        "connect_args": {"ssl": {"ca": certifi.where()}},
    }


class Config:
    # Flask
    SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "dev-secret-key")
    DEBUG = os.getenv("FLASK_DEBUG", "False").lower() == "true"

    # DB (TiDB / MySQL 호환, SQLAlchemy)
    SQLALCHEMY_DATABASE_URI = _get_db_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = _get_engine_options()

    # FastAPI AI 서버
    FASTAPI_URL = os.getenv("FASTAPI_URL", "http://localhost:8000")

    # ITS API
    ITS_API_KEY = os.getenv("ITS_API_KEY", "")
    ITS_API_KEY_2 = os.getenv("ITS_API_KEY_2", "")  # 1번 키 호출량 소진 시 대체 사용
    ITS_API_BASE_URL = os.getenv("ITS_API_BASE_URL", "https://openapi.its.go.kr")
    ITS_REGION = os.getenv("ITS_REGION", "서울,경기도").split(",")
    ITS_REFRESH_INTERVAL = int(os.getenv("ITS_REFRESH_INTERVAL", "120"))

    # JWT
    JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "jwt-secret-key")
    JWT_ACCESS_TOKEN_EXPIRES = 3600  # 1시간

    # 캡처 이미지 저장 경로
    CAPTURES_DIR = os.getenv("CAPTURES_DIR", os.path.join(os.path.dirname(__file__), "captures"))

    CORS_ORIGINS = ["http://localhost:3000", "http://localhost:3001",
                    "http://localhost:3002", "http://localhost:3003", "http://react:3000"]
