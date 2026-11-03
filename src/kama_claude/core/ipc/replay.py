from __future__ import annotations

import asyncio
import json
from pathlib import Path

from kama_claude.core.ipc.broadcaster import IpcEventBroadcaster


class EventReplay:
    # 保存运行日志位置；只负责事件重放，不执行模型或工具
    def __init__(self, path: Path) -> None:
        self.path = path

    # 固定文件字节高水位后逐行回放，返回条数和覆盖的最大事件序号
    async def send(
        self,
        writer: asyncio.StreamWriter,
        broadcaster: IpcEventBroadcaster,
        topics: list[str],
        *,
        after_seq: int = 0,
        scope: str = "global",
        subscription_id: str | None = None,
    ) -> tuple[int, int]:
        if not self.path.exists():
            return 0, after_seq
        count, high_watermark = 0, after_seq
        with self.path.open("rb") as stream:
            limit = self.path.stat().st_size
            line_number = 0
            while stream.tell() < limit:
                line = stream.readline(limit - stream.tell())
                line_number += 1
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                seq = event.get("seq", line_number)
                if not isinstance(seq, int) or seq <= 0:
                    seq = line_number
                event["seq"] = seq
                high_watermark = max(high_watermark, seq)
                if seq <= after_seq:
                    continue
                if not broadcaster._matches_topic(event.get("type", ""), topics):
                    continue
                if not broadcaster._matches_scope(event.get("run_id"), scope):
                    continue
                await broadcaster.send_replay(writer, event, sub_id=subscription_id)
                count += 1
                if count % 64 == 0:
                    await broadcaster.flush(writer)
            await broadcaster.flush(writer)
        return count, high_watermark
