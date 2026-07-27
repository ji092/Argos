import logging
import numpy as np

logger = logging.getLogger(__name__)

_vehicle_models = {}   # cctv_id → 전용 YOLO 인스턴스

VEHICLE_COCO_IDS  = {2, 3, 5, 7}  # car, motorcycle, bus, truck
# 프레임 폴링 간격은 2초(detection.py의 frame_interval) → n프레임 = 간격 (n-1)개 = (n-1)×2초
STOPPED_PX        = 50             # 이 픽셀 이하 이동이면 정지로 간주
CONGESTION_FRAMES = 3              # 3프레임 = 4초 구간 관측 (일시적 감속 배제)
CONGESTION_COUNT  = 5              # 정지 차량 5대 이상 → 정체 후보
CONGESTION_STREAK = 4              # 후보가 4회 연속(≈8초) 성립해야 정체 확정
STOPPED_FRAMES    = 6              # 6프레임 = 간격 5개 = 10초 → 정차
DANGER_STOPPED_FRAMES = 91         # 91프레임 = 간격 90개 = 180초(3분) → 위험/장기 정차
GRACE_FRAMES      = 5              # 사라진 트랙 이력을 5폴링(10초)까지 유지 후 삭제 (순간 가림/미검출 대비)
TRACK_HISTORY     = {}             # cctv_id → {track_id: deque of (cx,cy,x1,y1,x2,y2,conf)}
CONGESTION_STREAK_COUNT = {}       # cctv_id → 정체 후보 연속 성립 횟수
MISSING_COUNT     = {}             # cctv_id → {track_id: 연속 미검출 횟수}

# cctv_id → [(x1,y1,x2,y2, label, conf, bgr_color), ...]
LATEST_BOXES: dict = {}

# cctv_id → {track_id: (dx, dy)} — 버스트 프레임쌍(A→B, ≈150ms) 사이 변위 벡터.
# 매 사이클 통째로 덮어씀(이력 없음). 역주행 감지 준비물 — 아직 어떤 판정에도 사용하지 않는다.
BURST_VECTORS: dict = {}


def reset_state(cctv_id: int):
    """감지 세션 종료 시 해당 CCTV의 추적/판정 상태를 전부 정리 (세션 간 잔존 이력 방지).

    방향 지도(direction_map._MAPS)는 세션 상태가 아니라 장기 학습 지식이므로 지우지 않는다.
    """
    TRACK_HISTORY.pop(cctv_id, None)
    CONGESTION_STREAK_COUNT.pop(cctv_id, None)
    MISSING_COUNT.pop(cctv_id, None)
    LATEST_BOXES.pop(cctv_id, None)
    BURST_VECTORS.pop(cctv_id, None)
    from services.direction_map import WRONG_WAY_CANDIDATES
    WRONG_WAY_CANDIDATES.pop(cctv_id, None)


def _load_vehicle_model(cctv_id: int = 0):
    if cctv_id not in _vehicle_models:
        from ultralytics import YOLO
        logger.info(f"YOLO 차량 모델 로딩 (cctv_id={cctv_id})...")
        _vehicle_models[cctv_id] = YOLO("yolov8n.pt")
    return _vehicle_models[cctv_id]


