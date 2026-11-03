from __future__ import annotations

import json
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

from kama_claude.core.task.model import Task, TaskStatus

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class TaskManager:
    # 初始化：确保目录存在，扫描现有文件确定下一个 ID
    def __init__(self, tasks_dir: Path) -> None:
        # Runner 在每次运行时传入目录，例如 runs/r1/.tasks；本对象记住这个保存位置。
        self._dir = tasks_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._next_id = self._max_id() + 1

    # 只识别本模块生成的数字编号文件，忽略其他文件
    def _task_files(self) -> list[Path]:
        return sorted(
            (p for p in self._dir.glob("task_*.json") if p.stem[5:].isdigit()),
            key=lambda p: int(p.stem[5:]),
        )

    # 扫描目录中 task_*.json 文件，返回最大 ID（无文件则返回 0）
    def _max_id(self) -> int:
        ids = [int(f.stem[5:]) for f in self._task_files()]
        return max(ids) if ids else 0

    # 读取指定 ID 的任务文件
    def _load(self, task_id: int) -> Task:
        path = self._dir / f"task_{task_id}.json"
        if not path.exists():
            raise ValueError(f"task {task_id} not found")
        return Task.from_dict(json.loads(path.read_text(encoding="utf-8")))

    # 先写同目录临时文件，再替换目标，避免留下只写了一半的 JSON
    def _save(self, task: Task) -> None:
        # create() 调到这里时，若新任务编号是 1，目标就是 runs/r1/.tasks/task_1.json。
        path = self._dir / f"task_{task.id}.json"
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._dir, suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                # 真正写 JSON 的位置：先把任务字段写入同目录临时文件。
                json.dump(task.to_dict(), stream, indent=2, ensure_ascii=False)
            # 临时文件关闭后，替换为正式文件名；本例完成后返回调用它的 create()。
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _validate_dependencies(self, task_id: int, dependencies: list[int]) -> list[int]:
        # 保存尚未完成的依赖任务
        remaining: list[int] = []

        # 遍历依赖任务，dict.fromkeys() 用于去重并保持原顺序
        for dep_id in dict.fromkeys(dependencies):
            # 不允许任务依赖自身
            if dep_id == task_id:
                raise ValueError(f"task {task_id} cannot depend on itself")
            # 加载依赖任务，检查其是否存在且有效
            try:
                dependency = self._load(dep_id)
            except ValueError as exc:
                raise ValueError(f"blocked_by task {dep_id} not found or invalid") from exc
            # 已完成的任务无需再等待，直接跳过
            if dependency.status == "completed":
                continue
            # 使用列表作为栈，保存待检查的依赖任务
            pending = [dep_id]
            # 记录已经访问过的任务，避免重复遍历
            visited: set[int] = set()
            # DFS：沿着依赖关系不断向下检查
            while pending:
                # 从栈顶取出一个待检查的任务
                current = pending.pop()
                # 如果依赖链最终回到当前任务，说明形成循环依赖
                if current == task_id:
                    raise ValueError(f"circular dependency involving task {task_id}")
                # 只展开尚未访问过的任务
                if current not in visited:

                    # 将当前任务标记为已访问
                    visited.add(current)

                    # 将当前任务依赖的其他任务加入待检查栈
                    pending.extend(self._load(current).blocked_by)
            # 没有检测到指向当前任务的循环依赖，将未完成的依赖任务加入结果
            remaining.append(dep_id)
        # 返回去重、过滤已完成任务且通过校验的依赖列表
        return remaining

    # 创建新任务，写入 JSON 文件，返回 Task
    def create(
        self,
        subject: str,
        description: str = "",
        blocked_by: list[int] | None = None,
    ) -> Task:
        with self._lock:
            # 调用者是 TaskCreateTool.invoke；例如 subject="读取样例数字"、blocked_by=[]。
            dependencies = self._validate_dependencies(self._next_id, blocked_by or [])
            now = _now()
            # 先在内存中创建任务卡。空目录中的第一个编号是 1，初始状态为 pending。
            # 创建 Task 数据
            task = Task(
                id=self._next_id,
                subject=subject,
                description=description,
                status="pending",
                blocked_by=dependencies,
                created_at=now,
                updated_at=now,
            )
            # 接着调用上面的 _save() 写入文件；只创建 Task(...) 本身还没有保存到磁盘。
            self._save(task)
            self._next_id += 1
            # 返回这个 Task 对象给 TaskCreateTool.invoke，后者再包装成 ToolResult。
            return task

    # 读取指定 ID 的任务
    def get(self, task_id: int) -> Task:
        with self._lock:
            return self._load(task_id)

    # 这是状态检查，不会启动协程、工具或子进程
    def can_start(self, task_id: int) -> bool:
        with self._lock:
            task = self._load(task_id)
            return task.status == "pending" and not task.blocked_by

    # 更新任务状态或依赖列表；status="completed" 时自动清理其他任务的 blocked_by
    def update(
        self,
        task_id: int,
        *,
        status: TaskStatus | None = None,
        add_blocked_by: list[int] | None = None,
        remove_blocked_by: list[int] | None = None,
    ) -> Task:
        with self._lock:
            task = self._load(task_id)
            if status is not None and status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"invalid status: {status!r}")
            dependencies = task.blocked_by + (add_blocked_by or [])
            dependencies = [x for x in dependencies if x not in (remove_blocked_by or [])]
            task.blocked_by = self._validate_dependencies(task_id, dependencies)
            task.status = status if status is not None else task.status
            if task.status in ("in_progress", "completed") and task.blocked_by:
                raise ValueError(f"task {task_id} is blocked by {task.blocked_by}")

            # 全部检查通过后才写文件，拒绝更新时不改变已保存的计划
            task.updated_at = _now()
            self._save(task)
            if task.status == "completed":
                self._clear_dependency(task_id)
            return task

    # 返回所有任务，按 ID 升序排列
    def list_all(self) -> list[Task]:
        with self._lock:
            tasks = []
            for path in self._task_files():
                try:
                    tasks.append(self._load(int(path.stem[5:])))
                except (ValueError, KeyError, TypeError):
                    logger.warning("Skipping invalid task file: %s", path, exc_info=True)
            return tasks

    # 将 completed_id 从所有其他任务的 blocked_by 列表中移除
    def _clear_dependency(self, completed_id: int) -> None:
        for task in self.list_all():
            if completed_id in task.blocked_by:
                task.blocked_by = [x for x in task.blocked_by if x != completed_id]
                task.updated_at = _now()
                self._save(task)

    # 格式化任务列表摘要，供 task_list 工具返回给 Agent
    def format_list(self) -> str:
        tasks = self.list_all()
        if not tasks:
            return "No tasks."
        marker = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}
        lines = []
        for t in tasks:
            blocked = f" (blocked by: {t.blocked_by})" if t.blocked_by else ""
            lines.append(f"{marker.get(t.status, '[?]')} #{t.id}: {t.subject}{blocked}")
        return "\n".join(lines)
