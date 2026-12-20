# 1.4.4e 운영 적용과 복귀

1. [단건 확인 검증](../Plans/0.DevelopPhase/1.4.4e/STATUS.md) 후 후보 커밋으로 패키지 `1.4.4.5`를 빌드한다. 격리된 가상환경과 합성 DB에서 이전 설치본 → 후보 → 이전 설치본 순으로 주시 설정 유지, 미결 생성, 대조와 삭제 정리, SQLite 무결성을 확인한다.
2. 서버 checkout `f24fd61`, 패키지 `1.4.4.4`, 이전 wheel 해시, DB schema 5와 무결성을 확인한다. 설정만 백업하고 진행 중인 요청과 예약 작업을 확인한다.
3. 요약봇 서비스만 정상 중지하고 후보 checkout과 검증된 wheel을 함께 설치한다. 전용 계정의 `check-ready`를 통과한 뒤 시작한다. `health`, 작업자 시작, Gateway 연결, DB와 채널별 수집 상태를 확인한다. 프로세스 재시작 시 기존 정책으로 보존 기간을 한 번 대조한다.
4. 문제가 생기면 서비스를 중지하고 이전 checkout과 이전 wheel을 함께 복원한다. 추가 표와 트리거는 schema 5 호환이므로 운영 DB를 교체하지 않는다. 이전 버전은 시작 시 전체 대조한다. 다시 준비 검사와 운영 상태를 확인한다.

## 운영 관측

전용 journal의 `edit_worker_started`는 단건 확인 작업자 시작을 표시한다. `edit_worker_deferred`가 반복되면 저장소 접근과 작업자 상태를 확인한다. `edit_checks`는 비어 있지 않은 집계를 60초 간격으로 남긴다. 종료 시 남은 수치도 기록한다.

| 항목 | 의미 |
|---|---|
| `bot`, `webhook`, `ignored_app_update` | 제외한 새 봇·웹훅 메시지와 앱의 업데이트 |
| `missing_timestamp`, `same` | 시각이 불분명한 본문 이벤트와 저장된 본문 일치 |
| `queued`, `coalesced`, `cancelled` | 단건 예약, 중복 병합, 실시간 수정·삭제로 취소 |
| `unchanged`, `updated`, `deleted` | 조회로 확인한 결과 |
| `stale`, `deferred`, `permission`, `retry` | 오래된 응답, 연결 대기, 접근 보류, 일시 오류 |
| `fallback`, `overflow` | 반복 실패나 대기 상한 초과에 따른 전체 확인 전환 |

이 집계에는 작성자·채널·메시지 ID와 원문이 없다. 집계만으로 특정 앱의 개입을 단정할 수 없다.
