"""每日讨论归纳：把多位雪球大V的发言，中性归纳成每人一句短评（≤50字）。
不再判断买卖操作——由用户自行根据归纳判断。无 Key 时回退发言摘录。

后端链见 config.BACKENDS（SenseNova sensenova-6.9-flash → Agnes 3.0 → Gemini 3 Flash）。
实际生效后端由 call_multi 记入 LAST_BACKEND，供产物追溯（2026-09-17 新增）。"""
import json
import re
import time

import requests

from config import BACKENDS, TIMEOUT, USER_HINTS


# ============ 实际生效后端记录（2026-09-17 新增）============
# 背景：BACKENDS 的 name 字段原先只用于日志打印、不落库，故障时无法从产物反查。
# 做法：call_multi 每次成功即记下命中的 backend name，tracker 写入 latest.json。
# 语义：记录的是【本进程内最后一次成功】的后端，足以判断"整体是否降级"。
LAST_BACKEND = None

def get_last_backend():
    """返回本进程内最后一次成功的后端 name（用于写入产物，便于故障追溯）。"""
    return LAST_BACKEND


def _post(backend, messages):
    if not backend.get("api_key"):
        return None
    try:
        payload = {"model": backend["model"], "messages": messages, "temperature": 0.3}
        # 后端级 max_tokens / extra（如 SenseNova reasoning_effort=low，参考 qiugecaozuo 用法）
        if backend.get("max_tokens"):
            payload["max_tokens"] = backend["max_tokens"]
        payload.update(backend.get("extra", {}))
        r = requests.post(
            f"{backend['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {backend['api_key']}",
                      "Content-Type": "application/json"},
            json=payload,
            timeout=backend.get("timeout", TIMEOUT))
        r.raise_for_status()
        # 兼容两种响应：标准 content / SenseNova 系 reasoning_content（2026-08-20）
        msg = r.json()["choices"][0].get("message", {})
        c = msg.get("content") or msg.get("reasoning_content") or ""
        return c or None
    except Exception as e:
        print(f"[analyzer] {backend['name']} 调用失败: {e}")
        return None


def call_multi(messages, budget=60):
    """按 BACKENDS 顺序尝试，返回首个成功的内容；全失败返回 None。
    budget=总时限(秒)：2026-08-20 加固，防止后端全挂时逐轮超时叠加拖垮 job。"""
    global LAST_BACKEND
    start = time.monotonic()
    for b in BACKENDS:
        c = _post(b, messages)
        if c:
            LAST_BACKEND = b["name"]      # 2026-09-17：留痕，供产物追溯
            print(f"[analyzer] ✅ {b['name']} 调用成功（{b['model']}）")
            return c
        if time.monotonic() - start >= budget:
            print(f"[analyzer] ⚠️ 已达总时限 {budget}s，放弃剩余后端")
            break
    print("[analyzer] ⚠️ 所有后端均未成功（可能 Key 缺失或全失败），将回退摘录")
    return None   # 注：LAST_BACKEND 保持 None，产物侧即标记"无成功后端"


def _clean_think(s):
    return re.sub(r"<think>.*?</think>", "", s, flags=re.DOTALL | re.IGNORECASE)


def _strip_fence(s):
    return re.sub(r"^```(?:json|markdown)?|```$", "", s.strip(), flags=re.M)


def _extract_text(content):
    """从模型输出提取纯文本（兼容 {"summary":...} 包裹与裸文本）。"""
    if not content:
        return None
    s = _clean_think(content)
    try:
        d = json.loads(_strip_fence(s))
        if isinstance(d, dict):
            for k in ("summary", "result", "answer", "text"):
                if isinstance(d.get(k), str) and d[k].strip():
                    return d[k].strip()
    except Exception:
        pass
    t = _strip_fence(s).strip().strip("\"'。 ").strip()
    return t or None


def _summarize_user(name, uid, posts):
    """把单个用户的发言归纳成 40-60 字一句；无发言返回「暂未发言」。"""
    if not posts:
        return "暂未发言"
    hint = USER_HINTS.get(uid, "")
    text_block = "\n".join(f"- {p.get('text', '')}" for p in posts[:15])
    system = ("你是财经编辑。若用户用了黑话（见下方提示），请据此正确理解其讨论内容。"
              "本任务重点是抓取用户点名提到的具体标的。"
              + ("\n\n黑话提示：\n" + hint if hint else ""))
    user = (f"以下是雪球用户「{name}」近期的发言原文：\n\n{text_block}\n\n"
            f"请用 40-60 字归纳他讨论了什么。要求：\n"
            f"- 本任务重点是抓取用户点名的具体标的（股票/ETF，如 安琪酵母、青岛港、招商银行、银行ETF），勿以「消费/港口/券商」等泛称带过；\n"
            f"- 可如实转述用户原文明确表达的动作（如「加仓XX」「出了XX」），但不要替用户推断未明说的操作（勿自行下「持有XX」结论）；\n"
            f"- 中性、不编造；无标题无列表无解释。")
    out = call_multi([{"role": "system", "content": system},
                      {"role": "user", "content": user}])
    sent = _extract_text(out) if out else None
    if not sent:
        sent = (posts[0].get("text", "")) or "暂未发言"   # 无截断兜底，直接给原文前段
    return sent   # 不再代码层截断，长度由提示词约束(40-60字)


def daily_summary(user_infos):
    """每位用户各一句（≤50字）中性归纳；无人发言则该人显示「暂未发言」。"""
    lines = []
    for u in user_infos:
        name = u.get("name") or u.get("user_id") or "未知用户"
        uid = u.get("user_id", "")
        posts = u.get("posts") or u.get("recent_posts") or []
        lines.append(f"{name}：{_summarize_user(name, uid, posts)}")
    return "\n".join(lines)
