"""
DMS 태스크 일일 재시작 Lambda

- 태그(TAG_KEY=TAG_VALUE)가 붙은 DMS 복제 태스크만 대상으로 한다.
- 실행 중인 태스크는 중지 → stopped 대기 → 재시작(START_TYPE, 기본 reload-target).
- 결과를 Slack Incoming Webhook 으로 알린다.
- 테스트 이벤트로 {"dry_run": true} 를 주면 대상 목록만 조회하고 아무 작업도 하지 않는다.

환경변수
  SLACK_WEBHOOK_URL  (필수) Slack Incoming Webhook URL
  TAG_KEY            (선택) 기본값 "daily-restart"
  TAG_VALUE          (선택) 기본값 "true" (대소문자 무시)
  START_TYPE         (선택) 기본값 "reload-target"  (resume-processing 도 가능)
  POLL_INTERVAL_SEC  (선택) 기본값 15
"""

import json
import logging
import os
import time
import urllib.request

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

dms = boto3.client("dms")

TAG_KEY = os.environ.get("TAG_KEY", "daily-restart")
TAG_VALUE = os.environ.get("TAG_VALUE", "true")
START_TYPE = os.environ.get("START_TYPE", "reload-target")
POLL_INTERVAL_SEC = int(os.environ.get("POLL_INTERVAL_SEC", "15"))
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")

# 시작 요청이 가능한 상태
STARTABLE = {"stopped", "failed", "ready"}
# 중지 요청이 필요한 상태
RUNNING = {"running"}
# 중지/시작 대기 시 Lambda 종료 전에 남겨둘 여유 시간(ms): 시작 요청 + Slack 전송용
RESERVE_MS = 60_000


class TaskFailure(Exception):
    """하나 이상의 태스크 재시작이 실패했음을 알리는 예외."""


# ---------------------------------------------------------------------------
# DMS
# ---------------------------------------------------------------------------
def list_all_tasks():
    tasks = []
    paginator = dms.get_paginator("describe_replication_tasks")
    for page in paginator.paginate(WithoutSettings=True):
        tasks.extend(page["ReplicationTasks"])
    return tasks


def has_restart_tag(task_arn):
    resp = dms.list_tags_for_resource(ResourceArn=task_arn)
    for tag in resp.get("TagList", []):
        if tag.get("Key") == TAG_KEY and str(tag.get("Value", "")).strip().lower() == TAG_VALUE.lower():
            return True
    return False


def find_target_tasks():
    return [t for t in list_all_tasks() if has_restart_tag(t["ReplicationTaskArn"])]


def describe_statuses(arns):
    """{arn: status} 반환."""
    statuses = {}
    paginator = dms.get_paginator("describe_replication_tasks")
    for page in paginator.paginate(
        Filters=[{"Name": "replication-task-arn", "Values": list(arns)}],
        WithoutSettings=True,
    ):
        for t in page["ReplicationTasks"]:
            statuses[t["ReplicationTaskArn"]] = t["Status"]
    return statuses


def wait_until_stopped(arns, context):
    """arns 의 태스크가 모두 시작 가능 상태가 될 때까지 대기. {arn: 최종 status} 반환."""
    pending = set(arns)
    last = {}
    while pending:
        last.update(describe_statuses(pending))
        pending = {a for a in pending if last.get(a) not in STARTABLE}
        if not pending:
            break
        if context.get_remaining_time_in_millis() < RESERVE_MS + POLL_INTERVAL_SEC * 1000:
            logger.warning("중지 대기 시간 초과: %s", pending)
            break
        time.sleep(POLL_INTERVAL_SEC)
    return last


def start_task(arn, status):
    # 한 번도 시작하지 않은(ready) 태스크는 reload-target/resume-processing 을 쓸 수 없다.
    start_type = "start-replication" if status == "ready" else START_TYPE
    resp = dms.start_replication_task(
        ReplicationTaskArn=arn,
        StartReplicationTaskType=start_type,
    )
    return start_type, resp["ReplicationTask"]["Status"]


