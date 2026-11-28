"""事务提交后用 PostgreSQL 唤醒对端；任务与进度游标由表持久化。"""
from sqlalchemy import func, select


def notify(session, channel: str, payload: str) -> None:
    if session.get_bind().dialect.name == "postgresql":
        session.execute(select(func.pg_notify(channel, payload)))
