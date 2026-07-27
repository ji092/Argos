import threading
import logging
import os
import time
import cv2
from datetime import datetime
from config import Config

logger = logging.getLogger(__name__)

# 감지 유형별 알림/저장 신뢰도 임계값
# 화재/연기는 ai_server(RT-DETR)가 이미 게이팅(≥0.30)해서 판정하므로 낮게 통과.
# carlight는 오탐 방지용 클래스라 알림 대상이 아님(무시).
CONFIDENCE_THRESHOLD = {
    "fire": 0.30,
    "smoke": 0.30,
    "stopped_vehicle": 0.7,
    "danger_stopped": 0.7,   # 임시: 정차와 동일 (본격 알림레벨/심각도는 다음 단계)
    "congestion": 0.4,
    "wrong_way": 0.6,        # confidence = -cos 이므로 COS_WRONG(-0.6)과 자연 일치
}

# 알림/저장하지 않는 결과 유형
IGNORE_TYPES = {"normal", "carlight"}

# 알림 심각도 (payload 전용 — DB 저장 안 함, type에서 유도 가능한 표시/대응용 메타데이터)
SEVERITY = {
    "fire": "emergency",
    "smoke": "emergency",
    "danger_stopped": "critical",
    "wrong_way": "critical",   # emergency는 화재/연기 전용 정책
    "stopped_vehicle": "warning",
    "congestion": "info",
}

# 알림(토스트) 스로틀 — 시간 기반 타입의 최소 발송 간격(초). 미지정 타입은 감지될 때마다 알림.
# 화재/연기도 2초 도배는 관제에 해가 되므로 60초 재알림 (긴급 심각도는 유지).
ALERT_THROTTLE = {
    "congestion": 60,
    "fire": 60,
    "smoke": 60,
}

# 에피소드형 알림 타입: 시작 시 1회 알림 + 지속 중 RE_ALERT_INTERVAL마다 재알림.
# 해제는 GRACE_FRAMES회 연속 미검출 시(순간 가림에 에피소드가 끊기지 않게 — 추적 grace와 동일 기준).
# wrong_way: 통과 차량은 1~2사이클만 화면에 있으므로 grace가 사이클별 스팸을 에피소드 1건으로 합쳐준다.
EPISODE_ALERT_TYPES = {"stopped_vehicle", "danger_stopped", "wrong_way"}
RE_ALERT_INTERVAL = 300  # 초 (5분)

# 에피소드 시작 시 1회만 스냅샷/DB 저장하는 타입 (지속 저장이 무의미하거나 저장 절약 목적)
ONSET_SAVE_TYPES = {"danger_stopped", "wrong_way"}


def _drain_and_read(cap, drain=8):
    """버퍼에 쌓인 오래된 프레임을 버리고 최신 프레임 반환.

    cap.read()를 2초마다 한 번만 호출하면 버퍼에 ~50프레임이 쌓인다.
    grab()으로 빠르게 스킵한 뒤 retrieve()로 최신 프레임만 디코딩한다.
    """
    grabbed = False
    for _ in range(drain):
        if not cap.grab():
            break
        grabbed = True
    if grabbed:
        return cap.retrieve()
    return cap.read()


