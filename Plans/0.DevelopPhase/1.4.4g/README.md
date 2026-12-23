# 1.4.4g — 요약 모델을 GPT-6.1 Terra medium으로 전환

2026-12-23 · [이전 통합](https://github.com/parking-place/YoYackBot/commit/ac2e93da4eb32eaea938999d7f35e7d3e005d7d7) · `develop/1.4.4g` · 패키지 `1.4.4.7`

일반 요약과 프리셋·사용자정의 말투 요약 모두 GPT-6.1 Terra를 쓴다. 비교 시험과 같은 조건으로 본문과 한줄평 후보는 재시도까지 `medium`, 후보 심사는 `low`로 실행한다. [속도·말투 설정](../../../docs/channel-settings.md)과 사자성어·셀프디스·안내 문구·식단 평가·주간 훈수의 모델과 강도는 유지한다.

| 단계 | 범위 | 상태 |
|---|---|---|
| [P1](01-summary.md) | 요약 모델·상태 표시·검증·운영 반영 | PUSH_PENDING |

[진행 상황](STATUS.md) · [검사 목록](TEST_MATRIX.md)
