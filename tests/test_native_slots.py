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


def test_short_view_with_one_new_tool_result_continues_with_tail() -> None:
    base = long_history()
    state = history("c-long", fingerprint(base), ["h1", "h2", "h3", "h4"])
    result = {"role": "tool", "tool_call_id": "c9", "content": "新结果"}
    view = [base[0], base[1], result]
    plan, picked = native_agent.plan_history_turn_multi([state], view, "acc")
    assert plan.mode == "anchor"
    assert plan.tail == [result]
    assert picked is state


def test_bridge_attaches_short_view_to_existing_conversation() -> None:
    base = [{"role": "user", "content": "把模拟数据写进本地实例"}] + [
        {"role": "tool", "tool_call_id": f"t{index}", "content": f"结果 {index}"}
        for index in range(19)
    ]
    state = history("c-long", fingerprint(base), ["h1", "h2", "h3", "h4"])
    # 一段以工具结果结尾、结果又不齐全的短片视图：续接规则都接不住
    call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"n{index}",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }
            for index in range(4)
        ],
    }
    view = [base[0], call] + [
        {"role": "tool", "tool_call_id": f"n{index}", "content": "新结果"}
        for index in range(3)
    ]
    plan, picked = native_agent.plan_history_turn_multi([state], view, "acc")
    assert plan.mode == "bridge"
    assert picked is state
    assert plan.conversation_id == "c-long"
    assert plan.tail == view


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


def test_continuation_tail_keeps_only_new_tool_result() -> None:
    base = long_history()
    covered = fingerprint(base)
    call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_new",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }
        ],
    }
    result = {"role": "tool", "tool_call_id": "call_new", "content": "新结果"}
    # 整段历史 + 新的工具结果：只把最后这条结果当文本发
    assert native_agent.continuation_tail(covered, base + [call, result]) == [
        call,
        result,
    ]
    # 末尾是历史里已有的内容（重试）：不续接
    assert native_agent.continuation_tail(covered, base) is None
    # 历史被改写：对不上且尾巴很长，交回整段重放
    edited = list(base)
    edited[2] = {"role": "tool", "tool_call_id": "c0", "content": "改过的结果"}
    assert native_agent.continuation_tail(covered, edited) is None
    # 新增内容超过上限：说明不是正常工具轮
    noisy = base + [
        {"role": "tool", "tool_call_id": f"x{i}", "content": str(i)}
        for i in range(native_agent.CONTINUATION_TAIL_LIMIT + 1)
    ]
    assert native_agent.continuation_tail(covered, noisy) is None


def test_new_short_session_does_not_inherit_old_history() -> None:
    base = long_history()
    state = history("c-long", fingerprint(base), ["h1", "h2"])
    # 新任务复用同一个会话 id：一句「你好」不能接到老会话上
    fresh = [
        {"role": "system", "content": "你是压测助手，回答尽量短。"},
        {"role": "user", "content": "你好"},
    ]
    plan, picked = native_agent.plan_history_turn_multi([state], fresh, "acc")
    assert plan.mode == "replay"
    assert picked is None


def test_continuation_tail_reaches_plan_on_tool_round() -> None:
    base = long_history()
    state = history("c-long", fingerprint(base), ["h1", "h2", "h3"])
    result = {"role": "tool", "tool_call_id": "c6", "content": "新工具结果"}
    plan, picked = native_agent.plan_history_turn_multi(
        [state], base + [result], "acc"
    )
    assert plan.mode == "anchor"
    assert plan.tail == [result]
    assert picked is state