class DetectionManager:
    """감지 세션을 관리하는 매니저 - 로컬 YOLO 추론"""

    DB_SAVE_INTERVAL = 60  # 초
    # 버스트 프레임쌍 간격(초). 2초 간격에선 100km/h 차량이 ~55m 이동해 프레임 간 방향 측정이 불가능하지만,
    # 150ms면 ~4.2m라 트래커가 같은 차량으로 연결할 수 있다 (변위 벡터 = 역주행 감지 준비물).
    BURST_INTERVAL = 0.15

    def __init__(self):
        self._threads: dict[int, threading.Thread] = {}
        self._running: dict[int, bool] = {}
        self._connected: dict[int, bool] = {}
        self._last_saved: dict[int, dict] = {}
        self._last_alerted: dict[int, dict] = {}
        self._episode_active: dict[int, dict] = {}  # cctv_id → {type: 에피소드 진행 중 여부}
        self._episode_clear: dict[int, dict] = {}   # cctv_id → {type: 연속 미검출 폴링 수 (해제 grace)}
        self._episode_onset: dict[int, set] = {}    # cctv_id → 이번 폴링에 시작된 타입 집합

    def start(self, cctv_id: int, session_id: int, stream_url: str, app, cctv_name: str = ""):
        if cctv_id in self._running and self._running[cctv_id]:
            logger.warning(f"이미 감지 중 (cctv_id={cctv_id})")
            return

        self._running[cctv_id] = True
        thread = threading.Thread(
            target=self._detection_loop,
            args=(cctv_id, session_id, stream_url, app, cctv_name),
            daemon=True,
        )
        self._threads[cctv_id] = thread
        thread.start()
        logger.info(f"감지 시작 (cctv_id={cctv_id}, session_id={session_id})")

    def stop(self, cctv_id: int):
        self._running[cctv_id] = False
        self._reset_detection_state(cctv_id)
        logger.info(f"감지 중지 요청 (cctv_id={cctv_id})")

    def _reset_detection_state(self, cctv_id: int):
        """추적/에피소드/스로틀 상태 초기화 — stop()과 스트림 재연결 성공 시 공용.

        (재연결 시: 끊긴 동안 폴링이 멈춰 있었으므로, 동일 track_id가 재배정되면
        dq 이력이 공백 시간을 건너뛰어 이어붙어 정지 시간으로 오인될 수 있다 → 백지에서 재적산)
        """
        from services.inference import reset_state
        reset_state(cctv_id)  # TRACK_HISTORY/CONGESTION_STREAK_COUNT/MISSING_COUNT/LATEST_BOXES 정리
        self._episode_active.pop(cctv_id, None)
        self._episode_clear.pop(cctv_id, None)
        self._episode_onset.pop(cctv_id, None)
        self._last_saved.pop(cctv_id, None)
        self._last_alerted.pop(cctv_id, None)

    RETRY_LIMIT = 10
    RETRY_PAUSE = 300

    def _fresh_stream_url(self, cctv_id: int):
        """DB에서 현재 스트림 URL을 재조회 (스케줄러가 갱신한 최신 서명 URL).

        ITS URL은 수십 분 내 만료되므로, 재연결 시 스레드 시작 시점의 URL 대신
        이걸 써야 한다. 실패 시 None (호출부가 기존 URL로 폴백).
        """
        from models.db import db, CctvList
        try:
            db.session.rollback()  # 장수 트랜잭션이 스케줄러의 커밋을 못 보는 것 방지 (새 트랜잭션으로 조회)
            cctv = CctvList.query.get(cctv_id)
            return cctv.stream_url if cctv and cctv.stream_url else None
        except Exception as e:
            logger.warning(f"스트림 URL 재조회 실패 (id={cctv_id}): {e}")
            return None

    def _detection_loop(self, cctv_id: int, session_id: int, stream_url: str, app, cctv_name: str = ""):
        from services.inference import infer_vehicle
        from services.ai_client import infer_fire_smoke_remote

        cap = cv2.VideoCapture(stream_url)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)  # 버퍼 최소화
        frame_interval = 2.0
        fail_count = 0
        reconnecting = False  # 재연결 시도 후 첫 프레임 성공을 감지하기 위한 플래그

        with app.app_context():
            while self._running.get(cctv_id, False):
                # 버스트 캡처: A(보조) → 150ms → B(주 프레임).
                # A는 트래커 연결·변위 벡터용으로만 쓰고, 이하 모든 기존 경로는 B 기준 그대로.
                ret_a, frame_a = _drain_and_read(cap)
                time.sleep(self.BURST_INTERVAL)
                ret, frame = _drain_and_read(cap)

                if not ret:
                    fail_count += 1
                    self._connected[cctv_id] = False
                    if fail_count >= self.RETRY_LIMIT:
                        logger.warning(f"스트림 {fail_count}회 실패 (id={cctv_id}) — {self.RETRY_PAUSE}초 후 재시도")
                        cap.release()
                        time.sleep(self.RETRY_PAUSE)
                        fresh_url = self._fresh_stream_url(cctv_id)
                        if fresh_url and fresh_url != stream_url:
                            logger.info(f"기존 URL 만료 추정 (id={cctv_id}) — DB 최신 URL로 교체 후 재연결")
                            stream_url = fresh_url
                        elif fresh_url:
                            logger.info(f"DB URL이 기존과 동일 (id={cctv_id}) — 같은 URL로 재연결")
                        else:
                            logger.warning(f"URL 재조회 실패 (id={cctv_id}) — 기존 URL로 재연결 시도")
                        cap = cv2.VideoCapture(stream_url)
                        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                        fail_count = 0
                        reconnecting = True
                    else:
                        time.sleep(1)
                    continue

                fail_count = 0
                self._connected[cctv_id] = True

                if reconnecting:
                    # 재연결 성공(프레임 재수신) — 끊긴 동안 얼어있던 추적/에피소드 상태를 백지화
                    reconnecting = False
                    self._reset_detection_state(cctv_id)
                    logger.info(f"스트림 재연결 성공 (id={cctv_id}) — 추적/에피소드 상태 초기화")

                try:
                    fire_result = infer_fire_smoke_remote(frame, cctv_id)  # ai_server(RT-DETR)
                    prev = frame_a if ret_a else None  # A 실패 시 이번 사이클은 단일 프레임(벡터 없음)
                    vehicle_result = infer_vehicle(frame, cctv_id, prev_frame=prev)  # 로컬 YOLO

                    # 역주행: vehicle_result의 단일 타입과 독립인 병렬 알림.
                    # confidence = 최강 후보의 -cos (방향 확신도, 완전 역방향=1.0)
                    from services.direction_map import WRONG_WAY_CANDIDATES
                    wrong_way_result = None
                    candidates = WRONG_WAY_CANDIDATES.get(cctv_id) or {}
                    if candidates:
                        conf = min(1.0, max(-c["cos"] for c in candidates.values()))
                        wrong_way_result = {"type": "wrong_way", "confidence": round(conf, 3)}

                    # 에피소드형 시작·해제 전이를 폴링당 1회 갱신 —
                    # 임계값 미달 검출은 알림/저장과 동일하게 미검출로 취급해 라이프사이클을 일치시킨다
                    active_types = set()
                    v_type = vehicle_result.get("type")
                    if v_type in EPISODE_ALERT_TYPES and \
                            vehicle_result.get("confidence", 0.0) >= CONFIDENCE_THRESHOLD.get(v_type, 0.7):
                        active_types.add(v_type)
                    if wrong_way_result and \
                            wrong_way_result["confidence"] >= CONFIDENCE_THRESHOLD["wrong_way"]:
                        active_types.add("wrong_way")
                    self._update_episodes(cctv_id, active_types)

                    for result in [fire_result, vehicle_result, wrong_way_result]:
                        if not result or result.get("type") in IGNORE_TYPES:
                            continue
                        det_type = result.get("type")
                        threshold = CONFIDENCE_THRESHOLD.get(det_type, 0.7)
                        if result.get("confidence", 0.0) >= threshold:
                            if self._should_alert(cctv_id, det_type):
                                self._emit_alert(cctv_id, result, cctv_name)
                            self._maybe_save(cctv_id, session_id, result, frame)

                except Exception as e:
                    logger.error(f"감지 루프 오류: {e}")

                # 버스트에 쓴 150ms를 빼 전체 사이클을 ~2.0초로 유지 (eventlet 패치 → sleep 동안 HTTP 처리)
                time.sleep(frame_interval - self.BURST_INTERVAL)

        cap.release()

    def _update_episodes(self, cctv_id: int, active_types: set):
        """에피소드형 타입의 시작/해제 전이 관리 (폴링당 1회 호출).

        active_types: 이번 폴링에 임계값을 통과해 성립한 에피소드형 타입 집합
        (차량 단일 타입 + 병렬 wrong_way 동시 표현 가능).
        해제는 GRACE_FRAMES회 연속 미검출 시에만 — 순간 가림(추적 grace 중)에
        에피소드가 끊겨 재시작 스냅샷/알림이 중복 발생하지 않도록 한다.
        """
        from services.inference import GRACE_FRAMES

        active = self._episode_active.setdefault(cctv_id, {})
        clear = self._episode_clear.setdefault(cctv_id, {})
        onset = self._episode_onset.setdefault(cctv_id, set())
        onset.clear()

        for etype in EPISODE_ALERT_TYPES:
            if etype in active_types:
                clear[etype] = 0
                if not active.get(etype):
                    active[etype] = True
                    onset.add(etype)
            elif active.get(etype):
                clear[etype] = clear.get(etype, 0) + 1
                if clear[etype] >= GRACE_FRAMES:
                    active.pop(etype, None)
                    clear.pop(etype, None)

    def _should_alert(self, cctv_id: int, det_type: str) -> bool:
        """에피소드형은 시작 1회 + RE_ALERT_INTERVAL마다 재알림, 그 외는 ALERT_THROTTLE 간격."""
        now = time.time()
        last = self._last_alerted.setdefault(cctv_id, {})

        if det_type in EPISODE_ALERT_TYPES:
            if det_type in self._episode_onset.get(cctv_id, set()):
                last[det_type] = now
                return True
            if now - last.get(det_type, 0) >= RE_ALERT_INTERVAL:
                last[det_type] = now
                return True
            return False

        interval = ALERT_THROTTLE.get(det_type, 0)
        if interval <= 0:
            return True
        if now - last.get(det_type, 0) < interval:
            return False
        last[det_type] = now
        return True

    def _emit_alert(self, cctv_id: int, result: dict, cctv_name: str = ""):
        from shared import alert_queue
        data = {
            "cctv_id": cctv_id,
            "cctv_name": cctv_name or f"CCTV #{cctv_id}",
            "type": result.get("type"),
            "severity": SEVERITY.get(result.get("type"), "warning"),
            "confidence": result.get("confidence", 0.0),
            "detected_at": datetime.utcnow().isoformat() + "Z",
        }
        alert_queue.put(data)
        logger.info(f"[WS] Queue에 알림 추가: type={data['type']}, cctv_id={cctv_id}")
        print(f"[WS] Queue에 알림 추가: type={data['type']}", flush=True)

    def _maybe_save(self, cctv_id: int, session_id: int, result: dict, frame):
        det_type = result.get("type")
        confidence = result.get("confidence", 0.0)
        threshold = CONFIDENCE_THRESHOLD.get(det_type, 0.7)

        if confidence < threshold:
            return

        # 원샷 저장 타입(위험정차·역주행): 에피소드 시작 폴링에만 1회 저장하고,
        # 지속 중엔 저장하지 않는다 (위험정차=저장 절약, 역주행=차량이 곧 화면을 떠나 지속 저장 무의미).
        # 에피소드 해제는 _update_episodes의 grace(연속 미검출 GRACE_FRAMES회)를 따른다.
        if det_type in ONSET_SAVE_TYPES:
            if det_type not in self._episode_onset.get(cctv_id, set()):
                return
            self._handle_detection(cctv_id, session_id, result, frame)
            return

        now = time.time()
        last = self._last_saved.setdefault(cctv_id, {})
        if now - last.get(det_type, 0) < self.DB_SAVE_INTERVAL:
            return
        last[det_type] = now
        self._handle_detection(cctv_id, session_id, result, frame)

    def _handle_detection(self, cctv_id: int, session_id: int, result: dict, frame):
        from models.db import db, DetectionLog
        from services.inference import LATEST_BOXES

        detection_type = result.get("type")
        confidence = result.get("confidence", 0.0)
        boxes = result.get("boxes") or LATEST_BOXES.get(cctv_id, [])
        snapshot_path = self._save_snapshot(frame, cctv_id, detection_type, boxes)

        log = DetectionLog(  # type: ignore[call-arg]
            cctv_id=cctv_id,
            session_id=session_id,
            type=detection_type,
            confidence=confidence,
            snapshot_path=snapshot_path,
        )
        db.session.add(log)
        db.session.commit()

    @staticmethod
    def _save_snapshot(frame, cctv_id: int, detection_type: str, boxes=None) -> str:
        os.makedirs(Config.CAPTURES_DIR, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{timestamp}_cctv{cctv_id}_{detection_type}.jpg"
        filepath = os.path.join(Config.CAPTURES_DIR, filename)

        display = frame.copy()
        for (x1, y1, x2, y2, label, conf, color) in (boxes or []):
            cv2.rectangle(display, (x1, y1), (x2, y2), color, 2)
            (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
            cv2.rectangle(display, (x1, y1 - th - 6), (x1 + tw + 6, y1), color, -1)
            cv2.putText(display, label, (x1 + 3, y1 - 3),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)

        cv2.imwrite(filepath, display)
        return filepath
