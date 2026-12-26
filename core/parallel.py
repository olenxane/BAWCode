#该脚本负责同一轮内只读工具调用的并发执行：连续的可并行调用成组，组内线程池并发，结果按原调用顺序返回，写入/命令/需确认的调用是串行屏障
import threading
from concurrent.futures import ALL_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, List, Optional, Sequence

from core import memory as memory_mod
from core import policy
from core import proc
from core import register
from core.log import get_logger

log = get_logger("parallel")

_POLL_SECONDS = 0.2


def settings(config) -> tuple:
    """(是否启用, 并发上限, 可并行工具名集合)；配置缺失走默认"""
    cfg = (getattr(config, "data", None) or {}).get("tools") or {}
    enabled = cfg.get("parallel", True) is not False
    try:
        workers = max(1, int(cfg.get("max_parallel", 6)))
    except (TypeError, ValueError):
        workers = 6
    names = cfg.get("parallel_tools")
    tools = {str(n) for n in names} if isinstance(names, (list, tuple, set)) else set(policy.PARALLEL_TOOLS)
    return enabled, workers, tools


def eligible_call(
    call: dict,
    tools: set,
    evaluate: Callable[[str, dict], tuple],
    tool_filter: Optional[Callable[[str], bool]] = None,
) -> bool:
    """调用可并行：名单内、通过工具面过滤、参数完整且策略判定直接放行"""
    name = str(call.get("name") or "")
    if name not in tools or call.get("args_error"):
        return False
    if tool_filter is not None and not tool_filter(name):
        return False
    args = call.get("arguments")
    if not isinstance(args, dict):
        return False
    action, _ = evaluate(name, args)
    return action == policy.ALLOW


def take_group(calls: Sequence[dict], start: int, is_eligible: Callable[[dict], bool]) -> int:
    """从 start 起连续可并行调用的结束下标（不含）；start 处不可并行返回 start"""
    end = start
    while end < len(calls) and is_eligible(calls[end]):
        end += 1
    return end


def run_group(
    calls: List[dict],
    run_one: Callable[[dict], dict],
    max_workers: int,
    cancelled: Callable[[], bool],
    on_done: Optional[Callable[[dict], None]] = None,
) -> List[Optional[dict]]:
    """并发执行一组调用，返回与 calls 同序的结果；取消时已完成的保留、未完成的为 None。

    工作线程继承调用线程的会话绑定与执行域；取消事件由 run_one（execute_approved_tool）
    在各自线程内下发，不等待未完成线程——其工具自行响应取消后收尾。"""
    session = memory_mod.get_session()
    scope = proc.current_scope()
    results: List[Optional[dict]] = [None] * len(calls)
    lock = threading.Lock()

    def worker(index: int) -> None:
        proc.set_scope(scope)
        try:
            with memory_mod.bind_session(session):
                item = run_one(calls[index])
        except Exception as exc:
            log.error("并行工具 %s 执行异常: %r", calls[index].get("name"), exc)
            item = {"content": f"工具执行错误: {register.truncate_error_text(exc)}"}
        finally:
            proc.clear_scope()
        with lock:
            results[index] = item
        if on_done is not None:
            on_done(item)

    pool = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(calls))), thread_name_prefix="tool-par")
    futures = [pool.submit(worker, i) for i in range(len(calls))]
    try:
        pending = set(futures)
        while pending and not cancelled():
            _done, pending = wait(pending, timeout=_POLL_SECONDS, return_when=ALL_COMPLETED)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results
