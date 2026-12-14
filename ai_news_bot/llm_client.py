# -*- coding: utf-8 -*-
"""
LLM 调用封装，支持 DeepSeek / OpenAI 切换。

两者均兼容 OpenAI SDK 协议，因此统一用 openai 包，按 .env 中的
LLM_PROVIDER / LLM_MODEL / LLM_BASE_URL / LLM_API_KEY 选择具体服务。
本模块负责：调用、结构化 JSON 输出、指数退避重试、token 与成本统计。
"""
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

from openai import OpenAI

from . import config
from .logging_setup import log


def _env_str_lower(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower()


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
    """按当前 provider 的计价估算本次调用成本（美元）。"""
    return (
        input_tokens / 1_000_000 * config.LLM_INPUT_PRICE_PER_M
        + output_tokens / 1_000_000 * config.LLM_OUTPUT_PRICE_PER_M
    )


class LLMClient:
    """统一的 LLM 客户端，支持 DeepSeek / OpenAI。"""

    def __init__(self, api_key: Optional[str] = None):
        key = api_key or config.LLM_API_KEY
        if not key:
            raise RuntimeError(
                f"缺少 {config.LLM_PROVIDER} API Key，请在 .env 中配置 "
                + ("OPENAI_API_KEY" if config.LLM_PROVIDER == "openai" else "DEEPSEEK_API_KEY")
            )
        self.provider = config.LLM_PROVIDER
        self.model = config.LLM_MODEL
        self.max_retries = config.LLM_MAX_RETRIES
        self.temperature = config.LLM_TEMPERATURE
        self.max_tokens = config.LLM_MAX_TOKENS
        # OpenAI 新一代模型要求 max_completion_tokens，旧模型仍用 max_tokens。
        # 默认按 provider 选择，可用 .env 的 LLM_MAX_OUTPUT_PARAM 强制覆盖：
        #   auto / max_completion_tokens / max_tokens / none
        self.max_output_param = _env_str_lower(
            "LLM_MAX_OUTPUT_PARAM",
            "max_completion_tokens" if self.provider == "openai" else "max_tokens",
        )
        # OpenAI 新一代模型只接受默认 temperature(1)，传 0.2 会报错，
        # 因此默认不传；DeepSeek 继续传 0.2。可用 .env 强制指定：
        #   none / send / auto
        self.temperature_param = _env_str_lower(
            "LLM_TEMPERATURE_PARAM",
            "none" if self.provider == "openai" else "send",
        )
        self.client = OpenAI(
            api_key=key,
            base_url=config.LLM_BASE_URL,
            timeout=config.LLM_TIMEOUT,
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
        for attempt in range(1, self.max_retries + 1):
            params = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if self.temperature_param != "none":
                params["temperature"] = self.temperature if temperature is None else temperature
            if self.max_output_param == "max_completion_tokens":
                params["max_completion_tokens"] = max_tokens or self.max_tokens
            elif self.max_output_param == "max_tokens":
                params["max_tokens"] = max_tokens or self.max_tokens

            try:
                resp = self.client.chat.completions.create(**params)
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
                error_text = str(e).lower()
                # 参数不兼容时立即切换，不浪费一次重试次数
                if "max_tokens" in error_text and "max_completion_tokens" in error_text:
                    if self.max_output_param == "max_completion_tokens":
                        self.max_output_param = "max_tokens"
                    elif self.max_output_param == "max_tokens":
                        self.max_output_param = "max_completion_tokens"
                    else:
                        self.max_output_param = "none"
                    log(f"AI({self.provider}/{self.model}) 自动改用 {self.max_output_param}")
                    attempt -= 1
                    continue
                if (
                    "temperature" in error_text
                    and ("not supported" in error_text or "does not support" in error_text)
                ):
                    self.temperature_param = "none"
                    log(f"AI({self.provider}/{self.model}) 自动移除 temperature 参数")
                    attempt -= 1
                    continue
                if "response_format" in error_text and "not supported" in error_text:
                    # 当前版本代码未传 response_format，保留此分支兼容未来恢复该参数。
                    pass
                log(f"AI({self.provider}/{self.model}) 调用失败(第{attempt}/{self.max_retries}次): {e}")
                if attempt < self.max_retries:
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
            "provider": self.provider,
            "model": self.model,
        }


# 兼容旧代码的类名；新代码建议用 LLMClient。
DeepSeekClient = LLMClient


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
