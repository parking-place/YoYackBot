# 1.4.4e — 메시지 수정 단건 확인

2026-12-20 · 기준 [main 4502b06](https://github.com/parking-place/YoYackBot/commit/4502b06eed15fed466f6dee291fe865fc5c0757a) · `develop/1.4.4e` · 패키지 `1.4.4.5`

수정 시각이 불분명한 업데이트 하나가 채널의 보존 기간 전체를 다시 읽도록 만들었다. 9만 건 규모의 채널에서는 요약을 수백 쪽 동안 기다리게 된다. 이모지 확대 앱의 원문 삭제·별도 게시와 메타데이터 갱신은 재현할 시나리오다. 실제 사건의 앱이나 작성자를 특정하지 않았다.

| 단계 | 목표 | 상태 |
|---|---|---|
| [P1](01-edits.md) | 중복 생략, 단건 복구, 요약 범위 보호 | PUSH_PENDING |
| [P2](02-apply.md) | 설치·복귀 검증과 서버 적용 | PLANNED |

[계약](CONTRACT.md) · [검사](TEST_MATRIX.md) · [진행 상황](STATUS.md) · [Git 절차](../GIT_WORKFLOW.md)
