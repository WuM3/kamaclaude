from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from kama_claude.core.session.model import Session
from kama_claude.core.session.store import SessionStore


# 功能：验证 SessionStore 初始化时自动创建 sessions 根目录
# 设计：传入 tmp_path 下不存在的目录，断言目录被创建，覆盖首次启动 daemon 的冷路径
def test_store_creates_root(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    SessionStore(root)
    assert root.exists()


# 功能：验证 session meta 写入后能完整读回
# 设计：构造含 run_ids 的 Session，经过 JSON 文件往返后断言字段保持，覆盖 meta.json 的持久化契约
def test_meta_roundtrip(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session = Session(
        id="sess-1",
        mode="chat",
        status="waiting_for_input",
        title="hello",
        created_at="t1",
        updated_at="t2",
        run_ids=["run-1"],
    )
    store.write_meta(session)
    loaded = store.read_meta("sess-1")
    assert loaded == session


# 功能：验证含 tool_use/tool_result block 的 thread 消息能按 Anthropic 格式读回
# 设计：追加 assistant tool_use 和 user tool_result，读取时应剥离 ts/run_id，只保留 API messages 所需字段
def test_thread_message_roundtrip_with_tool_blocks(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", "read file")
    store.append_message(
        "sess-1",
        "assistant",
        [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "x"}}],
        run_id="run-1",
    )
    store.append_message(
        "sess-1",
        "user",
        [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
        run_id="run-1",
    )

    messages = store.read_messages("sess-1")
    assert messages == [
        {"role": "user", "content": "read file"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "x"}}
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
        },
    ]


# 功能：验证 thread 尾部孤儿 tool_use 会被裁掉
# 设计：构造一条未配对 tool_result 的 assistant tool_use，读取时只返回最后一次配平之前的消息，避免 API 报 messages.invalid
def test_read_messages_trims_orphan_tool_use_tail(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", "hello")
    store.append_message(
        "sess-1",
        "assistant",
        [{"type": "tool_use", "id": "orphan", "name": "read_file", "input": {}}],
        run_id="run-1",
    )
    assert store.read_messages("sess-1") == [{"role": "user", "content": "hello"}]


# 功能：验证 notes.md 不存在时读为空，追加笔记后能读到内容和 run_id
# 设计：先读空状态再追加，覆盖 chat 第一轮前和 note_save 调用后的两个关键状态
def test_notes_read_and_append(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    assert store.read_notes("sess-1") == ""
    store.append_note("sess-1", "Python 3.12", "run-1")
    notes = store.read_notes("sess-1")
    assert "Python 3.12" in notes
    assert "run-1" in notes


# 功能：中断工具调用后再发送消息时，读取历史不会丢掉新的用户目标
# 设计：保留原始日志中的孤儿调用，再追加正常消息，检查返回给模型的历史仅跳过不完整交换
def test_new_user_message_survives_interrupted_tool_exchange(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", "旧目标")
    store.append_message("sess-1", "assistant", [
        {"type": "tool_use", "id": "unfinished", "name": "bash", "input": {}},
    ])
    store.append_message("sess-1", "user", "新的目标")
    assert store.read_messages("sess-1") == [
        {"role": "user", "content": "旧目标"},
        {"role": "user", "content": "新的目标"},
    ]


@pytest.mark.parametrize("result_ids", [["t1"], ["t1", "t1"], ["t1", "other"], []])
def test_incomplete_tool_batch_is_skipped_atomically(
    tmp_path: Path, result_ids: list[str],
) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", "旧目标")
    store.append_message("sess-1", "assistant", [
        {"type": "tool_use", "id": uid, "name": "read_file", "input": {}}
        for uid in ("t1", "t2")
    ])
    if result_ids:
        store.append_message("sess-1", "user", [
            {"type": "tool_result", "tool_use_id": uid, "content": "已完成"}
            for uid in result_ids
        ])
    store.append_message("sess-1", "user", "新目标")
    assert store.read_messages("sess-1") == [
        {"role": "user", "content": "旧目标"},
        {"role": "user", "content": "新目标"},
    ]
    # 原始证据仍在磁盘，清理仅作用于发给模型的历史。
    assert '"type": "tool_use"' in (tmp_path / "sess-1/thread.jsonl").read_text("utf-8")


def test_unmatched_result_preserves_new_user_text(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", [
        {"type": "tool_result", "tool_use_id": "missing", "content": "old"},
        {"type": "text", "text": "继续处理"},
    ])
    assert store.read_messages("sess-1") == [
        {"role": "user", "content": [{"type": "text", "text": "继续处理"}]},
    ]


def test_torn_utf8_row_does_not_swallow_next_message(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.append_message("sess-1", "user", "有效消息")
    path = tmp_path / "sess-1/thread.jsonl"
    with path.open("ab") as stream:
        stream.write(b'[]\n{"role":"assistant","content":[1]}\n{"content":"\xe4\xb8')
    store.append_message("sess-1", "user", "新的中文问题")
    assert store.read_messages("sess-1") == [
        {"role": "user", "content": "有效消息"},
        {"role": "user", "content": "新的中文问题"},
    ]


def test_session_metadata_validates_lifecycle(tmp_path: Path) -> None:
    session = Session(
        id="sess-1", mode="chat", status="running", title="", created_at="t", updated_at="t",
    )
    store = SessionStore(tmp_path)
    store.write_meta(session)
    assert store.read_meta(session.id).status == "running"
    with pytest.raises(ValidationError):
        Session.from_dict({**session.to_dict(), "mode": "unknown"})
    with pytest.raises(ValidationError):
        session.status = "unknown"  # type: ignore[assignment]
