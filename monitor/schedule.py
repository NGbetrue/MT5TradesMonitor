"""Recurring monitoring periods in the current Windows user's local time zone."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
import time


_CLOCK = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')


@dataclass(frozen=True)
class MonitorSchedule:
    mode: str = 'all_day'
    start: str = '09:00'
    end: str = '18:00'

    def __post_init__(self):
        if self.mode not in ('all_day', 'daily'):
            raise ValueError('监控方式须为全天或每日时段。')
        if any(not isinstance(value, str) or not _CLOCK.fullmatch(value) for value in (self.start, self.end)):
            raise ValueError('监控时间须为 HH:MM 格式，例如 09:00 或 18:30。')
        if self.mode == 'daily' and self.start == self.end:
            raise ValueError('每日开始和结束时间不能相同；全天监控请选“全天”。')

    def active_at(self, timestamp=None) -> bool:
        return self.session_at(timestamp) is not None

    def session_at(self, timestamp=None) -> str | None:
        if self.mode == 'all_day':
            return 'all_day'
        try:
            local = datetime.fromtimestamp(time.time() if timestamp is None else timestamp)
        except (ValueError, OverflowError, TypeError, OSError):
            raise ValueError('监控机本地时间无效，不能判断监控时段。') from None
        minute = f'{local.hour:02}:{local.minute:02}'
        day = local.date()
        if self.start < self.end:
            if not self.start <= minute < self.end:
                return None
        elif minute < self.end:
            day -= timedelta(days=1)
        elif minute < self.start:
            return None
        return f'{day.isoformat()}@{self.start}-{self.end}'
