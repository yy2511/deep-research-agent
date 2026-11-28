"""API 使用的持久化研究收件箱，与 Worker 的交稿封口锁同一条尝试。"""
from sqlalchemy import func, select

from dra.api.services import quotas
from dra.api.services.db_errors import database_errors
from dra.api.services.errors import Conflict, InvalidRequest, NotFound
from dra.db_tables import RunAttempt, RunMessage
from dra.queue_notifications import notify
from dra.research_input import MAX_INPUT_CHARS, validate_message


def message_payload(row: RunMessage) -> dict:
    message = {"message_id": row.message_id, "text": row.text, "revision": row.revision,
               "status": row.status, "at": row.created_at.timestamp()}
    if row.call_id is not None:
        message["call_id"] = row.call_id
    if row.reason is not None:
        message["reason"] = row.reason
    return message


def accept(db, run_id: str, message_id: str, text: str) -> dict:
    """提交成功表示写入收件箱，投递状态随 Worker 的模型请求更新。"""
    try:
        validate_message(message_id, text)
    except ValueError as exc:
        raise InvalidRequest(str(exc)) from exc

    with database_errors(), db.session() as session:
        quotas.begin_write(session)
        attempt = session.scalar(select(RunAttempt).where(RunAttempt.run_id == run_id).with_for_update())
        if attempt is None:
            raise NotFound("run 不存在")
        existing = session.scalar(select(RunMessage).where(
            RunMessage.attempt_id == attempt.id, RunMessage.message_id == message_id,
        ))
        if existing is not None:
            if existing.text != text:
                raise Conflict("重复消息 ID 对应的正文不同")
            return {"accepted": True, "message": message_payload(existing), "state": attempt.input_state}
        if attempt.status == "queued":
            raise Conflict("研究尚在排队，开始运行后可发送补充消息")
        if attempt.status != "running" or attempt.input_state != "open":
            raise Conflict("研究正在收尾或已结束，未接收新消息")

        used = session.scalar(select(func.sum(func.length(RunMessage.text))).where(
            RunMessage.attempt_id == attempt.id,
        )) or 0
        if used + len(text) > MAX_INPUT_CHARS:
            raise InvalidRequest("本次研究的补充消息已达 60000 字符上限")

        attempt.input_revision += 1
        row = RunMessage(attempt_id=attempt.id, message_id=message_id, revision=attempt.input_revision,
                         text=text, status="queued")
        session.add(row)
        session.flush()
        notify(session, "dra_tasks", f"msg:{run_id}")
        return {"accepted": True, "message": message_payload(row), "state": attempt.input_state}
