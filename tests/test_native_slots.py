"""原生任务状态：同一会话键下的分支共存与按待回灌调用匹配。"""

from app.upstream import native_agent


def test_sessions_coexist_and_are_picked_by_pending(config) -> None:
    from app.db import Database

    db = Database(config.db_path)
    db.migrate()
    store = native_agent.NativeSessionStore(db)
    store.save(
        native_agent.NativeSession(
            conversation_key="k",
            conversation_id="c1",
            task_id="t1",
            account_id="a1",
            pending=[{"id": "c1", "name": "read_file", "arguments": "{}"}],
        )
    )
    store.save(
        native_agent.NativeSession(
            conversation_key="k",
            conversation_id="c2",
            task_id="t2",
            account_id="a1",
            pending=[{"id": "c2", "name": "search", "arguments": "{}"}],
        )
    )
    sessions = store.list("k")
    assert {item.conversation_id for item in sessions} == {"c1", "c2"}
    mine = [
        item
        for item in sessions
        if native_agent.pending_for_messages(
            item,
            [{"role": "tool", "tool_call_id": "c1", "content": "结果"}],
        )[0]
    ]
    assert [item.conversation_id for item in mine] == ["c1"]
