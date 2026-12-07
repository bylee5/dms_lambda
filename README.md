# DMS 태스크 일일 재시작 Lambda

매일 KST 03:00에 태그 `daily-restart=true`가 붙은 DMS 복제 태스크만 재시작(`reload-target`)하고, 결과를 Slack으로 알립니다.

## 동작

1. 모든 DMS 태스크 중 태그 `daily-restart=true`인 태스크를 찾습니다 (값은 대소문자 무시).
2. `running` 태스크는 중지 요청 후 `stopped`가 될 때까지 기다립니다 (15초 간격 확인).
3. 각 태스크를 `reload-target`으로 시작합니다.
   - 한 번도 실행한 적 없는 `ready` 태스크는 `start-replication`으로 시작합니다.
   - `starting`, `stopping`, `modifying` 같이 상태가 바뀌는 중인 태스크는 건너뛰고 실패로 보고합니다.
4. 결과를 Slack에 한 번에 보냅니다. 실패가 하나라도 있으면 Lambda를 Error로 끝냅니다.

> ⚠️ `reload-target`은 태스크의 TargetTablePrepMode 설정에 따라 타깃 테이블을 DROP 또는 TRUNCATE한 뒤 전체를 다시 적재합니다.  

## 파일

| 파일 | 설명 |
|---|---|
| `lambda_function.py` | Lambda 코드 (외부 라이브러리 없음) |
| `iam_policy.json` | 실행 역할에 추가할 인라인 정책 |

## IAM 권한

권한은 세 군데에 나뉘어 있습니다.

| 구분 | 누가 사용 | 설정 방법 |
|---|---|---|
| ① Lambda 실행 역할 | Lambda 함수 | 로그 권한은 자동, **DMS 권한은 직접 추가** |
| ② 리소스 기반 정책 | EventBridge | 트리거 추가 시 자동 |
| ③ 배포자 IAM 권한 | 콘솔에서 배포하는 사람 | 관리자가 아니면 필요 |

### ① Lambda 실행 역할

Lambda 함수가 실행될 때 쓰는 권한입니다.

**로그 권한**: 함수 생성 시 "기본 역할 새로 생성"을 고르면 자동으로 붙습니다.

| 권한 | 용도 |
|---|---|
| `logs:CreateLogGroup`, `logs:CreateLogStream`, `logs:PutLogEvents` | CloudWatch Logs 기록 |

**DMS 권한**: [`iam_policy.json`](iam_policy.json)을 인라인 정책으로 직접 추가합니다 (배포 순서 3단계).

| 권한 | 용도 |
|---|---|
| `dms:DescribeReplicationTasks` | 태스크 목록과 상태 조회 |
| `dms:ListTagsForResource` | `daily-restart` 태그 확인 |
| `dms:StopReplicationTask` | 태스크 중지 |
| `dms:StartReplicationTask` | 태스크 시작 (reload-target) |

Slack Webhook URL은 환경변수에 넣고 Lambda를 VPC 밖에 두기 때문에, Secrets Manager 권한이나 VPC 관련 권한은 필요 없습니다.

### ② 리소스 기반 정책 (EventBridge → Lambda 호출)

- Lambda 콘솔에서 **트리거 추가**로 EventBridge 규칙을 만들면 자동으로 추가됩니다.
- 확인 위치: Lambda → 구성 → 권한 → 리소스 기반 정책 (`events.amazonaws.com`에 `lambda:InvokeFunction` 허용)
- 스케줄 시간이 지났는데 Lambda가 실행되지 않으면 이 정책이 있는지 먼저 확인하세요.

### ③ 배포자 IAM 권한

콘솔에서 이 구성을 만들고 운영하는 사람에게 필요한 권한입니다. 관리자 권한이 있으면 신경 쓰지 않아도 됩니다.

| 작업 | 필요한 권한 |
|---|---|
| Lambda 생성, 수정, 테스트 | `lambda:CreateFunction`, `lambda:UpdateFunctionCode`, `lambda:UpdateFunctionConfiguration`, `lambda:GetFunction`, `lambda:ListFunctions`, `lambda:InvokeFunction` |
| 비동기 재시도 0 설정 | `lambda:PutFunctionEventInvokeConfig` |
| 트리거 추가 | `lambda:AddPermission`, `events:PutRule`, `events:PutTargets`, `events:DescribeRule` |
| 규칙 활성화, 비활성화 | `events:EnableRule`, `events:DisableRule` |
| 실행 역할 생성, 정책 추가 | `iam:CreateRole`, `iam:CreatePolicy`, `iam:AttachRolePolicy`, `iam:PutRolePolicy`, `iam:GetRole` |
| Lambda에 역할 연결 | `iam:PassRole` (대상: 위 실행 역할) |
| DMS 태그 관리 | `dms:AddTagsToResource`, `dms:RemoveTagsFromResource`, `dms:ListTagsForResource` |
| 로그 확인 | `logs:DescribeLogStreams`, `logs:GetLogEvents`, `logs:FilterLogEvents` |

