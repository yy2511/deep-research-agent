"""对话接口：按对话串查看多轮研究。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from dra.api.common import _require_valid_run_id, service_errors
from dra.api.deps import (
    READABLE_CONVERSATION,
    ConversationRunsDep,
    DatabaseDep,
    StoreDep,
    VisibleRunsDep,
)
from dra.api.services import run_views

router = APIRouter()
# 带对话编号的查看接口：属于自己或属于示例（#31、#47），示例不要求登录。
conversation_router = APIRouter(dependencies=READABLE_CONVERSATION)


@router.get("/api/conversations")
def api_conversations(visible: VisibleRunsDep, *, store: StoreDep, db: DatabaseDep = None):
    # 只用数据库里登记给当前用户的轮次汇总，多次尝试时展示 current_run_id。
    with service_errors():
        return run_views.list_conversations_view(db, store, visible)


@conversation_router.get("/api/conversations/{conversation_id}")
def api_conversation(conversation_id: str, registered: ConversationRunsDep, cursor: int = 0, *,
                     store: StoreDep, db: DatabaseDep = None):
    _require_valid_run_id(conversation_id)
    if cursor < 0:
        raise HTTPException(400, "cursor 须为非负整数")
    with service_errors():
        turns = run_views.conversation_detail_turns(db, store, conversation_id, registered)
    if not turns:
        raise HTTPException(404, "研究会话不存在")
    return {
        "conversation_id": conversation_id,
        "latest_run_id": turns[-1]["run_id"],
        "total": len(turns),
        "turns": turns[cursor:cursor + 20],
        "next_cursor": cursor + 20 if cursor + 20 < len(turns) else None,
    }
