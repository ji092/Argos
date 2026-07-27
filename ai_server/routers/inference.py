from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
import logging

logger = logging.getLogger(__name__)
router = APIRouter()


class FrameRequest(BaseModel):
    frame: str      # base64 인코딩 이미지
    cctv_id: int


class Detection(BaseModel):
    type: str            # fire / smoke / carlight
    confidence: float
    bbox: list[int]      # [x1, y1, x2, y2] (원본 이미지 좌표)


class FireResponse(BaseModel):
    type: str            # 요약: fire / smoke / carlight / normal (위험도 우선순위)
    confidence: float
    detections: list[Detection] = []


@router.post("/frame", response_model=FireResponse)
async def infer_frame(req: FrameRequest):
    """화재/연기/차량등화류 탐지 - RT-DETRv2 ONNX 모델"""
    from main import fire_detector
    if fire_detector is None:
        raise HTTPException(status_code=503, detail="화재 감지 모델이 로드되지 않았습니다.")
    try:
        result = fire_detector.predict(req.frame)
        return FireResponse(**result)
    except Exception as e:
        logger.error(f"화재 추론 오류: {e}")
        raise HTTPException(status_code=500, detail=str(e))
