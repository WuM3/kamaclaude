"""用 Claude Messages API 演示一次完整的 ReAct 库存查询。"""

from __future__ import annotations

import argparse
import os
from typing import cast

from anthropic import Anthropic, APIConnectionError, APIStatusError
from anthropic.types import ContentBlockParam, MessageParam, ToolParam, ToolResultBlockParam
from dotenv import load_dotenv

DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_QUESTION = "演示仓库还有多少只鼠标？"
MAX_MODEL_CALLS = 5
SYSTEM_PROMPT = (
    "你是演示仓库的库存助手。回答库存问题前先调用 get_stock 查数据。"
    "以工具结果为准，查不到就如实说明。得到所需信息后，用中文简短回答。"
)
STOCK = {"鼠标": 13, "键盘": 7}
TOOLS: list[ToolParam] = [
    {
        "name": "get_stock",
        "description": "查询演示仓库中指定商品的库存件数。",
        "input_schema": {
            "type": "object",
            "properties": {"product": {"type": "string", "description": "商品名，如鼠标或键盘。"}},
            "required": ["product"],
            "additionalProperties": False,
        },
    }
]


def get_stock(product: str) -> str:
    count = STOCK.get(product)
    if count is None:
        return f"演示仓库没有「{product}」的库存记录。"
    return f"{product}库存 {count} 件。"


def execute_tool(name: str, arguments: object) -> tuple[str, bool]:
    if name != "get_stock":
        return f"未知工具 {name}。", True
    product = arguments.get("product") if isinstance(arguments, dict) else None
    if not isinstance(product, str) or not product.strip():
        return "product 必须是非空字符串。", True
    return get_stock(product.strip()), False


def run_agent(client: Anthropic, model: str, question: str) -> str:
    messages: list[MessageParam] = [{"role": "user", "content": question}]

    for turn in range(1, MAX_MODEL_CALLS + 1):
        print(f"第 {turn} 轮 · 请求 Claude", flush=True)
        response = client.messages.create(
            model=model,
            system=SYSTEM_PROMPT,
            messages=messages,
            tools=TOOLS,
            max_tokens=512,
        )
        if response.stop_reason == "end_turn":
            answer = "".join(block.text for block in response.content if block.type == "text")
            if answer.strip():
                return answer
            raise RuntimeError("Claude 结束了这一轮，但没有返回文字。")
        if response.stop_reason != "tool_use":
            raise RuntimeError(f"Claude 提前结束，停止原因是 {response.stop_reason}。")

        # 让下一轮看见 Claude 发出的完整工具请求，包括原始调用 ID。
        assistant_blocks = [
            cast(ContentBlockParam, block.model_dump(mode="json", exclude_unset=True))
            for block in response.content
        ]
        messages.append({"role": "assistant", "content": assistant_blocks})

        results: list[ToolResultBlockParam] = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            print(f"  调用工具 {block.name}({block.input})", flush=True)
            result, is_error = execute_tool(block.name, block.input)
            print(f"  工具返回 {result}", flush=True)
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": result,
                    "is_error": is_error,
                }
            )

        if not results:
            raise RuntimeError("Claude 要求调用工具，但回复中没有工具请求。")
        # 同一轮的工具结果一起发回去，每条用 tool_use_id 对应原请求。
        messages.append({"role": "user", "content": results})

    raise RuntimeError(f"已达到 {MAX_MODEL_CALLS} 次模型调用上限，任务未完成。")


def main() -> None:
    parser = argparse.ArgumentParser(description="Claude Messages API 的最小 ReAct 示例")
    parser.add_argument("question", nargs="?", default=DEFAULT_QUESTION, help="要问的库存问题")
    args = parser.parse_args()
    question = args.question.strip()
    if not question:
        parser.error("问题不能为空。")

    load_dotenv()
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise SystemExit("请在环境变量或项目 .env 中设置 ANTHROPIC_API_KEY。")
    model = os.getenv("KAMA_LLM_DEFAULT_MODEL") or DEFAULT_MODEL

    try:
        with Anthropic(timeout=30.0, max_retries=1) as client:
            answer = run_agent(client, model, question)
    except APIStatusError as exc:
        raise SystemExit(f"Claude API 请求失败（HTTP {exc.status_code}）。") from None
    except APIConnectionError as exc:
        raise SystemExit(f"连接 Claude API 失败（{type(exc).__name__}）。") from None
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None

    print(f"最终回答 {answer}")


if __name__ == "__main__":
    main()
