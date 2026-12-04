"""
Alert Deduplicator and Re-Alert Manager.
Guarantees at most 1 alert per symbol per trigger type per calendar day,
while allowing optional re-alerts if the stock continues to rally (+X% above prior alert).
Survives process restarts via persistent database storage.
"""

from datetime import date, datetime
from typing import Dict, Tuple, Optional
import pytz
from loguru import logger
from config.settings import settings
from signals.models import BreakoutSignal
from storage.repository import Repository

KOLKATA_TZ = pytz.timezone(settings.TIMEZONE)


class AlertDeduplicator:
    def __init__(self, repository: Repository):
        self.repo = repository
        # In-memory fast cache: (symbol, date, trigger_label) -> highest_alerted_ltp
        self._cache: Dict[Tuple[str, date, str], float] = {}
        self._initialized: bool = False

    def _get_current_date(self) -> date:
        return datetime.now(KOLKATA_TZ).date()

    async def warm_up(self, today: Optional[date] = None) -> None:
        """Load today's already dispatched alerts from DB into cache."""
        if today is None:
            today = self._get_current_date()

        try:
            self._cache.clear()
            db_alerts = await self.repo.get_alerts_by_date(today)
            for alert in db_alerts:
                key = (alert.symbol, alert.alert_date, alert.trigger_types)
                side = getattr(alert, "side", "BUY")
                if key not in self._cache:
                    self._cache[key] = alert.ltp
                elif side == "SELL":
                    self._cache[key] = min(self._cache[key], alert.ltp)
                else:
                    self._cache[key] = max(self._cache[key], alert.ltp)
            self._initialized = True
            logger.info(f"Alert deduplicator warmed up with {len(self._cache)} records for {today}.")
        except Exception as e:
            logger.warning(f"Could not warm up alert deduplicator: {e}")

    async def should_alert(self, signal: BreakoutSignal, today: Optional[date] = None) -> Tuple[bool, str]:
        """
        Determine if an alert should be dispatched.
        Returns: (should_send, reason)
        """
        if not settings.DEDUPLICATE_PER_DAY:
            return True, "Deduplication disabled"

        if today is None:
            today = self._get_current_date()

        key = (signal.symbol, today, signal.trigger_label)

        side = getattr(signal, "side", "BUY")

        def _is_further_move(last_ltp: float) -> Tuple[bool, float]:
            if last_ltp <= 0:
                return False, 0.0
            if side == "SELL":
                pct_move = ((last_ltp - signal.ltp) / last_ltp) * 100.0
            else:
                pct_move = ((signal.ltp - last_ltp) / last_ltp) * 100.0
            return pct_move >= settings.RE_ALERT_THRESHOLD_PCT, pct_move

        # Check in-memory cache
        if key in self._cache:
            last_alerted_ltp = self._cache[key]
            
            # Check re-alert eligibility
            if settings.ALLOW_RE_ALERT_ON_NEW_HIGH:
                should_re, pct_gain = _is_further_move(last_alerted_ltp)
                if should_re:
                    return True, f"Re-alert triggered ({pct_gain:+.2f}% extension from previous alert price ₹{last_alerted_ltp:.2f})"
                else:
                    return False, f"Already alerted today at ₹{last_alerted_ltp:.2f} (extension {pct_gain:.2f}% < threshold {settings.RE_ALERT_THRESHOLD_PCT}%)"
            else:
                return False, f"Already alerted for {signal.trigger_label} today"

        # Check database directly if not in memory
        db_records = await self.repo.get_today_alerts_for_symbol(signal.symbol, today)
        for r in db_records:
            if r.trigger_types == signal.trigger_label:
                self._cache[key] = r.ltp
                if settings.ALLOW_RE_ALERT_ON_NEW_HIGH:
                    should_re, pct_gain = _is_further_move(r.ltp)
                    if should_re:
                        return True, f"Re-alert triggered ({pct_gain:+.2f}% extension from ₹{r.ltp:.2f})"
                    return False, f"Already logged in DB today at ₹{r.ltp:.2f}"
                return False, f"Already logged in DB today for {signal.trigger_label}"

        return True, "New breakout today"

    def record_alert_dispatched(self, signal: BreakoutSignal, today: Optional[date] = None) -> None:
        """Update cache upon successful dispatch."""
        if today is None:
            today = self._get_current_date()
        key = (signal.symbol, today, signal.trigger_label)
        side = getattr(signal, "side", "BUY")
        if key not in self._cache:
            self._cache[key] = signal.ltp
        elif side == "SELL":
            self._cache[key] = min(self._cache[key], signal.ltp)
        else:
            self._cache[key] = max(self._cache[key], signal.ltp)
