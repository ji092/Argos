"""
화재/연기/차량등화류 탐지 서비스

모델: RT-DETRv2 (HGNetv2-L), 자체 학습 tunnel v4 (ONNX)
- 파일: ai_server/models/rtdetrv2_hgnetv2_l_tunnelv4.onnx
- 추론: onnxruntime (CUDAExecutionProvider 우선, 실패 시 CPU)
- 클래스: 0=fire(불), 1=smoke(연기), 2=carlight(차량 등화류)

입출력 (RT-DETRv2 표준 export):
- 입력  images[1,3,640,640] float32(/255), orig_target_sizes[1,2] int64 = [[w, h]]
- 출력  labels[1,300] int64, boxes[1,300,4] float32(원본좌표 xyxy), scores[1,300] float32
"""

import base64
import io
import logging
from pathlib import Path

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

CLASS_NAMES = {0: "fire", 1: "smoke", 2: "carlight"}
# 요약 type 우선순위 (위험도순): fire > smoke > carlight
CLASS_PRIORITY = ["fire", "smoke", "carlight"]

# 클래스별 신뢰도 임계값 (VLM 2차검증이 없으므로 화재/연기는 넉넉하게 = 낮게)
CONF_THRESHOLD = {
    "fire": 0.30,
    "smoke": 0.30,
    "carlight": 0.50,   # 오탐 방지용 클래스라 상대적으로 보수적
}
INPUT_SIZE = 640

MODEL_PATH = Path(__file__).parent.parent / "models" / "rtdetrv2_hgnetv2_l_tunnelv4.onnx"


class FireSmokeCarlightDetector:
    """RT-DETRv2 ONNX 기반 화재/연기/차량등화류 탐지기."""

    def __init__(self):
        self.session = None
        self.provider = None
        self.is_ready = False
        self._load_model()

    def _load_model(self):
        try:
            import onnxruntime as ort

            if not MODEL_PATH.exists():
                logger.warning(f"⚠️ 모델 파일 없음: {MODEL_PATH} — 탐지 비활성화")
                self.is_ready = True
                return

            # nvidia pip 휠(cu12: cudart/cublas/cudnn 등)에서 CUDA DLL 로드
            try:
                ort.preload_dlls()
            except Exception as e:
                logger.debug(f"preload_dlls 스킵: {e}")

            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
            logger.info(f"RT-DETR 모델 로드 중: {MODEL_PATH.name}")
            self.session = ort.InferenceSession(str(MODEL_PATH), providers=providers)
            self.provider = self.session.get_providers()[0]
            logger.info(f"✅ RT-DETR 로드 완료 (provider={self.provider})")
            if self.provider != "CUDAExecutionProvider":
                logger.warning("⚠️ GPU(CUDA) 미사용 — CPU로 추론합니다 (느림). onnxruntime-gpu / CUDA 확인 필요")
            self.is_ready = True
        except Exception as e:
            logger.warning(f"⚠️ RT-DETR 로드 실패: {e} — 탐지 비활성화")
            self.session = None
            self.is_ready = True

    def _decode_image(self, frame_b64: str) -> Image.Image:
        if "," in frame_b64:  # data URL(prefix) 대응
            frame_b64 = frame_b64.split(",", 1)[1]
        raw = base64.b64decode(frame_b64)
        return Image.open(io.BytesIO(raw)).convert("RGB")

    def predict(self, frame_b64: str) -> dict:
        """
        Returns:
            {
              "type": "fire|smoke|carlight|normal",
              "confidence": float,
              "detections": [{"type": str, "confidence": float, "bbox": [x1,y1,x2,y2]}, ...]
            }
        """
        empty = {"type": "normal", "confidence": 0.0, "detections": []}
        if self.session is None:
            return empty

        img = self._decode_image(frame_b64)
        w, h = img.size

        resized = img.resize((INPUT_SIZE, INPUT_SIZE), Image.BILINEAR)
        arr = np.asarray(resized, dtype=np.float32) / 255.0        # HWC
        arr = arr.transpose(2, 0, 1)[None]                          # [1,3,640,640]
        orig_target_sizes = np.array([[w, h]], dtype=np.int64)      # [[w, h]]

        labels, boxes, scores = self.session.run(
            None, {"images": arr, "orig_target_sizes": orig_target_sizes}
        )
        labels, boxes, scores = labels[0], boxes[0], scores[0]

        detections = []
        for lbl, box, score in zip(labels, boxes, scores):
            name = CLASS_NAMES.get(int(lbl))
            if name is None:
                continue
            if score < CONF_THRESHOLD.get(name, 0.30):
                continue
            x1, y1, x2, y2 = [int(round(v)) for v in box.tolist()]
            detections.append({"type": name, "confidence": round(float(score), 3),
                               "bbox": [x1, y1, x2, y2]})

        if not detections:
            return empty

        # 요약 type: 위험도 우선순위에서 가장 앞선 클래스, 그 클래스 중 최고 신뢰도
        present = {d["type"] for d in detections}
        summary_type = next((c for c in CLASS_PRIORITY if c in present), "normal")
        summary_conf = max((d["confidence"] for d in detections if d["type"] == summary_type),
                           default=0.0)
        return {"type": summary_type, "confidence": summary_conf, "detections": detections}
