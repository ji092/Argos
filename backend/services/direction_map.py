"""
자가학습 방향 지도 + 역주행 후보 판정 (산출 전용)

버스트 변위 벡터(inference.BURST_VECTORS)로 화면 격자 셀별 지배 진행방향을 EMA로 학습한다.
정상 교통(99.9%)의 통계적 다수가 곧 캘리브레이션이므로 카메라별 수동 설정이 필요 없고,
PTZ 등 앵글 변화도 EMA 드리프트로 자가 복원된다.

이 단계에서는 감지 타입/알림/에피소드에 연결하지 않는다 —
WRONG_WAY_CANDIDATES 산출과 WARNING 로그까지만 (배선은 다음 단계).
"""

import json
import logging
import math
import os
import time

logger = logging.getLogger(__name__)

GRID_COLS   = 8      # 화면 가로 격자 수
GRID_ROWS   = 6      # 화면 세로 격자 수
ALPHA       = 0.05   # EMA 갱신률 — 낮을수록 안정적, 앵글 변화 후 재수렴은 느림
MIN_FLOW_PX = 15     # 이 미만 변위(150ms 기준)는 정지/지터 — 방향 정보 없음 (정체가 지도를 오염시키지 않게)
MIN_SAMPLES = 50     # 셀 워밍업 최소 표본 수 — 미달 셀은 판정 제외
BOUNDARY_MIN_SAMPLES = 20  # 경계 셀 판정 시 이웃 셀에 요구하는 최소 표본 — MIN_SAMPLES보다 낮게 잡아
                           # 이웃이 아직 완전히 워밍업되지 않았다는 이유로 경계 완화(둔감화)가 꺼지는 걸 방지
MIN_EMA_MAG = 0.3    # ema 벡터 크기 하한 — 거의 0이면 일관 방향이 없는 셀(양방향 겹침 등), 판정 제외
COS_WRONG   = -0.6   # 지배방향과 코사인이 이 이하(≈127° 이상 반대)면 역주행 후보
BOUNDARY_COS = -0.5   # 같은 행의 좌우 인접 셀끼리 이 이하로 반대 방향이면 중앙선 경계(첫차로)로 판단
COS_WRONG_BOUNDARY = -0.85  # 경계 셀은 역주행 판정을 더 엄격하게(둔감하게) — 차선변경/좌회전 잔상 오탐 방지
SAVE_INTERVAL = 300  # 초 — 지도 파일 저장 최소 간격
COUNT_CAP   = 10000  # sample_count 상한 (무한 증가 방지)

MAP_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "direction_maps.json")

# cctv_id → {(col,row): (ema_dx, ema_dy, sample_count)}  (파일에는 "col,row" 문자열 키로 저장)
_MAPS: dict = {}
_last_saved = 0.0

# cctv_id → {tid: {"cos":…, "speed_px":…, "cell":(col,row)}} — BURST_VECTORS처럼 매 사이클 덮어씀
WRONG_WAY_CANDIDATES: dict = {}


def _load():
    global _MAPS
    try:
        if os.path.exists(MAP_PATH):
            with open(MAP_PATH, encoding="utf-8") as f:
                raw = json.load(f)
            _MAPS = {
                int(cid): {tuple(int(v) for v in key.split(",")): tuple(vals)
                           for key, vals in cells.items()}
                for cid, cells in raw.items()
            }
            logger.info(f"방향 지도 로드: CCTV {len(_MAPS)}개 ({MAP_PATH})")
    except Exception as e:
        logger.warning(f"방향 지도 로드 실패 — 빈 지도로 시작: {e}")
        _MAPS = {}


def _maybe_save():
    """SAVE_INTERVAL마다 원자적으로 저장 (temp에 쓴 뒤 rename)."""
    global _last_saved
    now = time.time()
    if now - _last_saved < SAVE_INTERVAL:
        return
    _last_saved = now
    try:
        os.makedirs(os.path.dirname(MAP_PATH), exist_ok=True)
        raw = {
            str(cid): {f"{c[0]},{c[1]}": list(vals) for c, vals in cells.items()}
            for cid, cells in _MAPS.items()
        }
        tmp = MAP_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f)
        os.replace(tmp, MAP_PATH)
    except Exception as e:
        logger.warning(f"방향 지도 저장 실패: {e}")


