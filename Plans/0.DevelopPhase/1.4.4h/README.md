# 1.4.4h — 요약 상세도별 본문 생성 제한 시간

2026-12-23 · [이전 통합](https://github.com/parking-place/YoYackBot/commit/82f12c2ea1e3b9f10a2075920a4732564deee354) · `develop/1.4.4h` · 패키지 `1.4.4.8`

요약 본문을 생성할 때 `YOYACK_CODEX_TIMEOUT_SECONDS`를 기준으로 짧게는 1배, 길게는 2배, 자세히는 3배까지 기다린다. 기본 설정은 각각 120초, 240초, 360초다. 이 시간은 본문 생성 시도마다 따로 적용된다. 대기열과 한줄평 생성·심사 시간은 별도로 계산하므로 요청부터 게시까지는 더 걸릴 수 있다.

| 단계 | 범위 | 상태 |
|---|---|---|
| [P1](01-timeout.md) | 본문 제한 시간·검증·운영 반영 | PUSH_PENDING |

[진행 상황](STATUS.md) · [검사 목록](TEST_MATRIX.md)
