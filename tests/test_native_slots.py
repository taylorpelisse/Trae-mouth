"""多槽位服务端续聊：并行分支各自保留自己的上游会话。"""

from app.upstream import native_agent


def history(conversation: str, covered: list[dict], ids: list[str]) -> native_agent.NativeHistory:
    return native_agent.NativeHistory(
        conversation_key="key",
        conversation_id=conversation,
        account_id="acc",
        history_ids=ids,
        covered=covered,
    )


def fingerprint(messages):
    return [native_agent.message_fingerprint(item) for item in messages]


def short_view() -> list[dict]:
    return [
        {"role": "user", "content": "把模拟数据写进本地实例"},
        {"role": "assistant", "content": "先看一下网关代码"},
        {"role": "tool", "tool_call_id": "c1", "content": "gateway.py 的前 200 行"},
    ]


def long_history() -> list[dict]:
    return [
        {"role": "user", "content": "把模拟数据写进本地实例"},
        {"role": "assistant", "content": "先看一下网关代码"},
        {"role": "tool", "tool_call_id": "c0", "content": "旧的结果"},
        {"role": "user", "content": "选第三个方案"},
        {"role": "tool", "tool_call_id": "c1", "content": "目录列表"},
        {"role": "tool", "tool_call_id": "c2", "content": "配置文件"},
        {"role": "user", "content": "继续"},
        {"role": "tool", "tool_call_id": "c3", "content": "测试输出"},
        {"role": "assistant", "content": "继续做"},
        {"role": "tool", "tool_call_id": "c4", "content": "又一个结果"},
        {"role": "user", "content": "接着来"},
        {"role": "tool", "tool_call_id": "c5", "content": "最后一段结果"},
    ]


def test_bridge_attaches_short_view_to_existing_conversation() -> None:
    long = long_history()
    state = history("c-long", fingerprint(long), ["h1", "h2", "h3", "h4"])
    plan, picked = native_agent.plan_history_turn_multi(
        [state], short_view(), "acc"
    )
    # 客户端只发来 3 条视图：既不是前缀顺延，也不是结尾新提问，必须桥接
    assert plan.mode == "bridge"
    assert picked is state
    assert plan.conversation_id == "c-long"
    assert len(plan.tail) == 3


def test_bridge_rejects_unrelated_short_conversation() -> None:
    long = long_history()
    state = history("c-long", fingerprint(long), ["h1", "h2", "h3", "h4"])
    other = [
        {"role": "user", "content": "另一个完全不同的任务"},
        {"role": "assistant", "content": "好的"},
        {"role": "tool", "tool_call_id": "z1", "content": "另一段结果"},
    ]
    plan, picked = native_agent.plan_history_turn_multi([state], other, "acc")
    assert plan.mode == "replay"
    assert picked is None


def test_multi_picks_branch_with_incremental_tail() -> None:
    base = long_history()
    short = base + [{"role": "user", "content": "第二个问题"}]
    long = base + [
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "做完了"},
        {"role": "user", "content": "好"},
    ]
    short_state = history("c-short", fingerprint(short), ["s1"])
    long_state = history("c-long", fingerprint(long), ["l1", "l2"])
    plan, picked = native_agent.plan_history_turn_multi(
        [short_state, long_state], long + [{"role": "user", "content": "再来一步"}], "acc"
    )
    assert plan.mode == "incremental"
    assert plan.conversation_id == "c-long"
    assert [item["content"] for item in plan.tail] == ["再来一步"]
    assert picked is long_state


def test_branch_over_history_id_limit_is_replayed() -> None:
    base = long_history()
    state = history(
        "c-long",
        fingerprint(base),
        ["h%d" % index for index in range(native_agent.HISTORY_ID_LIMIT + 1)],
    )
    plan, picked = native_agent.plan_history_turn_multi(
        [state], base + [{"role": "user", "content": "新的"}], "acc"
    )
    assert plan.mode == "replay"
    assert picked is None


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