def _is_boundary_cell(cells: dict, cell: tuple, ema_dx: float, ema_dy: float, mag: float) -> bool:
    """진짜 중앙선 경계 셀인지 판정 — "한쪽 이웃만 반대"인 경우만 경계로 인정.

    예) 상행상행|하행하행하행 → 첫 하행은 좌(반대)·우(같음)이라 자기 구역(하행 무리) 소속의
        진짜 경계 셀 → 둔감화 대상.
    예) 상행하행상행|하행하행하행 → 왼쪽 첫 하행은 좌우 모두 상행(양쪽 다 반대) →
        주변 어디에도 속하지 않는 고립된 셀 → 진짜 역주행 후보이므로 둔감화하면 안 됨.
    양쪽 다 같은 방향(이웃 없음 포함)이면 애초에 중앙선과 무관 → 둔감화 불필요.
    """
    col, row = cell

    def _cos_to(ncell):
        neighbor = cells.get(ncell)
        if not neighbor:
            return None
        ndx, ndy, ncount = neighbor
        nmag = math.hypot(ndx, ndy)
        if ncount < BOUNDARY_MIN_SAMPLES or nmag < MIN_EMA_MAG:
            return None
        return (ema_dx * ndx + ema_dy * ndy) / (mag * nmag)

    left_cos = _cos_to((col - 1, row))
    right_cos = _cos_to((col + 1, row))
    left_opposite = left_cos is not None and left_cos <= BOUNDARY_COS
    right_opposite = right_cos is not None and right_cos <= BOUNDARY_COS
    left_same = left_cos is not None and not left_opposite
    right_same = right_cos is not None and not right_opposite

    return (left_opposite and right_same) or (right_opposite and left_same)


def update_and_check(cctv_id: int, vectors: dict, positions: dict, frame_w: int, frame_h: int):
    """한 사이클의 버스트 벡터로 ① 지도 학습 → ② 역주행 후보 판정.

    vectors:   {tid: (dx, dy)}  — inference.BURST_VECTORS[cctv_id]
    positions: {tid: (cx, cy)}  — B프레임 기준 차량 중심좌표
    반환값 없음 — WRONG_WAY_CANDIDATES[cctv_id] 갱신과 WARNING 로그만.
    """
    cells = _MAPS.setdefault(cctv_id, {})
    candidates = {}

    # ① 학습: 유효 흐름(MIN_FLOW_PX 이상)만 단위벡터로 EMA 갱신
    flows = []  # (tid, cell, ux, uy, speed)
    for tid, (dx, dy) in vectors.items():
        speed = math.hypot(dx, dy)
        if speed < MIN_FLOW_PX:
            continue
        pos = positions.get(tid)
        if pos is None:
            continue
        col = min(GRID_COLS - 1, max(0, int(pos[0] / frame_w * GRID_COLS)))
        row = min(GRID_ROWS - 1, max(0, int(pos[1] / frame_h * GRID_ROWS)))
        ux, uy = dx / speed, dy / speed
        flows.append((tid, (col, row), ux, uy, speed))

        ema_dx, ema_dy, count = cells.get((col, row), (0.0, 0.0, 0))
        cells[(col, row)] = (
            (1 - ALPHA) * ema_dx + ALPHA * ux,
            (1 - ALPHA) * ema_dy + ALPHA * uy,
            min(count + 1, COUNT_CAP),
        )

    # ② 판정: 워밍업된(표본 충분 + 일관 방향) 셀에서만, 지배방향과 강하게 반대면 후보
    # 경계 셀(같은 행의 좌우 인접 셀이 반대 방향 = 중앙선 근처 첫차로 추정)은 더 엄격한 임계값 적용
    for tid, cell, ux, uy, speed in flows:
        ema_dx, ema_dy, count = cells[cell]
        mag = math.hypot(ema_dx, ema_dy)
        if count < MIN_SAMPLES or mag < MIN_EMA_MAG:
            continue
        cos = (ux * ema_dx + uy * ema_dy) / mag
        threshold = COS_WRONG_BOUNDARY if _is_boundary_cell(cells, cell, ema_dx, ema_dy, mag) else COS_WRONG
        if cos <= threshold:
            candidates[tid] = {"cos": round(cos, 3), "speed_px": round(speed, 1), "cell": cell}
            logger.warning(
                f"역주행 후보 (cctv={cctv_id}, tid={tid}) cos={cos:.2f} threshold={threshold} "
                f"speed={speed:.0f}px cell={cell}"
            )

    WRONG_WAY_CANDIDATES[cctv_id] = candidates
    if flows:
        _maybe_save()


_load()
