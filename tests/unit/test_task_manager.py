from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kama_claude.core.task.manager import TaskManager


# 功能：验证 create 写入 JSON 文件并返回正确的 Task 对象
# 设计：用 tmp_path 隔离文件系统，断言文件存在且字段值正确
def test_create_writes_file(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    task = mgr.create("do something")
    assert task.id == 1
    assert task.subject == "do something"
    assert task.status == "pending"
    assert (tmp_path / "task_1.json").exists()


# 功能：验证多次 create 的 ID 递增
# 设计：连续创建两个任务，断言 ID 分别为 1 和 2
def test_create_increments_id(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    t1 = mgr.create("first")
    t2 = mgr.create("second")
    assert t1.id == 1
    assert t2.id == 2


# 功能：验证 create 传入不存在的 blocked_by 抛出 ValueError
# 设计：blocked_by=[99] 引用不存在的任务，预期 ValueError
def test_create_invalid_blocked_by_raises(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    with pytest.raises(ValueError, match="not found"):
        mgr.create("dependent", blocked_by=[99])


# 功能：验证 get 返回正确的 Task
# 设计：create 后立即 get，断言 subject 一致
def test_get_returns_task(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    mgr.create("hello")
    task = mgr.get(1)
    assert task.subject == "hello"


# 功能：验证 get 不存在的 ID 抛出 ValueError
# 设计：不创建任何任务，直接 get(999)，预期 ValueError
def test_get_nonexistent_raises(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    with pytest.raises(ValueError):
        mgr.get(999)


# 功能：验证 update 修改 status 并写回文件
# 设计：create 后 update status="in_progress"，重新 get 断言状态已变更
def test_update_status(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    mgr.create("work")
    mgr.update(1, status="in_progress")
    assert mgr.get(1).status == "in_progress"


# 功能：验证 update status="completed" 会从其他任务的 blocked_by 中清除该 ID
# 设计：创建任务 1，再创建被 1 阻塞的任务 2，完成任务 1 后断言任务 2 的 blocked_by 为空
def test_update_completed_clears_dependency(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    mgr.create("step 1")
    mgr.create("step 2", blocked_by=[1])
    mgr.update(1, status="completed")
    assert mgr.get(2).blocked_by == []


# 功能：验证 update add_blocked_by 正确追加依赖
# 设计：先创建两个任务，再为任务 2 追加对任务 1 的依赖
def test_update_add_blocked_by(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    mgr.create("a")
    mgr.create("b")
    mgr.update(2, add_blocked_by=[1])
    assert 1 in mgr.get(2).blocked_by


# 功能：验证 update remove_blocked_by 正确移除依赖
# 设计：创建带依赖的任务，再移除依赖，断言 blocked_by 为空
def test_update_remove_blocked_by(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    mgr.create("a")
    mgr.create("b", blocked_by=[1])
    mgr.update(2, remove_blocked_by=[1])
    assert mgr.get(2).blocked_by == []


# 功能：验证 list_all 返回所有任务，按 ID 升序排列
# 设计：创建三个任务后 list_all，断言数量为 3 且 ID 顺序正确
def test_list_all_ordered(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    mgr.create("x")
    mgr.create("y")
    mgr.create("z")
    tasks = mgr.list_all()
    assert len(tasks) == 3
    assert [t.id for t in tasks] == [1, 2, 3]


# 功能：验证 format_list 输出包含状态标记和任务名
# 设计：创建两个任务并更新其中一个，检查 format_list 字符串内容
def test_format_list_content(tmp_path: Path) -> None:
    mgr = TaskManager(tmp_path)
    mgr.create("alpha")
    mgr.create("beta")
    mgr.update(1, status="completed")
    result = mgr.format_list()
    assert "[x]" in result
    assert "alpha" in result
    assert "beta" in result


# 功能：验证 TaskManager 重新实例化时能从现有文件恢复 next_id
# 设计：第一个 mgr 创建 2 个任务，第二个 mgr 读取同目录，新任务 ID 应为 3
def test_manager_resumes_id_from_existing_files(tmp_path: Path) -> None:
    mgr1 = TaskManager(tmp_path)
    mgr1.create("first")
    mgr1.create("second")

    mgr2 = TaskManager(tmp_path)
    task = mgr2.create("third")
    assert task.id == 3


# 功能：按 README 示例级联解除三项任务的依赖，同时保持后续任务为 pending
# 设计：完成任务一后重新加载文件，分别验证完全解除和部分解除，排除仅修改内存的假成功
def test_dependency_cascade_keeps_pending_and_remaining_dependencies(tmp_path: Path) -> None:
    manager = TaskManager(tmp_path)
    manager.create("任务一")
    manager.create("任务二", blocked_by=[1])
    manager.create("任务三", blocked_by=[1, 2])
    manager.update(1, status="completed")

    reloaded = TaskManager(tmp_path)
    assert reloaded.get(2).blocked_by == []
    assert reloaded.get(3).blocked_by == [2]
    assert reloaded.get(2).status == reloaded.get(3).status == "pending"


@pytest.mark.parametrize("dependencies, message", [([99], "not found"), ([1], "itself")])
def test_update_rejects_invalid_dependencies_without_changing_file(
    tmp_path: Path, dependencies: list[int], message: str,
) -> None:
    manager = TaskManager(tmp_path)
    manager.create("任务一")
    before = (tmp_path / "task_1.json").read_bytes()
    with pytest.raises(ValueError, match=message):
        manager.update(1, add_blocked_by=dependencies)
    assert (tmp_path / "task_1.json").read_bytes() == before


def test_dependency_cycle_is_rejected_before_writing(tmp_path: Path) -> None:
    manager = TaskManager(tmp_path)
    manager.create("分析")
    manager.create("实现", blocked_by=[1])
    manager.create("验证", blocked_by=[2])
    with pytest.raises(ValueError, match="circular dependency"):
        manager.update(1, add_blocked_by=[3])
    assert manager.get(1).blocked_by == []
    assert manager.get(3).blocked_by == [2]


@pytest.mark.parametrize("status", ["in_progress", "completed"])
def test_blocked_task_cannot_start_or_complete(tmp_path: Path, status: str) -> None:
    manager = TaskManager(tmp_path)
    manager.create("读文件")
    manager.create("写报告", blocked_by=[1])
    assert not manager.can_start(2)
    with pytest.raises(ValueError, match="blocked by"):
        manager.update(2, status=status)  # type: ignore[arg-type]
    assert manager.get(2).status == "pending"
    manager.update(1, status="completed")
    assert manager.can_start(2)
    assert manager.get(2).status == "pending"
    manager.update(2, status="in_progress")
    assert not manager.can_start(2)


def test_completed_dependencies_do_not_block_new_work(tmp_path: Path) -> None:
    manager = TaskManager(tmp_path)
    manager.create("已完成")
    manager.update(1, status="completed")
    assert manager.create("后续", blocked_by=[1, 1]).blocked_by == []
    assert manager.update(2, add_blocked_by=[1], status="in_progress").blocked_by == []


def test_shared_manager_serializes_concurrent_creates(tmp_path: Path) -> None:
    manager = TaskManager(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = list(pool.map(lambda n: manager.create(f"任务 {n}"), range(24)))
    assert sorted(task.id for task in tasks) == list(range(1, 25))
    assert len(manager.list_all()) == 24
    assert TaskManager(tmp_path).create("重新打开目录").id == 25


def test_failed_file_replace_preserves_existing_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = TaskManager(tmp_path)
    manager.create("保留原文件")
    before = (tmp_path / "task_1.json").read_bytes()

    def fail_replace(self: Path, target: Path) -> Path:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        manager.update(1, status="completed")
    assert (tmp_path / "task_1.json").read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


def test_invalid_task_file_is_preserved_and_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    manager = TaskManager(tmp_path)
    manager.create("正常任务")
    broken = tmp_path / "task_2.json"
    broken.write_text("{broken", encoding="utf-8")
    (tmp_path / "task_notes.json").write_text("notes", encoding="utf-8")
    assert [task.id for task in manager.list_all()] == [1]
    assert broken.read_text(encoding="utf-8") == "{broken"
    assert "task_2.json" in caplog.text
