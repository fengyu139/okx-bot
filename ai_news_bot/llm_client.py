# -*- coding: utf-8 -*-
"""
DeepSeek LLM 调用封装。

DeepSeek 完全兼容 OpenAI SDK 协议，因此直接用 openai 包并指向 DeepSeek 的 base_url。
本模块负责：调用、结构化 JSON 输出、指数退避重试、token 与成本统计。
"""
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

from openai import OpenAI

from . import config
from .logging_setup import log


@dataclass
class LLMResult:
    """一次 LLM 调用的结果。"""

    data: Optional[Dict[str, Any]]
    raw_content: str
    input_tokens: int
    output_tokens: int
    cost: float
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.data is not None


def _estimate_cost(input_tokens: int, output_tokens: int) -> float:
    """估算本次调用的成本（美元）。"""
    return (
        input_tokens / 1_000_000 * config.DEEPSEEK_INPUT_PRICE_PER_M
        + output_tokens / 1_000_000 * config.DEEPSEEK_OUTPUT_PRICE_PER_M
    )


class DeepSeekClient:
    """DeepSeek API 客户端。"""

    def __init__(self, api_key: Optional[str] = None):
        key = api_key or config.DEEPSEEK_API_KEY
        if not key:
            raise RuntimeError("缺少 DEEPSEEK_API_KEY，无法调用 AI 模型")
        self.client = OpenAI(
            api_key=key,
            base_url=config.DEEPSEEK_BASE_URL,
            timeout=config.DEEPSEEK_TIMEOUT,
            max_retries=0,  # 重试逻辑自己控制，便于记录与退避
        )
        # 累计统计
        self.total_calls = 0
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_cost = 0.0

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResult:
        """
        调用模型并要求返回 JSON。

        返回的 LLMResult.data 为解析后的 dict；解析失败时 data 为 None 且 error 非空，
        调用方必须检查 ok 属性，绝不能在 data 为 None 时当作有效信号使用。
        """
        last_error = ""
        for attempt in range(1, config.DEEPSEEK_MAX_RETRIES + 1):
            try:
                resp = self.client.chat.completions.create(
                    model=config.DEEPSEEK_MODEL,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=config.DEEPSEEK_TEMPERATURE if temperature is None else temperature,
                    max_tokens=max_tokens or config.DEEPSEEK_MAX_TOKENS,
                    response_format={"type": "json_object"},
                )
                content = (resp.choices[0].message.content or "") if resp.choices else ""
                usage = resp.usage
                in_tokens = getattr(usage, "prompt_tokens", 0) or 0
                out_tokens = getattr(usage, "completion_tokens", 0) or 0
                cost = _estimate_cost(in_tokens, out_tokens)

                self.total_calls += 1
                self.total_input_tokens += in_tokens
                self.total_output_tokens += out_tokens
                self.total_cost += cost

                parsed = parse_json_object(content)
                if parsed is None:
                    last_error = "模型返回内容无法解析为 JSON"
                    log(f"AI 返回解析失败(第{attempt}次): {content[:200]}")
                    continue
                return LLMResult(
                    data=parsed,
                    raw_content=content,
                    input_tokens=in_tokens,
                    output_tokens=out_tokens,
                    cost=cost,
                )
            except Exception as e:
                last_error = str(e)
                log(f"AI 调用失败(第{attempt}/{config.DEEPSEEK_MAX_RETRIES}次): {e}")
                if attempt < config.DEEPSEEK_MAX_RETRIES:
                    # 指数退避
                    time.sleep(min(2 ** attempt, 10))
        return LLMResult(
            data=None,
            raw_content="",
            input_tokens=0,
            output_tokens=0,
            cost=0.0,
            error=last_error or "未知错误",
        )

    def stats(self) -> Dict[str, Any]:
        """返回累计调用统计。"""
        return {
            "calls": self.total_calls,
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
            "cost_usd": round(self.total_cost, 6),
        }


def parse_json_object(content: str) -> Optional[Dict[str, Any]]:
    """
    从模型输出中解析 JSON 对象。

    依次尝试：整体解析 -> 去除 markdown 代码块 -> 正则提取最外层 {...}。
    全部失败返回 None。
    """
    if not content:
        return None
    text = content.strip()

    # 1. 直接解析
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, ValueError):
        pass

    # 2. 去掉 ```json ... ``` 包裹
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        try:
            obj = json.loads(fence.group(1).strip())
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, ValueError):
            pass

    # 3. 正则提取最外层大括号
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = text[start : end + 1]
        try:
            obj = json.loads(candidate)
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, ValueError):
            pass
    return None
