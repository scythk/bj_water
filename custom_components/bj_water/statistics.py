"""External long-term statistics sync for Beijing Water Energy Dashboard integration."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from .const import DOMAIN, LOGGER


def _parse_float(value: Any) -> float | None:
    """Safely parse a numeric value into a non-negative float."""
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0:
        return None
    return parsed


def _parse_cycles(
    cycle_data: dict[str, Any],
) -> list[tuple[tuple[int, int], float, float]]:
    """Extract and sort ((year, month), usage_m3, cost_cny) from billing cycles."""
    by_month: dict[tuple[int, int], tuple[float, float]] = {}
    for cycle_date, cycle in cycle_data.items():
        if not isinstance(cycle, dict):
            continue
        parts = str(cycle_date)[:7].split("-")
        if len(parts) != 2:
            continue
        try:
            ym = (int(parts[0]), int(parts[1]))
            if not (1 <= ym[1] <= 12):
                continue
        except ValueError:
            continue

        meter = cycle.get("meter") or {}
        fee = cycle.get("fee") or {}
        usage = _parse_float(meter.get("usage"))
        amount = _parse_float(fee.get("amount"))
        if usage is None:
            continue
        by_month[ym] = (usage, amount if amount is not None else 0.0)

    return sorted(
        ((ym, vals[0], vals[1]) for ym, vals in by_month.items()),
        key=lambda x: x[0],
    )


def _row_start_ts(row: dict[str, Any]) -> float:
    """Normalize a StatisticsRow start field to a Unix timestamp."""
    start = row["start"]
    if isinstance(start, (int, float)):
        return float(start)
    if isinstance(start, datetime):
        return start.timestamp()
    return 0.0


def _window_unchanged(
    stats: list[StatisticData],
    existing_map: dict[int, tuple[float | None, float | None]],
) -> bool:
    """Check whether all computed statistics already match stored values."""
    if not stats:
        return True
    for item in stats:
        ts = int(item["start"].timestamp())
        if ts not in existing_map:
            return False
        old_state, old_sum = existing_map[ts]
        if old_state is None or old_sum is None:
            return False
        if abs(old_state - item["state"]) > 1e-4 or abs(old_sum - item["sum"]) > 1e-4:
            return False
    return True


async def async_update_water_statistics(
    hass: HomeAssistant,
    user_code: str,
    data: dict[str, Any] | None,
) -> None:
    """Sync billing-cycle water usage & cost to HA external long-term statistics."""
    if not data or not isinstance(data, dict):
        return
    if "recorder" not in hass.config.components:
        return

    try:
        recorder = get_instance(hass)
    except KeyError:
        return

    cycles = _parse_cycles(data.get("cycle") or {})
    if not cycles:
        return

    local_tz = dt_util.get_default_time_zone()
    currency = hass.config.currency or "CNY"
    vol_stat_id = f"{DOMAIN}:{user_code}_water_consumption"
    cost_stat_id = f"{DOMAIN}:{user_code}_water_cost"

    vol_meta = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"北京水费 {user_code} 用水量",
        source=DOMAIN,
        statistic_id=vol_stat_id,
        unit_class=VolumeConverter.UNIT_CLASS,
        unit_of_measurement=UnitOfVolume.CUBIC_METERS,
    )
    cost_meta = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"北京水费 {user_code} 水费",
        source=DOMAIN,
        statistic_id=cost_stat_id,
        unit_class=None,
        unit_of_measurement=currency,
    )

    last_vol = await recorder.async_add_executor_job(
        get_last_statistics, hass, 1, vol_stat_id, True, {"sum"}
    )
    is_initial_import = not bool(last_vol.get(vol_stat_id))

    earliest_year, earliest_month = cycles[0][0]
    earliest_start = datetime(
        earliest_year, earliest_month, 1, 0, 0, 0, tzinfo=local_tz
    )

    vol_stats: list[StatisticData] = []
    cost_stats: list[StatisticData] = []

    if is_initial_import:
        baseline_start = earliest_start - timedelta(hours=1)
        vol_stats.append(StatisticData(start=baseline_start, state=0.0, sum=0.0))
        cost_stats.append(StatisticData(start=baseline_start, state=0.0, sum=0.0))

        running_vol = 0.0
        running_cost = 0.0
        for (year, month), usage, cost in cycles:
            start = datetime(year, month, 1, 0, 0, 0, tzinfo=local_tz)
            running_vol = round(running_vol + usage, 4)
            running_cost = round(running_cost + cost, 4)
            vol_stats.append(StatisticData(start=start, state=usage, sum=running_vol))
            cost_stats.append(StatisticData(start=start, state=cost, sum=running_cost))

        async_add_external_statistics(hass, vol_meta, vol_stats)
        async_add_external_statistics(hass, cost_meta, cost_stats)
        LOGGER.info("已初始化北京水费外部长期统计（共 %d 个数据点）", len(vol_stats))
        return

    # Sliding-window anchor recompute: anchor strictly before earliest_start
    query_start = earliest_start - timedelta(days=400)
    existing = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        query_start,
        None,
        {vol_stat_id, cost_stat_id},
        "hour",
        None,
        {"state", "sum"},
    )

    earliest_ts = earliest_start.timestamp()
    vol_rows = existing.get(vol_stat_id, [])
    cost_rows = existing.get(cost_stat_id, [])

    anchor_vol_rows = [r for r in vol_rows if _row_start_ts(r) < earliest_ts]
    anchor_cost_rows = [r for r in cost_rows if _row_start_ts(r) < earliest_ts]

    running_vol = (
        float(anchor_vol_rows[-1]["sum"])
        if anchor_vol_rows and anchor_vol_rows[-1].get("sum") is not None
        else 0.0
    )
    running_cost = (
        float(anchor_cost_rows[-1]["sum"])
        if anchor_cost_rows and anchor_cost_rows[-1].get("sum") is not None
        else 0.0
    )

    existing_vol_window = {
        int(_row_start_ts(r)): (r.get("state"), r.get("sum"))
        for r in vol_rows
        if _row_start_ts(r) >= earliest_ts
    }
    existing_cost_window = {
        int(_row_start_ts(r)): (r.get("state"), r.get("sum"))
        for r in cost_rows
        if _row_start_ts(r) >= earliest_ts
    }

    for (year, month), usage, cost in cycles:
        start = datetime(year, month, 1, 0, 0, 0, tzinfo=local_tz)
        running_vol = round(running_vol + usage, 4)
        running_cost = round(running_cost + cost, 4)
        vol_stats.append(StatisticData(start=start, state=usage, sum=running_vol))
        cost_stats.append(StatisticData(start=start, state=cost, sum=running_cost))

    if not _window_unchanged(vol_stats, existing_vol_window):
        async_add_external_statistics(hass, vol_meta, vol_stats)
        LOGGER.debug("已更新北京水费用水量外部统计（%d 个账期）", len(vol_stats))

    if not _window_unchanged(cost_stats, existing_cost_window):
        async_add_external_statistics(hass, cost_meta, cost_stats)
        LOGGER.debug("已更新北京水费费用外部统计（%d 个账期）", len(cost_stats))
