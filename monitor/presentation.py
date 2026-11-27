"""面向使用者的只读显示。"""

from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext


def mask_login(login) -> str:
    text = str(login or "")
    return "••••" + (text[-4:] if len(text) > 4 else "")


def format_time(epoch) -> str:
    if epoch is None:
        return "—"
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _two_decimals(value):
    try:
        text = str(value)
        if len(text) > 1024:
            return None
        number = Decimal(text)
        if not number.is_finite() or number.adjusted() > 308:
            return None
        with localcontext(rounding=ROUND_HALF_UP):
            formatted = format(number, '.2f')
        return '0.00' if formatted == '-0.00' else formatted
    except (ValueError, InvalidOperation):
        return None


def format_percent(value):
    formatted = _two_decimals(value)
    return formatted + '%' if formatted is not None else '—'


def format_usd_profit(value):
    formatted = _two_decimals(value)
    if formatted is None:
        return '—'
    return formatted if formatted.startswith('-') or formatted == '0.00' else '+' + formatted


def signed_usd_profit(currency, profit):
    from .store import as_usd_profit

    try:
        return format_usd_profit(as_usd_profit(currency, profit))
    except ValueError:
        return '—'


def margin_preview(event):
    try:
        used = Decimal(str(event.get("margin")))
        if used.is_finite():
            if used.is_zero():
                return "不适用（无保证金占用）"
            if used > 0:
                percentage = format_percent(event.get("margin_level"))
                if percentage != '—':
                    return percentage
    except (TypeError, InvalidOperation, ValueError):
        pass
    return "暂无有效读数"
