import re
import requests
import logging
from config import Config

logger = logging.getLogger(__name__)

ITS_CCTV_ENDPOINT = "/cctvInfo"

# 경부고속도로 전 구간 bounding box (서울 ~ 부산)
GYEONGBU_BBOX = {
    "minX": "126.8",
    "maxX": "129.2",
    "minY": "35.0",
    "maxY": "37.6",
}


def _request_with_key(api_key: str) -> list[dict] | None:
    """주어진 키로 호출. 성공 시 원본 item 리스트, 실패(호출량 소진 포함)면 None."""
    params = {
        "apiKey": api_key,
        "type": "json",
        "cctvType": "1",   # 1: 고속도로, 2: 터널
        **GYEONGBU_BBOX,
        "getType": "json",
    }

    url = f"{Config.ITS_API_BASE_URL}{ITS_CCTV_ENDPOINT}"
    response = requests.get(url, params=params, timeout=3)
    response.raise_for_status()
    data = response.json()

    header = data.get("response", {}).get("header", {})
    result_code = str(header.get("resultCode", "")).strip()
    # 호출량 소진 등 API 자체 오류는 HTTP 200으로 오면서 header에 실패 코드가 담겨 온다.
    if header and result_code not in ("", "00", "000"):
        logger.warning(f"ITS API 오류 응답: code={result_code} msg={header.get('resultMsg')}")
        return None

    return data.get("response", {}).get("data", [])


def fetch_gyeongbu_cctv() -> list[dict]:
    keys = [k for k in (Config.ITS_API_KEY, Config.ITS_API_KEY_2)
            if k and k != "your_its_api_key_here"]
    if not keys:
        logger.warning("ITS API 키 미설정 - 샘플 데이터 사용")
        return []

    items = None
    for i, key in enumerate(keys, start=1):
        try:
            items = _request_with_key(key)
            if items is not None:
                if i > 1:
                    logger.warning(f"ITS API {i}번째 키로 대체 호출 성공")
                break
            logger.warning(f"ITS API {i}번째 키 호출량 소진 추정 — 다음 키로 재시도")
        except requests.RequestException as e:
            logger.error(f"ITS API 호출 실패 ({i}번째 키): {e}")
        except Exception as e:
            logger.error(f"ITS API 파싱 오류 ({i}번째 키): {e}")

    if items is None:
        return []

    try:
        result = []
        for item in items:
            # API 버전마다 키 대소문자가 다를 수 있어 양쪽 시도
            name = item.get("cctvname") or item.get("cctvName", "")
            if "경부선" not in name:
                continue

            stream_url = (item.get("cctvurl") or item.get("cctvUrl", "")).strip()
            location = (item.get("cctvAddress") or item.get("cctvaddress") or name)

            if not stream_url:
                continue

            # URL에서 숫자 ID 추출: http://cctvsec.ktict.co.kr/72/... → "72"
            m = re.search(r"/(\d+)/", stream_url)
            its_id = m.group(1) if m else stream_url[-10:]

            if not its_id:
                continue

            result.append({
                "its_id": its_id,
                "name": name,
                "location": location,
                "stream_url": stream_url,
                "coord_lat": item.get("coordy"),   # 위도 (경부선: 서울↑ → 부산↓)
                "coord_lng": item.get("coordx"),
            })

        logger.info(f"경부고속도로 CCTV {len(result)}개 수신")
        return result

    except Exception as e:
        logger.error(f"ITS API 파싱 오류: {e}")
        return []
