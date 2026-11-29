"""给五股公开来源设置包含域名解析在内的实际等待上限。"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import BoundedSemaphore

# 系统 DNS 解析可能不受 HTTP 超时控制。槽位随真正结束的请求释放，阻塞期间不积压任务。
_WORKERS = ThreadPoolExecutor(max_workers=16, thread_name_prefix="stock-public-source")
_SLOTS = BoundedSemaphore(16)


def read_with_deadline(fetch, *, timeout, fallback):
    """在限时内取回单个来源，慢源或槽位已满时由调用方给出对应的缺数结果。"""
    if not _SLOTS.acquire(blocking=False):
        return fallback
    try:
        future = _WORKERS.submit(fetch)
    except RuntimeError:
        _SLOTS.release()
        return fallback
    future.add_done_callback(lambda _: _SLOTS.release())
    try:
        return future.result(timeout=timeout)
    except TimeoutError:
        future.cancel()
        return fallback
