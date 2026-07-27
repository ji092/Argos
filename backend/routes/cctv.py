from flask import Blueprint, jsonify, request, Response, current_app
from models.db import db, CctvList, DetectionSession
from services.stream import StreamManager
from services.detection import DetectionManager
from datetime import datetime
import logging

logger = logging.getLogger(__name__)
cctv_bp = Blueprint("cctv", __name__)

stream_manager = StreamManager()
detection_manager = DetectionManager()

# 개발 단계에서 감지를 허용할 CCTV 이름 키워드
AUTO_DETECT_NAMES = ["서초", "[부산]경부동탄터널(부산3)"]

def _detection_allowed(cctv_name: str) -> bool:
    return any(k in cctv_name for k in AUTO_DETECT_NAMES)


@cctv_bp.route("/list", methods=["GET"])
def get_cctv_list():
    """전체 CCTV 목록 반환"""
    region = request.args.get("region")
    query = CctvList.query
    if region:
        query = query.filter_by(region=region)
    # 위도 내림차순 = 서울(북)→부산(남) 진행 방향 순
    # MySQL/TiDB는 NULLS LAST 미지원 → coord_lat IS NULL을 먼저 정렬키로 넣어 NULL을 뒤로
    cctvs = query.order_by(
        CctvList.coord_lat.is_(None),
        CctvList.coord_lat.desc(),
        CctvList.name,
    ).all()
    result = []
    for c in cctvs:
        d = c.to_dict()
        d['detecting'] = detection_manager._running.get(c.id, False)
        d['stream_connected'] = detection_manager._connected.get(c.id, False)
        d['detection_allowed'] = _detection_allowed(c.name)
        result.append(d)
    return jsonify(result)


@cctv_bp.route("/<int:cctv_id>/stream", methods=["GET"])
def stream_cctv(cctv_id):
    """MJPEG 스트리밍"""
    cctv = CctvList.query.get_or_404(cctv_id)

    def generate():
        for frame in stream_manager.get_frames(cctv_id, cctv.stream_url):
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
            )

    return Response(
        generate(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


@cctv_bp.route("/<int:cctv_id>/detection/start", methods=["POST"])
def start_detection(cctv_id):
    """감지 세션 시작"""
    cctv = CctvList.query.get_or_404(cctv_id)
    if not _detection_allowed(cctv.name):
        return jsonify({"error": "현재 개발 단계에서는 지원하지 않습니다."}), 403

    session = DetectionSession(cctv_id=cctv_id)
    db.session.add(session)
    db.session.commit()

    detection_manager.start(cctv_id, session.id, cctv.stream_url, current_app._get_current_object())
    return jsonify({"session_id": session.id, "success": True})


@cctv_bp.route("/test-alert", methods=["POST"])
def test_alert():
    """WebSocket 전체 파이프라인 테스트 (shared queue → broadcaster → socketio)"""
    from shared import alert_queue
    data = {
        "cctv_id": 0,
        "cctv_name": "테스트 CCTV",
        "type": "fire",
        "confidence": 0.99,
        "detected_at": datetime.utcnow().isoformat() + "Z",
    }
    alert_queue.put(data)
    print(f"[WS] Test alert → queue", flush=True)
    return jsonify({"success": True, "data": data})


@cctv_bp.route("/test-fire", methods=["POST"])
def test_fire_injection():
    """테스트용 인젝터: 업로드한 이미지를 실제 화재 파이프라인에 태운다.

    이미지 → ai_server(RT-DETR) 추론 → 감지 시 알림(WS) + DB 로그 + 스냅샷 저장.
    multipart/form-data: image(파일, 필수), cctv_id(기본 14=양재), cctv_name
    """
    import cv2
    import numpy as np
    from services.ai_client import infer_fire_smoke_remote
    from services.detection import CONFIDENCE_THRESHOLD, IGNORE_TYPES

    file = request.files.get("image")
    if file is None:
        return jsonify({"error": "image 파일 필요 (multipart/form-data)"}), 400

    frame = cv2.imdecode(np.frombuffer(file.read(), np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return jsonify({"error": "이미지 디코딩 실패"}), 400

    # cctv_id는 DetectionLog의 FK라 실제 존재하는 id여야 함
    cctv_id = int(request.form.get("cctv_id", 14))
    cctv_name = request.form.get("cctv_name", "인젝터 테스트")

    result = infer_fire_smoke_remote(frame, cctv_id)
    det_type = result.get("type")
    threshold = CONFIDENCE_THRESHOLD.get(det_type, 0.7)

    alerted = False
    if det_type not in IGNORE_TYPES and result.get("confidence", 0.0) >= threshold:
        detection_manager._emit_alert(cctv_id, result, cctv_name)
        detection_manager._handle_detection(cctv_id, None, result, frame)
        alerted = True

    return jsonify({
        "success": True,
        "alerted": alerted,
        "type": det_type,
        "confidence": result.get("confidence"),
        "detections": len(result.get("boxes", [])),
    })


@cctv_bp.route("/<int:cctv_id>/detection/stop", methods=["POST"])
def stop_detection(cctv_id):
    """감지 세션 종료"""
    data = request.get_json() or {}
    session_id = data.get("session_id")

    detection_manager.stop(cctv_id)

    if session_id:
        session = DetectionSession.query.get(session_id)
        if session:
            session.ended_at = datetime.utcnow()
            db.session.commit()

    return jsonify({"success": True})
