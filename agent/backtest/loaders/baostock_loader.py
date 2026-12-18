"""BaoStock loader: free, no-auth A-share data via TCP protocol.

BaoStock (http://baostock.com) uses its own TCP protocol (not HTTP),
bypassing CDN IP blocks that affect HTTP-based data sources like
eastmoney.com.  Completely free, no API token required.

Covers: A-shares (SH/SZ), does NOT cover HK/US/crypto.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
import zlib
from typing import Dict, List, Optional

import pandas as pd

from backtest.loaders._intervals import normalize_interval, resample_ohlcv
from backtest.loaders.base import cached_loader_fetch, validate_date_range
from backtest.loaders.registry import register
from backtest.loaders.source_health import is_cooling_down, record_failure, record_success

logger = logging.getLogger(__name__)

# BaoStock uses a process-global ``context.default_socket`` with no internal
# synchronization, no socket timeout, and an infinite ``while True: recv()``
# loop when the remote peer closes early (EOF -> b""). Serialize access and
# patch ``socketutil`` with bounded timeouts + EOF detection.
_BAOSTOCK_LOCK = threading.RLock()
_BAOSTOCK_SOCKET_TIMEOUT_S = 10.0
_BAOSTOCK_MSG_DEADLINE_S = 25.0
_SOCKETUTIL_PATCHED = False


def _close_baostock_default_socket(context_mod) -> None:
    sock = getattr(context_mod, "default_socket", None)
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass
    setattr(context_mod, "default_socket", None)


def _ensure_baostock_socket_guard(
    timeout: float = _BAOSTOCK_SOCKET_TIMEOUT_S,
    deadline_s: float = _BAOSTOCK_MSG_DEADLINE_S,
) -> None:
    """Idempotently patch ``baostock.util.socketutil`` against infinite hangs/EOF spins."""
    global _SOCKETUTIL_PATCHED
    if _SOCKETUTIL_PATCHED:
        return

    import baostock.common.contants as cons
    import baostock.common.context as context
    import baostock.util.socketutil as socketutil

    def _safe_connect(self, api_key: str) -> None:
        _close_baostock_default_socket(context)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        host = (
            cons.BAOSTOCK_VIP_SERVER_IP
            if str(api_key or "").startswith("bs-")
            else cons.BAOSTOCK_SERVER_IP
        )
        try:
            sock.connect((host, cons.BAOSTOCK_SERVER_PORT))
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            setattr(context, "default_socket", None)
            logger.warning("baostock connect failed (%s:%s): %s", host, cons.BAOSTOCK_SERVER_PORT, exc)
            return
        setattr(context, "default_socket", sock)

    def _safe_get_default_socket():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((cons.BAOSTOCK_SERVER_IP, cons.BAOSTOCK_SERVER_PORT))
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            logger.warning("baostock default socket connect failed: %s", exc)
            return None
        return sock

    def _safe_send_msg(msg: str):
        default_socket = getattr(context, "default_socket", None)
        if default_socket is None:
            return None
        try:
            try:
                default_socket.settimeout(timeout)
            except OSError:
                pass
            default_socket.sendall((msg + "\n").encode("utf-8"))
            receive = bytearray()
            started = time.monotonic()
            while True:
                if (time.monotonic() - started) > deadline_s:
                    raise TimeoutError(f"baostock recv exceeded {deadline_s:.1f}s deadline")
                chunk = default_socket.recv(8192)
                if not chunk:
                    raise ConnectionError("baostock server closed connection unexpectedly (EOF)")
                receive.extend(chunk)
                if receive.endswith(b"<![CDATA[]]>\n"):
                    break

            raw = bytes(receive)
            head_bytes = raw[0 : cons.MESSAGE_HEADER_LENGTH]
            head_str = head_bytes.decode("utf-8", errors="replace")
            head_arr = head_str.split(cons.MESSAGE_SPLIT)
            if len(head_arr) > 2 and head_arr[1] in cons.COMPRESSED_MESSAGE_TYPE_TUPLE:
                head_inner_length = int(head_arr[2])
                compressed = raw[
                    cons.MESSAGE_HEADER_LENGTH : cons.MESSAGE_HEADER_LENGTH + head_inner_length
                ]
                body_str = zlib.decompress(compressed).decode("utf-8", errors="replace")
                return head_str + body_str
            return raw.decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 — match socketutil contract (return None)
            logger.warning("baostock socket send/recv aborted: %s", exc)
            _close_baostock_default_socket(context)
            return None

    socketutil.SocketUtil.connect = _safe_connect
    socketutil.get_default_socket = _safe_get_default_socket
    socketutil.send_msg = _safe_send_msg
    _SOCKETUTIL_PATCHED = True

#: BaoStock minute frequencies.  There is no 1-minute feed and no 4-hour feed,
#: so ``1m`` is rejected and ``4H`` is aggregated from 60-minute bars.
_INTERVAL_MAP = {
    "1D": "d",
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "1H": "60",
}

_DAILY_FIELDS = "date,open,high,low,close,volume,amount"
_MINUTE_FIELDS = "date,time,open,high,low,close,volume,amount"


def _is_a_share(code: str) -> bool:
    # Support both baostock native format (sh.601398) and tushare-style suffix (601398.SH)
    code_lower = code.lower()
    return (
        code_lower.startswith(("sh.", "sz."))
        or code.upper().endswith((".SZ", ".SH"))
    )


@register
class DataLoader:
    """BaoStock A-share OHLCV loader (free, TCP protocol, no auth)."""

    name = "baostock"
    markets = {"a_share"}
    requires_auth = False
    #: BaoStock is the only free source with long intraday history (5-minute
    #: bars back to the 1990s), but it has no 1-minute bar.
    SUPPORTED_INTERVALS = frozenset({"1D", "5m", "15m", "30m", "1H", "4H"})

    def is_available(self) -> bool:
        """Available if baostock is installed."""
        try:
            import baostock  # noqa: F401
            return True
        except ImportError:
            return False

    def __init__(self) -> None:
        pass

    def fetch(
        self,
        codes: List[str],
        start_date: str,
        end_date: str,
        *,
        interval: str = "1D",
        fields: Optional[List[str]] = None,
    ) -> Dict[str, pd.DataFrame]:
        """Fetch OHLCV data via BaoStock.

        Args:
            codes: Symbol list (e.g. ["601595.SH", "000001.SZ"]).
            start_date: YYYY-MM-DD.
            end_date: YYYY-MM-DD.
            interval: Bar size (1D / 5m / 15m / 30m / 1H; 4H is aggregated
                from 60-minute bars).
            fields: Ignored.

        Returns:
            Mapping symbol -> OHLCV DataFrame.
        """
        validate_date_range(start_date, end_date)

        interval = normalize_interval(interval)
        token = "1H" if interval == "4H" else interval
        frequency = _INTERVAL_MAP.get(token)
        if frequency is None:
            logger.warning(
                "baostock supports %s; rejecting interval=%s",
                sorted(_INTERVAL_MAP), interval,
            )
            return {}

        import baostock as bs
        import baostock.common.context as bs_context

        with _BAOSTOCK_LOCK:
            _ensure_baostock_socket_guard()
            lg = bs.login()
            if lg.error_code != "0":
                err = RuntimeError(f"baostock login failed ({lg.error_code}): {lg.error_msg}")
                record_failure(self.name, err)
                logger.error("baostock login failed: %s", lg.error_msg)
                _close_baostock_default_socket(bs_context)
                return {}

            result: Dict[str, pd.DataFrame] = {}
            remaining = list(codes)
            try:
                for index, code in enumerate(remaining):
                    if index > 0 and is_cooling_down(self.name):
                        skipped = len(remaining) - index
                        logger.warning(
                            "baostock circuit open; skipping %d remaining symbols", skipped
                        )
                        break
                    try:
                        df = cached_loader_fetch(
                            source=self.name,
                            symbol=code,
                            timeframe=interval,
                            start_date=start_date,
                            end_date=end_date,
                            fields=None,
                            fetch=lambda code=code: self._fetch_one(
                                bs, code, start_date, end_date, frequency
                            ),
                        )
                        if df is not None and not df.empty:
                            if interval == "4H":
                                df = resample_ohlcv(df, "4H", symbol=code)
                            result[code] = df
                            record_success(self.name)
                    except Exception as exc:
                        record_failure(self.name, exc)
                        logger.warning("baostock failed for %s: %s", code, exc)
            finally:
                try:
                    if getattr(bs_context, "default_socket", None) is not None:
                        bs.logout()
                finally:
                    _close_baostock_default_socket(bs_context)

            return result

    def _fetch_one(
        self, bs, code: str, start_date: str, end_date: str, frequency: str = "d",
    ) -> Optional[pd.DataFrame]:
        """Fetch a single A-share symbol at *frequency* ("d"/"5"/"15"/"30"/"60")."""
        if not _is_a_share(code):
            return None

        # Support baostock native format (sh.601398 / sz.000001)
        # and tushare-style suffix (601398.SH / 000001.SZ)
        code_lower = code.lower()
        if code_lower.startswith("sh.") or code_lower.startswith("sz."):
            bs_code = code_lower
        else:
            parts = code.upper().split(".")
            symbol = parts[0]
            suffix = parts[1] if len(parts) > 1 else ""
            if suffix == "SH":
                bs_code = f"sh.{symbol}"
            elif suffix == "SZ":
                bs_code = f"sz.{symbol}"
            else:
                return None

        minute = frequency != "d"
        rs = bs.query_history_k_data_plus(
            bs_code,
            _MINUTE_FIELDS if minute else _DAILY_FIELDS,
            start_date=start_date,
            end_date=end_date,
            frequency=frequency,
            adjustflag="2",  # 前复权
        )

        if rs.error_code != "0":
            import types

            if isinstance(bs, types.ModuleType):
                import baostock.common.context as bs_context

                if getattr(bs_context, "default_socket", None) is None:
                    raise ConnectionError(f"baostock transport error for {code}: {rs.error_msg}")
            logger.warning("baostock query failed for %s: %s", code, rs.error_msg)
            return None

        rows = []
        while rs.next():
            rows.append(rs.get_row_data())

        if not rows:
            return None

        if minute:
            return _normalize_minute_rows(rows)
        return _normalize_daily_rows(rows)


def _normalize_daily_rows(rows: list[list[str]]) -> pd.DataFrame:
    """Turn BaoStock daily rows into the standard OHLCV frame."""
    df = pd.DataFrame(
        rows, columns=["date", "open", "high", "low", "close", "volume", "amount"]
    )
    df["date"] = pd.to_datetime(df["date"])
    for col in ["open", "high", "low", "close", "volume", "amount"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.rename(columns={"date": "trade_date"})
    df = df.set_index("trade_date").sort_index()
    return df[["open", "high", "low", "close", "volume"]].dropna(
        subset=["open", "high", "low", "close"]
    )


def _normalize_minute_rows(rows: list[list[str]]) -> pd.DataFrame:
    """Turn BaoStock minute rows into the standard OHLCV frame.

    Minute rows carry ``date`` (YYYY-MM-DD) and ``time`` (YYYYMMDDHHMMSSsss) in
    separate columns; the timestamp has to be rebuilt from both, and the
    millisecond tail makes ``format=`` unreliable, so the first 12 digits are
    parsed as ``YYYYMMDDHHMM``.
    """
    df = pd.DataFrame(
        rows, columns=["date", "time", "open", "high", "low", "close", "volume", "amount"]
    )
    stamps = df["time"].astype(str).str.replace(r"\D", "", regex=True).str[:12]
    df["trade_date"] = pd.to_datetime(stamps, format="%Y%m%d%H%M", errors="coerce")
    df = df.dropna(subset=["trade_date"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.set_index("trade_date").sort_index()
    df = df[["open", "high", "low", "close", "volume"]].dropna(
        subset=["open", "high", "low", "close"]
    )
    return df[~df.index.duplicated(keep="last")]