def infer_vehicle(frame_bgr: np.ndarray, cctv_id: int = 0, prev_frame: np.ndarray = None) -> dict:
    """차량 감지 — ByteTrack 기반 정체/정차 판단.

    prev_frame(버스트 A프레임, ≈150ms 이전)이 주어지면 트래커 상태를 예열하고
    시점 A 위치를 수집해 변위 벡터(BURST_VECTORS)를 산출한다. dq/grace/판정은
    B프레임(frame_bgr) 기준으로만 진행 — 사이클당 dq 1건 불변식 유지.
    """
    from collections import deque

    try:
        model = _load_vehicle_model(cctv_id)

        # A패스: 트래커 갱신 + 시점 A 위치 수집만. dq/MISSING_COUNT/LATEST_BOXES/판정에 관여 금지.
        prev_pos = {}
        if prev_frame is not None:
            res_a = model.track(prev_frame, persist=True, verbose=False, tracker="bytetrack.yaml")[0]
            boxes_a = res_a.boxes
            if boxes_a is not None and boxes_a.id is not None:
                for tid, cls, xyxy in zip(boxes_a.id, boxes_a.cls, boxes_a.xyxy):
                    if int(cls) in VEHICLE_COCO_IDS:
                        ax1, ay1, ax2, ay2 = xyxy.tolist()
                        prev_pos[int(tid)] = ((ax1 + ax2) / 2, (ay1 + ay2) / 2)

        results = model.track(frame_bgr, persist=True, verbose=False, tracker="bytetrack.yaml")[0]
        boxes = results.boxes

        # 트래킹 결과 파싱
        tracks = []
        if boxes is not None and boxes.id is not None:
            for tid, cls, conf, xyxy in zip(boxes.id, boxes.cls, boxes.conf, boxes.xyxy):
                if int(cls) in VEHICLE_COCO_IDS:
                    x1, y1, x2, y2 = xyxy.tolist()
                    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
                    tracks.append((int(tid), cx, cy, int(x1), int(y1), int(x2), int(y2), float(conf)))

        hist = TRACK_HISTORY.setdefault(cctv_id, {})
        missing = MISSING_COUNT.setdefault(cctv_id, {})

        # 사라진 트랙: 즉시 삭제 대신 GRACE_FRAMES 동안 이력 보존 (미검출 중엔 dq에 아무것도 추가 안 함)
        active_ids = {t[0] for t in tracks}
        for tid in list(hist.keys()):
            if tid not in active_ids:
                missing[tid] = missing.get(tid, 0) + 1
                if missing[tid] > GRACE_FRAMES:
                    del hist[tid]
                    del missing[tid]

        # 트랙 히스토리 업데이트 (재등장한 트랙은 미검출 카운터 리셋)
        maxlen = max(DANGER_STOPPED_FRAMES, STOPPED_FRAMES, CONGESTION_FRAMES)
        for tid, cx, cy, x1, y1, x2, y2, conf in tracks:
            missing.pop(tid, None)
            hist.setdefault(tid, deque(maxlen=maxlen)).append((cx, cy, x1, y1, x2, y2, conf))

        if not tracks:
            LATEST_BOXES.pop(cctv_id, None)
            BURST_VECTORS.pop(cctv_id, None)
            from services.direction_map import WRONG_WAY_CANDIDATES
            WRONG_WAY_CANDIDATES.pop(cctv_id, None)
            CONGESTION_STREAK_COUNT.pop(cctv_id, None)
            # 빈 프레임은 위 미검출 루프에서 이미 전 트랙의 카운터를 1 소비했다.
            # 여기서 pop하면 방금 증가분이 리셋되므로, hist가 완전히 비었을 때만 정리한다.
            if not hist:
                MISSING_COUNT.pop(cctv_id, None)
            return {"type": "normal", "confidence": 0.0}

        # 버스트 변위 벡터: 양쪽 패스에 모두 잡힌 트랙만 (B위치 − A위치). 매 사이클 통째로 갱신.
        BURST_VECTORS[cctv_id] = {
            t[0]: (t[1] - prev_pos[t[0]][0], t[2] - prev_pos[t[0]][1])
            for t in tracks if t[0] in prev_pos
        }

        # 방향 지도 학습 + 역주행 후보 산출 (산출 전용 — 기존 판정/반환에 관여하지 않음)
        try:
            from services.direction_map import update_and_check
            fh, fw = frame_bgr.shape[:2]
            update_and_check(cctv_id, BURST_VECTORS[cctv_id],
                             {t[0]: (t[1], t[2]) for t in tracks}, fw, fh)
        except Exception as e:
            logger.error(f"방향 지도 갱신 오류: {e}")

        # 이번 사이클 역주행 후보 tid — 정상(초록) 오버레이 경로에서만 WrongWay로 구분 표시.
        # Congestion/DangerStop/Stopped 라벨을 반환하는 기존 경로는 건드리지 않는다.
        from services.direction_map import WRONG_WAY_CANDIDATES as _WW
        ww_tids = set((_WW.get(cctv_id) or {}).keys())

        def _normal_boxes():
            return [
                (t[3], t[4], t[5], t[6],
                 ("WrongWay" if t[0] in ww_tids else f"#{t[0]}"),
                 t[7],
                 ((220, 0, 220) if t[0] in ww_tids else (0, 180, 60)))
                for t in tracks
            ]

        def is_stopped(dq, n):
            if len(dq) < n:
                return False
            pts = list(dq)[-n:]
            cx0, cy0 = pts[0][0], pts[0][1]
            return all(((p[0]-cx0)**2 + (p[1]-cy0)**2)**0.5 <= STOPPED_PX for p in pts[1:])

        # 정체: 관측 구간(CONGESTION_FRAMES) 정지 차량이 CONGESTION_COUNT대 이상인 상태가
        #       CONGESTION_STREAK회 연속 성립해야 확정 (순간 서행으로 깜빡이는 오탐 방지)
        # active_ids로 제한 — grace 기간 중 화면에서 사라진 트랙(유령)이 카운트에 섞이지 않게
        congested_tids = [tid for tid in active_ids if is_stopped(hist[tid], CONGESTION_FRAMES)]
        if len(congested_tids) >= CONGESTION_COUNT:
            streak = CONGESTION_STREAK_COUNT.get(cctv_id, 0) + 1
            CONGESTION_STREAK_COUNT[cctv_id] = streak

            if streak >= CONGESTION_STREAK:
                congested_set = set(congested_tids)
                stopped_tracks = [t for t in tracks if t[0] in congested_set]
                # 전체 평균 대신 정지 차량 중 최고 신뢰도 사용 (카메라가 멀어 평균이 낮은 경우 대비)
                conf = max((t[7] for t in stopped_tracks), default=0.0)
                LATEST_BOXES[cctv_id] = [
                    (t[3], t[4], t[5], t[6],
                     (f"Congestion {t[7]:.0%}" if t[0] in congested_set else f"#{t[0]}"),
                     t[7],
                     ((0, 50, 220) if t[0] in congested_set else (0, 180, 60)))
                    for t in tracks
                ]
                return {"type": "congestion", "confidence": round(conf, 3)}

            # 정체 후보이지만 지속성 미달 — 정차 검사로 새지 않도록 여기서 멈춘다
            LATEST_BOXES[cctv_id] = _normal_boxes()
            return {"type": "normal", "confidence": 0.0}

        CONGESTION_STREAK_COUNT[cctv_id] = 0

        # 위험/장기 정차: 같은 트랙이 3분(DANGER_STOPPED_FRAMES) 이상 정지 — 정차보다 더 심각하므로 먼저 검사
        for tid, dq in hist.items():
            if is_stopped(dq, DANGER_STOPPED_FRAMES):
                t = next((x for x in tracks if x[0] == tid), None)
                if t:
                    LATEST_BOXES[cctv_id] = [
                        (tt[3], tt[4], tt[5], tt[6],
                         (f"DangerStop {tt[7]:.0%}" if tt[0] == tid else f"#{tt[0]}"),
                         tt[7],
                         ((0, 0, 220) if tt[0] == tid else (0, 180, 60)))
                        for tt in tracks
                    ]
                    return {"type": "danger_stopped", "confidence": round(t[7], 3)}

        # 정차: 10초 이상(STOPPED_FRAMES) 정지 차량 존재
        for tid, dq in hist.items():
            if is_stopped(dq, STOPPED_FRAMES):
                t = next((x for x in tracks if x[0] == tid), None)
                if t:
                    LATEST_BOXES[cctv_id] = [
                        (t[3], t[4], t[5], t[6], f"Stopped {t[7]:.0%}", t[7], (0, 165, 255))
                    ]
                    return {"type": "stopped_vehicle", "confidence": round(t[7], 3)}

        # 정상: 모든 차량에 초록 박스 (역주행 후보만 WrongWay 마젠타)
        LATEST_BOXES[cctv_id] = _normal_boxes()
        return {"type": "normal", "confidence": 0.0}

    except Exception as e:
        logger.error(f"차량 추론 오류: {e}")
        return {"type": "normal", "confidence": 0.0}
