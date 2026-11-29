"""复现 DNS 超过 socket timeout 的情形，检查等待上限和并发容量。"""

from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Event

from etf_ai import stock_io


def test_blocked_source_returns_and_retains_its_slot_until_done(monkeypatch):
    """超时调用无法占用更多后台线程；底层结束后下一次恢复正常。"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        slots = BoundedSemaphore(1)
        monkeypatch.setattr(stock_io, "_WORKERS", pool)
        monkeypatch.setattr(stock_io, "_SLOTS", slots)
        release = Event()
        ran = Event()
        try:
            assert (
                stock_io.read_with_deadline(release.wait, timeout=0.02, fallback="超时")
                == "超时"
            )
            assert (
                stock_io.read_with_deadline(ran.set, timeout=1, fallback="忙") == "忙"
            )
            assert not ran.is_set()
        finally:
            release.set()
        pool.submit(lambda: None).result(timeout=2)
        assert stock_io.read_with_deadline(lambda: 42, timeout=1, fallback=None) == 42
