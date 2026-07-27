"""
ai_server(RT-DETRv2 ONNX) 호출 클라이언트

화재/연기/차량등화류 탐지는 backend에서 직접 하지 않고 ai_server의
`POST /inference/frame` (base64 프레임)로 위임한다. (투트랙: 차량은 backend 로컬 YOLO)

ai_server 응답: {type, confidence, detections:[{type, confidence, bbox:[x1,y1,x2,y2]}]}
→ backend가 쓰는 형태 {type, confidence, boxes:[(x1,y1,x2,y2,label,conf,bgr)]}로 변환해 반환.
"""

import base64
import logging

import cv2
import requests
from config import Config

logger = logging.getLogger(__name__)

_TIMEOUT = 8  # 초 (ai_server 추론 + 네트워크)

# 스냅샷 오버레이용 BGR 색 (OpenCV)
_BOX_COLOR = {
    "fire": (0, 30, 220),      # 빨강
    "smoke": (150, 150, 150),  # 회색
    "carlight": (60, 200, 60), # 초록
}

_NORMAL = {"type": "normal", "confidence": 0.0, "boxes": []}


def infer_fire_smoke_remote(frame_bgr, cctv_id: int) -> dict:
    """프레임을 ai_server로 보내 화재/연기 판정을 받는다. 실패 시 안전하게 normal."""
    ok, buf = cv2.imencode(".jpg", frame_bgr)
    if not ok:
        logger.warning("프레임 JPEG 인코딩 실패")
        return dict(_NORMAL)
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")

    url = f"{Config.FASTAPI_URL}/inference/frame"
    try:
        resp = requests.post(url, json={"frame": b64, "cctv_id": cctv_id}, timeout=_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        logger.warning(f"ai_server 호출 실패({url}): {e} — normal 처리")
        return dict(_NORMAL)

    boxes = []
    for d in data.get("detections", []):
        x1, y1, x2, y2 = d.get("bbox", [0, 0, 0, 0])
        label = f'{d.get("type")} {d.get("confidence", 0):.0%}'
        color = _BOX_COLOR.get(d.get("type"), (0, 200, 220))
        boxes.append((int(x1), int(y1), int(x2), int(y2), label, d.get("confidence", 0.0), color))

    return {
        "type": data.get("type", "normal"),
        "confidence": data.get("confidence", 0.0),
        "boxes": boxes,
    }
