"""OpenAI 兼容 API 的回复生成（DeepSeek / OpenAI / 其他兼容服务）。"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

import core


class AiError(RuntimeError):
    pass


def resolve_api_key(cfg: dict) -> str:
    ai = cfg.get("ai", {})
    key = (ai.get("api_key") or "").strip()
    if key:
        return key
    env_name = (ai.get("api_key_env") or "").strip()
    if env_name:
        return os.environ.get(env_name, "").strip()
    return ""


def generate_reply(cfg: dict, chat_name: str, messages: list[dict]) -> str:
    ai = cfg.get("ai", {})
    if not ai.get("enabled"):
        raise AiError("AI 未启用")
    key = resolve_api_key(cfg)
    if not key:
        raise AiError(f"缺少 API Key（设置环境变量 {ai.get('api_key_env') or 'WECHAT_AGENT_API_KEY'} 或 config.json 的 ai.api_key）")
    base = (ai.get("api_base") or "https://api.deepseek.com").rstrip("/")
    url = base + "/chat/completions"
    payload = {
        "model": ai.get("model") or "deepseek-chat",
        "messages": core.build_ai_messages(cfg, chat_name, messages),
        "temperature": 0.7,
        "max_tokens": 200,
        "stream": False,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8")[:300]
        except Exception:
            pass
        raise AiError(f"API HTTP {e.code}: {body}") from e
    except Exception as e:
        raise AiError(f"API 调用失败: {e}") from e
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise AiError(f"API 返回格式异常: {str(data)[:200]}") from e
    reply = core.clean_ai_reply(content)
    if not reply:
        raise AiError("API 返回空回复")
    return reply