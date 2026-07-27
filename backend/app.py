# eventlet 패치 전에 ultralytics 미리 임포트 (스레드 내 circular import 방지)
import ultralytics  # noqa: F401
import cv2          # noqa: F401

import eventlet
eventlet.monkey_patch()

import os
import sys
from flask import Flask
from flask_cors import CORS
from flask_jwt_extended import JWTManager
from flask_socketio import SocketIO

from config import Config
from models.db import db

from shared import alert_queue

socketio = SocketIO(cors_allowed_origins="*", async_mode="eventlet")


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)

    # 확장 초기화
    db.init_app(app)
    CORS(app, origins=["http://localhost:3000", "http://localhost:3001", "http://localhost:3002", "http://localhost:3003"])
    JWTManager(app)
    socketio.init_app(app)

    # 라우트 등록
    from routes.cctv import cctv_bp
    from routes.logs import logs_bp
    from routes.admin import admin_bp

    app.register_blueprint(cctv_bp, url_prefix="/api/cctv")
    app.register_blueprint(logs_bp, url_prefix="/api/logs")
    app.register_blueprint(admin_bp, url_prefix="/api/admin")

    # SocketIO 이벤트 등록
    from sockets import events  # noqa: F401

    return app


app = create_app()

def _seed_admin_user():
    """.env의 ADMIN_USERNAME/ADMIN_PASSWORD로 관리자 계정 자동 생성·갱신 (자격증명을 git에 남기지 않기 위함)"""
    import bcrypt
    from models.db import db, AdminUser

    username = os.getenv("ADMIN_USERNAME")
    password = os.getenv("ADMIN_PASSWORD")
    if not username or not password:
        return

    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    user = AdminUser.query.filter_by(username=username).first()
    if user:
        user.password = hashed
    else:
        db.session.add(AdminUser(username=username, password=hashed))  # type: ignore[call-arg]
    db.session.commit()


def _auto_start_detection(flask_app):
    from models.db import db, CctvList, DetectionSession
    from routes.cctv import detection_manager, AUTO_DETECT_NAMES
    with flask_app.app_context():
        for name in AUTO_DETECT_NAMES:
            cctv = CctvList.query.filter(CctvList.name.like(f"%{name}%")).first()
            if not cctv:
                continue
            session = DetectionSession(cctv_id=cctv.id)
            db.session.add(session)
            db.session.commit()
            detection_manager.start(cctv.id, session.id, cctv.stream_url, flask_app, cctv.name)


def _alert_broadcaster():
    """socketio.sleep() 기반 폴링 — Flask-SocketIO 공식 권장 패턴"""
    print("[WS] Broadcaster 시작", flush=True)
    while True:
        socketio.sleep(0.1)          # eventlet hub에 제어 반환 (핵심)
        try:
            data = alert_queue.get_nowait()
        except Exception:
            continue                 # 데이터 없음 — 정상
        try:
            socketio.emit("alert", data, namespace="/")
            print(f"[WS] Emit 성공: type={data.get('type')}", flush=True)
        except Exception as e:
            print(f"[WS] Emit 실패: {e}", flush=True)

if __name__ == "__main__":
    import threading
    from services.scheduler import start_scheduler

    # Windows에서 ultralytics(torch CUDA 조회) 임포트 시 원인 불명의 자식 프로세스가
    # 동일 스크립트를 재실행하는 현상이 관측됨 — 부모/자식 둘 다 여기 도달하면
    # ITS API 호출·감지 세션·알림이 전부 중복 발생하므로, 파일 락으로 한쪽만 통과시킴.
    # msvcrt.locking은 OS가 파일 핸들에 직접 거는 락이라 프로세스 종료/크래시 시
    # 자동 해제됨(잔여 락파일로 인한 재기동 불가 문제 없음).
    if sys.platform == "win32":
        import msvcrt
        _lock_path = os.path.join(os.path.dirname(__file__), ".backend.lock")
        _lock_file = open(_lock_path, "a+")
        try:
            msvcrt.locking(_lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("[app] 이미 실행 중인 백엔드 인스턴스 감지(락 파일) — 중복 초기화 방지를 위해 이 프로세스는 종료합니다.", flush=True)
            raise SystemExit(0)

    with app.app_context():
        db.create_all()
        _seed_admin_user()
        start_scheduler(app)

    threading.Thread(target=_auto_start_detection, args=(app,), daemon=True).start()
    socketio.start_background_task(_alert_broadcaster)

    port = int(os.getenv("PORT", 5001))
    socketio.run(app, host="0.0.0.0", port=port, debug=False, use_reloader=False)