> `iam:PassRole`은 빠뜨리기 쉽습니다. 없으면 Lambda에 실행 역할을 연결하는 단계에서 권한 오류가 납니다.

## 콘솔 배포 순서

### 1. Lambda 함수 생성
- Lambda → 함수 생성 → 새로 작성
  - 런타임: **Python 3.12**
  - 실행 역할: 기본 역할 새로 생성 (CloudWatch Logs 권한 포함)
- **VPC 설정은 하지 않습니다** (DMS API와 Slack을 인터넷으로 호출합니다).

### 2. 코드 붙여넣기
- 코드 탭 → `lambda_function.py` 내용을 전부 붙여넣고 → **Deploy**

### 3. 실행 역할에 권한 추가
- 구성 → 권한 → 역할 이름 클릭 → IAM 화면
- 권한 추가 → 인라인 정책 생성 → JSON → `iam_policy.json` 내용 붙여넣기 → 저장

### 4. 환경변수
구성 → 환경 변수:

| 키 | 값 | 필수 |
|---|---|---|
| `SLACK_WEBHOOK_URL` | `https://hooks.slack.com/services/...` | ✅ |
| `TAG_KEY` | 기본값 `daily-restart` | |
| `TAG_VALUE` | 기본값 `true` | |
| `START_TYPE` | 기본값 `reload-target` | |
| `POLL_INTERVAL_SEC` | 기본값 `15` | |

### 5. 일반 구성
- 구성 → 일반 구성 → 편집
  - 제한 시간: **15분 0초**
  - 메모리: 128MB로 충분합니다

### 6. 비동기 호출 재시도 끄기 (중요)
- 구성 → 비동기식 호출 → 편집
  - 재시도 횟수: **0**
  - 이벤트 최대 기간: 기본값

실패했을 때 자동 재시도로 태스크가 다시 중지되거나 시작되는 것을 막기 위한 설정입니다.

### 7. DMS 태스크에 태그 달기
- DMS → 데이터베이스 마이그레이션 태스크 → 대상 태스크 → 태그 탭 → 태그 관리
  - 키 `daily-restart`, 값 `true`
- 대상에서 빼려면 태그를 삭제하거나 값을 `false`로 바꾸면 됩니다.

### 8. 테스트 (DRY RUN)
- 테스트 탭 → 이벤트 JSON:
  ```json
  { "dry_run": true }
  ```
- 대상 태스크 목록과 현재 상태만 Slack에 보냅니다. **태스크는 중지하거나 시작하지 않습니다.**
- 목록이 맞는지 확인한 뒤 다음 단계로 넘어갑니다.

### 9. 스케줄 트리거 추가
- 함수 개요 → **트리거 추가** → **EventBridge (CloudWatch Events)**
  - 새 규칙 생성
  - 규칙 이름: `dms-daily-restart`
  - 규칙 유형: **예약 표현식**
  - 예약 표현식: `cron(0 18 * * ? *)`

EventBridge Rule은 **UTC 기준**입니다. UTC 18:00은 한국 시간 다음 날 03:00입니다.

## Slack 알림 메시지 예시

태스크 이름은 예시이며, 실제 Slack 화면과 모양이 조금 다를 수 있습니다.

### 1. 전부 성공

![전부 성공](docs/images/slack-success.png)

### 2. 일부 실패

중지 대기 시간 초과, 전환 중 상태로 건너뜀, 시작 요청 실패가 섞인 경우입니다.

![일부 실패](docs/images/slack-partial-failure.png)

### 3. 테스트 실행 (`{"dry_run": true}`)

![DRY RUN](docs/images/slack-dry-run.png)

### 4. 태그 붙은 태스크가 없을 때

![대상 없음](docs/images/slack-no-target.png)

### 5. 태스크 목록 조회 실패 (권한 오류 등)

![조회 실패](docs/images/slack-list-error.png)

"상태 starting"은 시작 요청 직후의 상태입니다. 이후 `running`이 되는지나 적재 완료 여부는 Lambda가 기다리지 않으니 DMS 콘솔에서 확인하세요.

## 운영

- **실행 로그**: CloudWatch Logs `/aws/lambda/<함수이름>`
- **수동 즉시 실행**: 테스트 탭에서 빈 이벤트 `{}`로 실행합니다. 실제로 재시작되니 주의하세요.
- **일시 중단**: EventBridge → 규칙 → `dms-daily-restart` → 비활성화
- **선택 사항**: 타임아웃처럼 코드가 Slack을 보내지 못하고 끝나는 경우까지 알림을 받으려면 CloudWatch 알람(Lambda `Errors` ≥ 1) → SNS → AWS Chatbot → Slack을 추가하세요.