def test_rebase_triggers_at_ratio_and_after_empty_turn() -> None:
    base = long_history()
    state = history("c-long", fingerprint(base), ["h1", "h2"])
    # 上限 1000、占比 0.875 → 875 触发
    assert native_agent.rebase_candidates([state], 1000, 0.875, "acc") == []
    state.prompt_tokens = 874
    assert native_agent.rebase_candidates([state], 1000, 0.875, "acc") == []
    state.prompt_tokens = 875
    assert native_agent.rebase_candidates([state], 1000, 0.875, "acc") == ["c-long"]
    # 占比 0 = 用户关闭裁剪，不重建
    assert native_agent.rebase_candidates([state], 1000, 0, "acc") == []
    # 上一轮返空轮：不看 token 数，直接重建
    state.prompt_tokens = 0
    state.needs_rebase = True
    assert native_agent.rebase_candidates([state], 1000, 0.875, "acc") == ["c-long"]
    # 换号后不处理别的账号的槽位
    assert native_agent.rebase_candidates([state], 1000, 0.875, "other") == []
    # 重建目标比触发线低，留出余量
    assert native_agent.REBASE_HEADROOM < 1


def test_error_rebase_only_when_near_threshold() -> None:
    """错误触发（空轮、只出思考）只在接近阈值时重建，否则只报错。"""

    base = long_history()
    state = history("c-long", fingerprint(base), ["h1"])
    state.needs_rebase = True
    # 远低于阈值：53.7 万 / 79.5 万那种情况，不重建、不总结
    state.prompt_tokens = 100
    assert native_agent.rebase_candidates([state], 1000, 0.875, "acc") == []
    # 接近阈值：照旧重建
    state.prompt_tokens = 760
    assert native_agent.rebase_candidates([state], 1000, 0.875, "acc") == ["c-long"]
    # 从没实测过 token（新会话就返空）：保持旧行为，避免反复撞空轮
    state.prompt_tokens = 0
    assert native_agent.rebase_candidates([state], 1000, 0.875, "acc") == ["c-long"]


def test_history_store_tracks_prompt_tokens_and_rebase_flag(config) -> None:
    from app.db import Database

    db = Database(config.db_path)
    db.migrate()
    store = native_agent.NativeHistoryStore(db)
    first = [{"role": "user", "content": "一"}]
    store.record("k", "c1", "a1", ["h1"], first)
    store.set_prompt_tokens("k", "c1", 830000)
    state = store.get("k")
    assert state.prompt_tokens == 830000
    store.mark_rebase("k", "c1")
    assert store.get("k").needs_rebase is True
    # 记录新一轮成功后清掉「需要重建」标记，token 数保留到实测回填
    store.record("k", "c1", "a1", ["h2"], first)
    state = store.get("k")
    assert state.needs_rebase is False
    assert state.prompt_tokens == 830000


def test_rebase_on_empty_tool_turn_errors() -> None:
    assert native_agent.should_rebase_on_error(
        "model returned reasoning but no tool call"
    )
    assert native_agent.should_rebase_on_error(
        "model returned neither text nor a tool call"
    )
    # 客户端强制 required 没调工具：是请求写法问题，不该重建
    assert not native_agent.should_rebase_on_error(
        "model did not call a required tool"
    )
    assert not native_agent.should_rebase_on_error("")
    assert not native_agent.should_rebase_on_error("native HTTP 504")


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


def test_bridge_disabled_for_implicit_conversation_key() -> None:
    """客户端没给会话 id 时不做桥接：同一个键下可能挤着好几条会话。"""

    base = [{"role": "user", "content": "把模拟数据写进本地实例"}] + [
        {"role": "tool", "tool_call_id": f"t{index}", "content": f"结果 {index}"}
        for index in range(19)
    ]
    state = history("c-long", fingerprint(base), ["h1", "h2", "h3", "h4"])
    call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"n{index}",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }
            for index in range(4)
        ],
    }
    view = [base[0], call] + [
        {"role": "tool", "tool_call_id": f"n{index}", "content": "新结果"}
        for index in range(3)
    ]
    plan, picked = native_agent.plan_history_turn_multi(
        [state], view, "acc", allow_bridge=False
    )
    assert plan.mode == "replay"
    assert picked is None