# ---------------------------------------------------------------------------
# Slack
# ---------------------------------------------------------------------------
def send_slack(text):
    if not SLACK_WEBHOOK_URL:
        logger.warning("SLACK_WEBHOOK_URL 미설정: Slack 전송 생략")
        return
    req = urllib.request.Request(
        SLACK_WEBHOOK_URL,
        data=json.dumps({"text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception:
        # Slack 실패가 본 작업 결과를 가리지 않도록 로그만 남긴다.
        logger.exception("Slack 전송 실패")


def build_message(results, dry_run):
    ok = [r for r in results if r["ok"]]
    ng = [r for r in results if not r["ok"]]
    if dry_run:
        head = f":mag: DMS 일일 재시작 *DRY RUN* - 대상 {len(results)}개"
    elif ng:
        head = f":x: DMS 일일 재시작 *실패 포함* - 성공 {len(ok)} / 실패 {len(ng)}"
    else:
        head = f":white_check_mark: DMS 일일 재시작 완료 - {len(ok)}개"

    lines = [head]
    if not results:
        lines.append(f"태그 `{TAG_KEY}={TAG_VALUE}` 가 붙은 태스크가 없습니다.")
    for r in results:
        mark = "•" if r["ok"] else ":warning:"
        lines.append(f"{mark} `{r['id']}` - {r['detail']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------
def lambda_handler(event, context):
    event = event or {}
    dry_run = bool(event.get("dry_run", False))

    try:
        targets = find_target_tasks()
    except Exception as e:
        logger.exception("대상 태스크 조회 실패")
        send_slack(f":x: DMS 일일 재시작 실패 - 대상 태스크 조회 오류\n```{e}```")
        raise

    logger.info("대상 태스크 %d개: %s", len(targets), [t["ReplicationTaskIdentifier"] for t in targets])
    results = []

    if dry_run:
        for t in targets:
            results.append({"id": t["ReplicationTaskIdentifier"], "ok": True, "detail": f"현재 상태 {t['Status']}"})
        send_slack(build_message(results, dry_run=True))
        return {"dry_run": True, "targets": [r["id"] for r in results]}

    ids = {t["ReplicationTaskArn"]: t["ReplicationTaskIdentifier"] for t in targets}
    initial = {t["ReplicationTaskArn"]: t["Status"] for t in targets}
    to_wait = []
    skipped = {}

    # 1) 중지 요청
    for arn, status in initial.items():
        if status in RUNNING:
            try:
                dms.stop_replication_task(ReplicationTaskArn=arn)
                to_wait.append(arn)
            except Exception as e:
                logger.exception("중지 실패: %s", ids[arn])
                skipped[arn] = f"중지 요청 실패: {e}"
        elif status in STARTABLE:
            pass
        else:
            # starting / stopping / modifying 등 전환 중인 상태는 건드리지 않는다.
            skipped[arn] = f"전환 중 상태({status})라 건너뜀"

    # 2) 중지 완료 대기
    final = dict(initial)
    if to_wait:
        final.update(wait_until_stopped(to_wait, context))

    # 3) 시작 요청
    for arn in ids:
        if arn in skipped:
            results.append({"id": ids[arn], "ok": False, "detail": skipped[arn]})
            continue
        status = final.get(arn)
        if status not in STARTABLE:
            results.append({"id": ids[arn], "ok": False, "detail": f"중지 대기 시간 초과(현재 {status})"})
            continue
        try:
            start_type, new_status = start_task(arn, status)
            results.append({
                "id": ids[arn],
                "ok": True,
                "detail": f"{initial[arn]} → 시작 요청({start_type}), 상태 {new_status}",
            })
        except Exception as e:
            logger.exception("시작 실패: %s", ids[arn])
            results.append({"id": ids[arn], "ok": False, "detail": f"시작 요청 실패: {e}"})

    send_slack(build_message(results, dry_run=False))
    logger.info("결과: %s", json.dumps(results, ensure_ascii=False))

    failed = [r["id"] for r in results if not r["ok"]]
    if failed:
        raise TaskFailure(f"재시작 실패 태스크: {failed}")
    return {"restarted": [r["id"] for r in results]}
