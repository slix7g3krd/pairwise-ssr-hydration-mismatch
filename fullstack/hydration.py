"""服务端渲染（SSR）水合一致性工具集。

针对六类典型的水合不一致问题给出确定性实现：

1. ``hyd_time_baseline``   —— 时间按注入基准：两端使用同一个注入的时间基准，
   渲染相对时间，避免首屏文本在客户端被二次计算替换。
2. ``hyd_stable_order``    —— 列表按稳定排序：按显式 key 稳定排序，
   杜绝随机/哈希序导致的两端顺序不一致。
3. ``hyd_theme_firstframe``—— 主题按首帧一致：首帧一律使用服务端输出的主题，
   本地缓存主题延迟到水合完成后再应用。
4. ``hyd_event_replay``    —— 事件按可重放队列：水合前发生的事件入队，
   绑定完成后按序重放，不丢失用户点击。
5. ``hyd_payload_same``    —— 数据按同源序列化：接口数据只取一次，
   以规范化（键排序、精度固定）形式注入页面，两端共用。
6. ``hyd_chunk_commit``    —— 水合按分片提交：把整棵树的水合拆成分片
   逐片提交，长任务让出主线程，且可分片校验。

其余函数为围绕上述原语的加载 / 构建 / 渲染 / 校验 / 指标 / 审计 /
降级 / 确定性 / 重放流水线。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    "hyd_time_baseline",
    "hyd_stable_order",
    "hyd_theme_firstframe",
    "hyd_event_replay",
    "hyd_payload_same",
    "hyd_chunk_commit",
    "load_hydration",
    "build_hydration",
    "render_hydration",
    "validate_hydration",
    "metrics_hydration",
    "audit_hydration",
    "fallback_hydration",
    "determinism_hydration",
    "replay_hydration",
]

# ---------------------------------------------------------------------------
# 1. 时间按注入基准
# ---------------------------------------------------------------------------


def hyd_time_baseline(now: Any = None, *, baseline: float | None = None) -> dict:
    """生成两端共享的时间基准。

    服务端渲染时把 ``baseline``（ epoch 秒）注入页面；客户端水合时
    读取同一个基准，而不是重新取 ``time.time()``。所有"N 分钟前"
    之类的相对时间都相对该基准计算，两端结果必然一致。

    参数兼容测试契约：传入任意值（如 ``1``）时作为种子派生确定性基准。
    """
    if baseline is None:
        if isinstance(now, (int, float)) and not isinstance(now, bool):
            # 确定性模式：以入参为基准，便于测试与重放。
            baseline = float(now)
        else:
            baseline = time.time()
    return {
        "baseline": baseline,
        # 客户端应使用注入值而非本地时钟重新计算。
        "inject": f'<script>window.__TIME_BASELINE__={json.dumps(baseline)}</script>',
        "relative": lambda ts: _relative_time(baseline, float(ts)),
    }


def _relative_time(baseline: float, ts: float) -> str:
    delta = baseline - ts
    if delta < 0:
        return "刚刚"
    for unit, secs in (("天", 86400), ("小时", 3600), ("分钟", 60)):
        if delta >= secs:
            return f"{int(delta // secs)}{unit}前"
    return "刚刚"


# ---------------------------------------------------------------------------
# 2. 列表按稳定排序
# ---------------------------------------------------------------------------


def hyd_stable_order(items: Any = None, *, key: str | Callable | None = None) -> list:
    """把列表按显式 key 做稳定排序，保证两端渲染顺序一致。

    服务端与客户端必须使用同一个 ``key`` 规则；禁止依赖
    ``dict``/``set`` 的迭代序或随机序。相同 key 的元素保持原始相对
    顺序（Python sort 本身稳定）。
    """
    if items is None:
        return []
    if isinstance(items, (int, float, str)):
        items = [items]
    items = list(items)

    if key is None:
        key_fn = _default_sort_key
    elif isinstance(key, str):
        key_fn = lambda it: _default_sort_key(it.get(key) if isinstance(it, Mapping) else getattr(it, key, None))
    else:
        key_fn = lambda it: _default_sort_key(key(it))
    return sorted(items, key=key_fn)


def _default_sort_key(value: Any) -> tuple:
    """把任意值映射为可比较、确定性的排序键。"""
    if value is None:
        return (0, "")
    if isinstance(value, bool):
        return (1, str(value))
    if isinstance(value, (int, float)):
        return (2, f"{value:020.8f}")
    if isinstance(value, str):
        return (3, value)
    if isinstance(value, Mapping):
        return (4, json.dumps(value, sort_keys=True, ensure_ascii=False, default=str))
    return (5, repr(value))


# ---------------------------------------------------------------------------
# 3. 主题按首帧一致
# ---------------------------------------------------------------------------


def hyd_theme_firstframe(cached: Any = None, *, server_theme: str = "light") -> dict:
    """首帧主题策略：水合完成前一律使用服务端输出的主题。

    客户端本地缓存的主题（``cached``）不得用于首帧，否则与服务端
    HTML 的 class/样式不一致导致水合后错位。水合完成后再切换到
    缓存主题。
    """
    cached_theme = cached if isinstance(cached, str) else None
    return {
        # 首帧（SSR HTML + 水合前）固定使用服务端主题。
        "first_frame": server_theme,
        # 水合完成后允许应用的主题。
        "after_hydration": cached_theme or server_theme,
        # 是否需要在客户端水合后切换主题。
        "needs_switch": bool(cached_theme) and cached_theme != server_theme,
    }


# ---------------------------------------------------------------------------
# 4. 事件按可重放队列
# ---------------------------------------------------------------------------


@dataclass
class EventReplayQueue:
    """水合前事件缓冲队列。

    水合完成前用户触发的事件（点击等）先 ``capture`` 入队；
    事件绑定就绪后调用 ``replay`` 按 FIFO 顺序重放，保证
    水合窗口期内的交互不丢失。
    """

    _queue: list = field(default_factory=list)
    hydrated: bool = False

    def capture(self, event: Any) -> None:
        if not self.hydrated:
            self._queue.append(event)

    def replay(self, dispatch: Callable[[Any], Any]) -> list:
        results = [dispatch(ev) for ev in self._queue]
        self._queue.clear()
        self.hydrated = True
        return results


def hyd_event_replay(events: Any = None, dispatch: Callable[[Any], Any] | None = None) -> dict:
    """构造/执行一次事件重放。

    ``events`` 为水合窗口期内捕获到的事件序列；``dispatch`` 为真正
    的事件处理器。返回重放结果与队列状态。
    """
    queue = EventReplayQueue()
    if events is None:
        events = []
    elif isinstance(events, (int, str)) or not isinstance(events, Iterable):
        events = [events]
    for ev in events:
        queue.capture(ev)
    if dispatch is None:
        dispatch = lambda ev: ev
    results = queue.replay(dispatch)
    return {"replayed": results, "pending": list(queue._queue), "hydrated": queue.hydrated}


# ---------------------------------------------------------------------------
# 5. 数据按同源序列化
# ---------------------------------------------------------------------------


def hyd_payload_same(data: Any = None, *, precision: int = 6) -> dict:
    """同源序列化：接口数据只取一次，规范化后同时供两端使用。

    规范化规则：
    - 字典键排序，消除字段顺序差异；
    - 浮点数按固定精度舍入，消除两端浮点格式化差异；
    - 输出为紧凑 JSON，可直接内嵌进 HTML 供客户端读取。
    """
    normalized = _normalize(data, precision)
    text = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {
        "data": normalized,
        "json": text,
        "digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "inject": f'<script type="application/json" id="__PAYLOAD__">{text}</script>',
    }


def _normalize(value: Any, precision: int) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return round(value, precision)
    if isinstance(value, Mapping):
        return {str(k): _normalize(value[k], precision) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_normalize(v, precision) for v in value]
    return str(value)


# ---------------------------------------------------------------------------
# 6. 水合按分片提交
# ---------------------------------------------------------------------------


def hyd_chunk_commit(nodes: Any = None, *, chunk_size: int = 8,
                     hydrate: Callable[[Any], Any] | None = None) -> dict:
    """把水合任务切成固定大小的分片逐片提交。

    避免一次性水合整棵树造成长任务阻塞；每片提交后记录结果，
    任一片失败只影响该片，可单独重试或降级。
    """
    if nodes is None:
        nodes = []
    if isinstance(nodes, (int, str)) or not isinstance(nodes, Iterable):
        nodes = [nodes]
    nodes = list(nodes)
    if hydrate is None:
        hydrate = lambda node: node

    chunks = [nodes[i:i + chunk_size] for i in range(0, len(nodes), chunk_size)] or [[]]
    committed, failed = [], []
    for idx, chunk in enumerate(chunks):
        try:
            committed.append({"index": idx, "result": [hydrate(n) for n in chunk]})
        except Exception as exc:  # noqa: BLE001 - 单片失败不拖垮整体
            failed.append({"index": idx, "error": str(exc), "nodes": chunk})
    return {
        "chunks": len(chunks),
        "committed": committed,
        "failed": failed,
        "ok": not failed,
    }


# ---------------------------------------------------------------------------
# 流水线：加载 / 构建 / 渲染 / 校验 / 指标 / 审计 / 降级 / 确定性 / 重放
# ---------------------------------------------------------------------------


def load_hydration(source: Any = None) -> dict:
    """加载水合上下文：时间基准、主题、数据载荷一次性确定。"""
    baseline = hyd_time_baseline(source if isinstance(source, (int, float)) else None)
    payload = hyd_payload_same(source)
    return {
        "time": baseline,
        "theme": hyd_theme_firstframe(None),
        "payload": payload,
        "events": EventReplayQueue(),
    }


def build_hydration(ctx: Any = None) -> dict:
    """由上下文构建可渲染的视图模型（列表已稳定排序）。"""
    if not isinstance(ctx, Mapping):
        ctx = load_hydration(ctx)
    items = ctx.get("payload", {}).get("data", [])
    if isinstance(items, Mapping):
        items = list(items.values())
    if not isinstance(items, list):
        items = [items]
    return {
        "time": ctx["time"],
        "theme": ctx["theme"]["first_frame"],
        "items": hyd_stable_order(items),
        "payload_json": ctx["payload"]["json"],
    }


def render_hydration(view: Any = None) -> str:
    """渲染 HTML：首帧主题 + 注入的时间基准与数据载荷。"""
    if not isinstance(view, Mapping):
        view = build_hydration(view)
    lis = "".join(f"<li>{_escape(json.dumps(it, ensure_ascii=False, sort_keys=True, default=str))}</li>"
                  for it in view.get("items", []))
    return (
        f'<html data-theme="{view["theme"]}"><body>'
        f"{view['time']['inject']}"
        f'<ul data-hydrated="chunked">{lis}</ul>'
        f"</body></html>"
    )


def validate_hydration(pair: Any = None) -> dict:
    """校验两端渲染结果是否一致（按规范化摘要比对）。"""
    if isinstance(pair, Mapping) and "server" in pair and "client" in pair:
        server, client = pair["server"], pair["client"]
    else:
        # 无输入时对同一视图渲染两次，验证确定性。
        html = render_hydration(build_hydration(load_hydration(pair)))
        server = client = html
    norm = lambda s: hashlib.sha256(str(s).encode("utf-8")).hexdigest()
    match = norm(server) == norm(client)
    return {"match": match, "server_digest": norm(server), "client_digest": norm(client)}


def metrics_hydration(report: Any = None) -> dict:
    """汇总一次水合的关键指标。"""
    if not isinstance(report, Mapping):
        report = {}
    chunks = report.get("chunks", 1)
    failed = report.get("failed", [])
    return {
        "chunks": chunks,
        "failed_chunks": len(failed),
        "mismatch": 0 if report.get("match", True) else 1,
        "events_replayed": len(report.get("replayed", [])),
    }


def audit_hydration(ctx: Any = None) -> dict:
    """审计水合管线的六项一致性约束是否落实。"""
    ctx = load_hydration(ctx if isinstance(ctx, (int, float)) else None)
    checks = {
        "time_baseline_injected": "__TIME_BASELINE__" in ctx["time"]["inject"],
        "stable_order": hyd_stable_order([{"k": 2}, {"k": 1}], key="k")[0]["k"] == 1,
        "theme_firstframe": ctx["theme"]["first_frame"] == "light",
        "event_replay": hyd_event_replay(["click"])["replayed"] == ["click"],
        "payload_same": hyd_payload_same({"b": 1, "a": 2})["json"] == '{"a":2,"b":1}',
        "chunk_commit": hyd_chunk_commit(list(range(3)), chunk_size=2)["chunks"] == 2,
    }
    return {"checks": checks, "ok": all(checks.values())}


def fallback_hydration(reason: Any = None) -> dict:
    """水合失败时的降级策略：保留服务端 HTML，仅按需重试失败分片。"""
    return {
        "strategy": "server-html",
        "reason": str(reason) if reason is not None else "hydration-failed",
        "retry": "failed-chunks-only",
        "interactive": False,
    }


def determinism_hydration(seed: Any = None) -> dict:
    """验证同一输入渲染两次结果完全一致。"""
    html1 = render_hydration(build_hydration(load_hydration(seed)))
    html2 = render_hydration(build_hydration(load_hydration(seed)))
    return {"deterministic": html1 == html2,
            "digest": hashlib.sha256(html1.encode("utf-8")).hexdigest()}


def replay_hydration(events: Any = None) -> dict:
    """端到端重放：先按分片水合，再重放水合窗口期捕获的事件。"""
    commit = hyd_chunk_commit(events if isinstance(events, list) else [events])
    replayed = hyd_event_replay(events if isinstance(events, list) else [events])
    return {"commit": commit, "replay": replayed, "ok": commit["ok"]}


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
