"""人員の応援の判断（要件定義書 12.1、詳細設計書 12.2）。数字の計算はプログラムで行い、AI にさせない。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass
class HourForecast:
    date: str
    hour: int
    avg_sales: int        # 予測した売上（円）。年単位なら前の年の同じ時期×伸び、なければ過去4週の平均
    needed: int           # 必要人数
    scheduled: int        # シフトの人数
    short: int            # 不足人数（0以上）
    basis: list[str]      # 根拠にした日付


def forecast_day(target: date, hours: list[int], sales_by_date_hour: dict[tuple[str, int], int],
                 scheduled_by_hour: dict[int, int], sales_per_staff: int, weeks: int = 4,
                 min_staff: int = 1) -> list[HourForecast]:
    """過去 weeks 週の同じ曜日・同じ時間帯の売上平均 ÷ 1人あたり売上の目安 → 切り上げて必要人数。

    データがない週は平均に入れない。どの週にもデータがなければ min_staff とする。
    """
    if sales_per_staff <= 0:
        raise ValueError("1人あたり売上の目安（support.sales_per_staff）を設定してください")
    past = [(target - timedelta(weeks=w)).isoformat() for w in range(1, weeks + 1)]
    out = []
    for h in hours:
        vals = [sales_by_date_hour[(d, h)] for d in past if (d, h) in sales_by_date_hour]
        avg = round(sum(vals) / len(vals)) if vals else 0
        needed = max(min_staff, math.ceil(avg / sales_per_staff)) if vals else min_staff
        sched = scheduled_by_hour.get(h, 0)
        out.append(HourForecast(target.isoformat(), h, avg, needed, sched, max(0, needed - sched),
                                [d for d in past if (d, h) in sales_by_date_hour]))
    return out


# 特別な日（前の年の「同じ日付」で比べる日）。祝日は主なものだけ（仮データの作り方と同じ）
_HOLIDAYS = {(1, 1), (1, 2), (1, 3), (2, 11), (2, 23), (4, 29), (5, 3), (5, 4), (5, 5), (5, 6), (8, 11), (8, 13),
             (8, 14), (8, 15), (11, 3), (11, 23), (12, 31)}


def is_special_day(d: date) -> bool:
    """祝日・年末（12/24〜31）・正月（1/1〜3）・お盆（8/10〜16）・節分（2/1〜3）。"""
    md = (d.month, d.day)
    return (md in _HOLIDAYS or (d.month == 12 and d.day >= 24) or (d.month == 1 and d.day <= 3)
            or (d.month == 8 and 10 <= d.day <= 16) or (d.month == 2 and d.day <= 3))


def _last_year(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:  # 2/29
        return d.replace(year=d.year - 1, day=28)


def _day_total(d: date, hours: list[int], data: dict[tuple[str, int], int]) -> int | None:
    vals = [data.get((d.isoformat(), h)) for h in hours]
    return sum(vals) if all(v is not None for v in vals) else None


def _weekday_factors(target: date, hours: list[int], data: dict[tuple[str, int], int]) -> dict[int, float] | None:
    """直前1年のふつうの日から、曜日ごとの客の多さ（平均を1とした比）を出す。"""
    by_wd: dict[int, list[int]] = {i: [] for i in range(7)}
    for i in range(1, 366):
        d = target - timedelta(days=i)
        if is_special_day(d):
            continue
        tot = _day_total(d, hours, data)
        if tot:
            by_wd[d.weekday()].append(tot)
    if any(len(v) < 4 for v in by_wd.values()):
        return None
    allv = [x for v in by_wd.values() for x in v]
    m = sum(allv) / len(allv)
    return {k: (sum(v) / len(v)) / m for k, v in by_wd.items()}


def forecast_day_yearly(target: date, hours: list[int], sales_by_date_hour: dict[tuple[str, int], int],
                        scheduled_by_hour: dict[int, int], sales_per_staff: int, min_staff: int = 1,
                        growth_limits: tuple[float, float] = (0.8, 1.3)) -> list[HourForecast]:
    """混んでから人を呼んでも遅いので、シフトを作る段階で前もって足りない時間を出す予測。

    - ふつうの日：直近8週の同じ曜日の「1日の合計」の中央値 × 時間ごとの割合（直近8週の平均）
      （中央値なので雨の日などの外れに強い。合計と割合に分けるので時間ごとのゆらぎに強い）
    - 特別な日（祝日・年末・正月・お盆・節分）：前の年の同じ日付の1日の合計を、曜日の違いで直し
      （÷ 前年のその曜日の係数 × 今年の曜日の係数）、前年のその日の時間の割合 × 伸び（直近8週 ÷ 前年の同じ8週）
    - データが足りなければ、過去4週の同じ曜日の平均（forecast_day）にする

    検証（仮データ6通り×前半・後半、9〜20時の会計数のずれの平均）：
      ふつうの日 9.5〜9.7%（過去4週の平均なら 10.3〜11.7%）、特別な日 13.2%（前の年の同じ日付そのままなら 20.4%）
    """
    if sales_per_staff <= 0:
        raise ValueError("1人あたり売上の目安（support.sales_per_staff）を設定してください")
    data = sales_by_date_hour
    fallback = {f.hour: f for f in forecast_day(target, hours, data, scheduled_by_hour,
                                                sales_per_staff, min_staff=min_staff)}
    weeks8 = [target - timedelta(weeks=w) for w in range(1, 9)]
    pred: dict[int, float] | None = None
    basis: list[str] = []
    if is_special_day(target):
        ly = _last_year(target)
        ly_tot = _day_total(ly, hours, data)
        wf = _weekday_factors(target, hours, data)
        if ly_tot and wf:
            pairs = [(_day_total(r, hours, data), _day_total(r - timedelta(weeks=52), hours, data)) for r in weeks8]
            pairs = [(a, b) for a, b in pairs if a and b]
            growth = 1.0
            if pairs:
                growth = min(growth_limits[1], max(growth_limits[0], sum(a for a, _ in pairs) / sum(b for _, b in pairs)))
            day = ly_tot / wf[ly.weekday()] * wf[target.weekday()] * growth
            pred = {h: day * data[(ly.isoformat(), h)] / ly_tot for h in hours}
            basis = [ly.isoformat(), f"前の年の同じ日付・曜日の違いを補正・伸び{growth:.2f}倍"]
    else:
        days = [d for d in weeks8 if _day_total(d, hours, data)]
        if len(days) >= 2:
            tots = sorted(_day_total(d, hours, data) for d in days)
            n = len(tots)
            med = tots[n // 2] if n % 2 else (tots[n // 2 - 1] + tots[n // 2]) / 2
            pred = {h: med * sum(data[(d.isoformat(), h)] / _day_total(d, hours, data) for d in days) / n
                    for h in hours}
            basis = [d.isoformat() for d in days] + ["直近8週の1日の合計の中央値×時間の割合"]
    if pred is None:
        return list(fallback.values())
    out = []
    for h in hours:
        avg = round(pred[h])
        needed = max(min_staff, math.ceil(avg / sales_per_staff))
        sched = scheduled_by_hour.get(h, 0)
        out.append(HourForecast(target.isoformat(), h, avg, needed, sched, max(0, needed - sched), basis))
    return out


def is_rush(recent_count: int, usual_avg: float, ratio: float = 1.5) -> bool:
    """（参考。見張りでは既定で使わない：混んでから呼んでも遅いため）直近30分の会計数が、いつもの同じ時間帯の平均の ratio 倍を超えたら混雑。"""
    if usual_avg <= 0:
        return False
    return recent_count > usual_avg * ratio
