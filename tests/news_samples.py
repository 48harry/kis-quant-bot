"""뉴스 스탠스 테스트용 초안 생성기 - 유효한 스탠스·사건 dict 를 만들고 일부 항목만 바꿔 쓴다."""

from __future__ import annotations

from typing import Any, Dict


def sample_event(**over: Any) -> Dict[str, Any]:
    """유효한 사건 1건(중동 충돌: 지정학 +1·유가 +1, high/weeks/escalating/not_yet)을 만든다.

    Args:
        **over: 덮어쓸 항목 (최상위만 얕게 바꾼다 - 중첩 항목은 통째로 넘긴다).

    Returns:
        호출마다 새로 만든 사건 dict (테스트가 안쪽을 고쳐도 다른 테스트에 번지지 않는다).
    """
    event: Dict[str, Any] = {
        "id": "mideast",
        "title": "이스라엘-이란 무력 충돌 확대",
        "summary": "양측 교전이 사흘째 이어지며 호르무즈 해협 통항 우려가 커졌다.",
        "first_seen": "2026-10-21",
        "last_assessed": "2026-10-23",
        "status": "active",
        "factors": {"geopolitics": 1, "oil": 1},
        "severity": {"grade": "high", "why": "교전 당사자가 산유국이고 확전 징후가 뚜렷함"},
        "persistence": {"grade": "weeks", "why": "휴전 협상 일정이 잡히지 않음"},
        "outlook": {"grade": "escalating", "why": "추가 보복 예고"},
        "priced_in": {"grade": "not_yet", "why": "유가·방산주 반응이 아직 작음"},
        "evidence": [
            {
                "title": "Oil jumps as Mideast clashes widen",
                "source": "Reuters",
                "url": "https://example.com/reuters/mideast-clashes",
                "published_at": "2026-10-23T06:10:00+09:00",
            }
        ],
    }
    event.update(over)
    return event


def sample_stance(**over: Any) -> Dict[str, Any]:
    """유효한 스탠스 초안 1건(사건 1개, 2026-10-23 09:14:05 KST 작성)을 만든다.

    Args:
        **over: 덮어쓸 최상위 항목 (얕게 바꾼다 - 사건을 바꾸려면 `events=[sample_event(...)]`).

    Returns:
        호출마다 새로 만든 스탠스 dict.
    """
    stance: Dict[str, Any] = {
        "version": 1,
        "created_at": "2026-10-23T09:14:05+09:00",
        "source": "scheduled",
        "window": {"start": "2026-10-22T15:30:00+09:00", "end": "2026-10-23T09:13:00+09:00"},
        "summary": "중동 긴장 확대, 유가 급등. 미국 증시는 소폭 하락.",
        "events": [sample_event()],
    }
    stance.update(over)
    return stance
