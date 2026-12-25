import calendar
from datetime import datetime
import re
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.calculations import get_award_info
from backend.database import (
    Activity,
    Athlete,
    CompetitionEvent,
    CompetitionRegistration,
    HiddenRewardConfig,
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def valid_activity_clause():
    """Return SQLAlchemy filter clause excluding suspicious activities."""
    return (Activity.is_suspicious == False) | (Activity.is_suspicious == None)


def normalize_youtube_embed_url(video_url: Optional[str]) -> Optional[str]:
    """Normalize YouTube watch/short URLs to embed URLs and allow only http/https."""
    if not video_url:
        return None
    cleaned = video_url.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if not (lower.startswith("https://") or lower.startswith("http://")):
        return None

    if "youtube.com/watch?v=" in cleaned:
        try:
            video_id = cleaned.split("v=", 1)[1].split("&", 1)[0].strip()
            if video_id:
                return f"https://www.youtube.com/embed/{video_id}"
        except Exception:
            return cleaned
    elif "youtu.be/" in cleaned:
        try:
            video_id = cleaned.split("youtu.be/", 1)[1].split("?", 1)[0].strip()
            if video_id:
                return f"https://www.youtube.com/embed/{video_id}"
        except Exception:
            return cleaned
    return cleaned


def _parse_iso_date(val: Optional[str], field_name: str) -> datetime:
    cleaned = (val or "").strip()
    if not _DATE_RE.match(cleaned):
        raise ValueError(f"Ngày {field_name} phải theo định dạng YYYY-MM-DD.")
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Ngày {field_name} không hợp lệ: {cleaned}") from exc


def compute_period_bounds(
    period_type: str,
    year: Optional[int] = None,
    month: Optional[int] = None,
    quarter: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    event: Optional[CompetitionEvent] = None,
) -> tuple[str, str, str]:
    """Compute (start_date, end_date, human_label) for a summary period."""
    ptype = (period_type or "").strip().lower()

    if ptype == "month":
        if year is None or month is None or not (1 <= int(month) <= 12):
            raise ValueError("Tháng phải nằm trong khoảng 1 đến 12 và phải chọn Năm.")
        y, m = int(year), int(month)
        _, last_day = calendar.monthrange(y, m)
        return (
            f"{y:04d}-{m:02d}-01",
            f"{y:04d}-{m:02d}-{last_day:02d}",
            f"Tháng {m:02d}/{y:04d}",
        )

    if ptype == "quarter":
        if year is None or quarter is None or not (1 <= int(quarter) <= 4):
            raise ValueError("Quý phải nằm trong khoảng 1 đến 4 và phải chọn Năm.")
        y, q = int(year), int(quarter)
        start_month = (q - 1) * 3 + 1
        end_month = q * 3
        _, last_day = calendar.monthrange(y, end_month)
        return (
            f"{y:04d}-{start_month:02d}-01",
            f"{y:04d}-{end_month:02d}-{last_day:02d}",
            f"Quý {q}/{y:04d}",
        )

    if ptype == "year":
        if year is None or not (1900 <= int(year) <= 2100):
            raise ValueError("Năm không hợp lệ.")
        y = int(year)
        return f"{y:04d}-01-01", f"{y:04d}-12-31", f"Năm {y:04d}"

    if ptype == "full_event":
        ev_start = (getattr(event, "start_date", None) or "").strip() or "2020-01-01"
        ev_end = (getattr(event, "end_date", None) or "").strip() or "2030-12-31"
        _parse_iso_date(ev_start, "bắt đầu giải")
        _parse_iso_date(ev_end, "kết thúc giải")
        if ev_start > ev_end:
            raise ValueError("Ngày bắt đầu giải không được lớn hơn ngày kết thúc.")
        return ev_start, ev_end, "Toàn bộ giải đấu"

    if ptype == "custom":
        dt_start = _parse_iso_date(start_date, "bắt đầu")
        dt_end = _parse_iso_date(end_date, "kết thúc")
        if dt_start > dt_end:
            raise ValueError("Ngày bắt đầu không được lớn hơn ngày kết thúc.")
        return (
            dt_start.strftime("%Y-%m-%d"),
            dt_end.strftime("%Y-%m-%d"),
            f"Giai đoạn {dt_start.strftime('%d/%m/%Y')} – {dt_end.strftime('%d/%m/%Y')}",
        )

    raise ValueError(f"Loại kỳ tổng kết không hợp lệ: {period_type}")


def _compute_trend_and_highlights(
    db: Session,
    base_act_filters: list[Any],
    allowed_sports: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compute monthly trend series and activity highlights for the given activity filter set."""
    act_rows_q = (
        db.query(Activity, Athlete.full_name, Athlete.department)
        .join(Athlete, Activity.athlete_id == Athlete.id)
        .filter(*base_act_filters)
    )
    if allowed_sports and "All" not in allowed_sports:
        act_rows_q = act_rows_q.filter(Activity.sport_type.in_(allowed_sports))
    act_rows = act_rows_q.all()

    month_buckets: dict[str, dict[str, Any]] = {}
    day_buckets: dict[str, dict[str, Any]] = {}
    ath_counts: dict[int, dict[str, Any]] = {}
    longest_act: Optional[dict[str, Any]] = None
    highest_kcal_act: Optional[dict[str, Any]] = None

    for act, ath_name, ath_dept in act_rows:
        adate = (act.activity_date or "").strip()
        dist = float(act.distance_km or 0.0)
        kcal = float(act.kcal_burned or 0.0)

        if len(adate) >= 7:
            ym = adate[:7]
            if ym not in month_buckets:
                parts = ym.split("-")
                lbl = f"T{parts[1]}/{parts[0]}" if len(parts) == 2 else ym
                month_buckets[ym] = {
                    "month": ym,
                    "label": lbl,
                    "activities": 0,
                    "total_km": 0.0,
                    "total_kcal": 0.0,
                    "athletes": set(),
                }
            mb = month_buckets[ym]
            mb["activities"] += 1
            mb["total_km"] += dist
            mb["total_kcal"] += kcal
            if act.athlete_id:
                mb["athletes"].add(act.athlete_id)

        if adate:
            if adate not in day_buckets:
                day_buckets[adate] = {"date": adate, "activities": 0, "total_kcal": 0.0, "total_km": 0.0}
            day_buckets[adate]["activities"] += 1
            day_buckets[adate]["total_kcal"] += kcal
            day_buckets[adate]["total_km"] += dist

        if act.athlete_id:
            if act.athlete_id not in ath_counts:
                ath_counts[act.athlete_id] = {
                    "full_name": ath_name or "VĐV",
                    "department": ath_dept or "Chưa rõ",
                    "activities": 0,
                    "total_kcal": 0.0,
                    "total_km": 0.0,
                }
            ath_counts[act.athlete_id]["activities"] += 1
            ath_counts[act.athlete_id]["total_kcal"] += kcal
            ath_counts[act.athlete_id]["total_km"] += dist

        if longest_act is None or dist > longest_act["distance_km"]:
            longest_act = {
                "athlete_name": ath_name or "VĐV",
                "department": ath_dept or "Chưa rõ",
                "activity_name": act.name or "Hoạt động",
                "sport_type": act.sport_type or "Run",
                "distance_km": round(dist, 2),
                "kcal_burned": int(round(kcal)),
                "date": adate,
            }

        if highest_kcal_act is None or kcal > highest_kcal_act["kcal_burned"]:
            highest_kcal_act = {
                "athlete_name": ath_name or "VĐV",
                "department": ath_dept or "Chưa rõ",
                "activity_name": act.name or "Hoạt động",
                "sport_type": act.sport_type or "Run",
                "distance_km": round(dist, 2),
                "kcal_burned": int(round(kcal)),
                "date": adate,
            }

    monthly_trend = []
    for ym in sorted(month_buckets.keys()):
        mb = month_buckets[ym]
        monthly_trend.append(
            {
                "month": mb["month"],
                "label": mb["label"],
                "activities": mb["activities"],
                "total_km": round(mb["total_km"], 1),
                "total_kcal": int(round(mb["total_kcal"])),
                "active_athletes": len(mb["athletes"]),
            }
        )

    most_active_athlete = None
    if ath_counts:
        top_ath = max(ath_counts.values(), key=lambda x: (x["activities"], x["total_kcal"]))
        most_active_athlete = {
            "full_name": top_ath["full_name"],
            "department": top_ath["department"],
            "activities": top_ath["activities"],
            "total_kcal": int(round(top_ath["total_kcal"])),
            "total_km": round(top_ath["total_km"], 1),
        }

    busiest_day = None
    if day_buckets:
        top_day = max(day_buckets.values(), key=lambda x: (x["activities"], x["total_kcal"]))
        busiest_day = {
            "date": top_day["date"],
            "date_vi": _fmt_date_vi(top_day["date"]),
            "activities": top_day["activities"],
            "total_km": round(top_day["total_km"], 1),
            "total_kcal": int(round(top_day["total_kcal"])),
        }

    return monthly_trend, {
        "longest_activity": longest_act,
        "highest_kcal_activity": highest_kcal_act,
        "most_active_athlete": most_active_athlete,
        "busiest_day": busiest_day,
    }


def _fmt_date_vi(date_str: Optional[str]) -> str:
    if not date_str:
        return ""
    try:
        return datetime.strptime(date_str.strip(), "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return date_str


def build_event_summary_data(
    db: Session,
    event: CompetitionEvent,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    period_type: str = "full_event",
    period_label: Optional[str] = None,
    custom_title: Optional[str] = None,
) -> dict[str, Any]:
    """Build structured summary metrics & leaderboard snapshot for a competition within [start_date, end_date]."""
    event_id = event.id
    event_title = (custom_title or event.title or "Giải chạy").strip()
    allowed_sports = [s.strip() for s in (event.ranking_sports or "All").split(",") if s.strip()]
    is_distance_metric = getattr(event, "ranking_metric", "kcal") == "distance"

    eff_start = (start_date or getattr(event, "start_date", None) or "2020-01-01").strip()
    eff_end = (end_date or getattr(event, "end_date", None) or "2030-12-31").strip()
    eff_label = (period_label or "Toàn bộ giải đấu").strip()

    base_act_filters = [
        Activity.event_id == event_id,
        Activity.activity_date >= str(eff_start),
        Activity.activity_date <= str(eff_end),
        valid_activity_clause(),
    ]

    athletes_for_reward = (
        db.query(Athlete)
        .join(CompetitionRegistration, Athlete.id == CompetitionRegistration.athlete_id)
        .filter(CompetitionRegistration.event_id == event_id, Athlete.is_active == True)
        .all()
    )
    total_registered_athletes = len(athletes_for_reward)
    hidden_depts_set = {
        r.department
        for r in db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == event_id).all()
    }

    sso_ath_count = 0
    non_sso_ath_count = 0
    sso_active_ath_count = 0
    non_sso_active_ath_count = 0
    sso_act_count = 0
    non_sso_act_count = 0
    sso_kcal = 0.0
    non_sso_kcal = 0.0
    sso_dist = 0.0
    non_sso_dist = 0.0
    sso_time = 0.0
    non_sso_time = 0.0

    reward_dept_map: dict[str, dict[str, Any]] = {}
    reward_gender_total: dict[str, float] = {"Nam": 0.0, "Nữ": 0.0}
    reward_athletes_with = 0
    total_reward_amount = 0.0

    for ath in athletes_for_reward:
        act_ath_q = db.query(Activity).filter(Activity.athlete_id == ath.id, *base_act_filters)
        if allowed_sports and "All" not in allowed_sports:
            act_ath_q = act_ath_q.filter(Activity.sport_type.in_(allowed_sports))
        ath_acts = act_ath_q.all()

        ath_kcal = sum(float(a.kcal_burned or 0.0) for a in ath_acts)
        ath_dist = sum(float(a.distance_km or 0.0) for a in ath_acts)
        ath_time = sum(float(a.moving_time_min or 0.0) for a in ath_acts)
        ath_cnt = len(ath_acts)

        is_sso = (ath.department or "").strip().upper().startswith("SSO")
        if is_sso:
            sso_ath_count += 1
            if ath_cnt > 0:
                sso_active_ath_count += 1
            sso_kcal += ath_kcal
            sso_dist += ath_dist
            sso_time += ath_time
            sso_act_count += ath_cnt
        else:
            non_sso_ath_count += 1
            if ath_cnt > 0:
                non_sso_active_ath_count += 1
            non_sso_kcal += ath_kcal
            non_sso_dist += ath_dist
            non_sso_time += ath_time
            non_sso_act_count += ath_cnt

        mv = ath_dist if is_distance_metric else ath_kcal
        aw = get_award_info(ath.gender, mv, db, event_id=event_id)
        is_hidden = (not is_sso) or ((ath.department or "") in hidden_depts_set)
        rw_amount = 0.0 if is_hidden else float(aw.get("reward_amount", 0.0) or 0.0)

        if rw_amount > 0:
            reward_athletes_with += 1
            total_reward_amount += rw_amount
            dept_key = ath.department or "Chưa rõ"
            if dept_key not in reward_dept_map:
                reward_dept_map[dept_key] = {"count": 0, "total": 0.0}
            reward_dept_map[dept_key]["count"] += 1
            reward_dept_map[dept_key]["total"] += rw_amount
            reward_gender_total[ath.gender] = reward_gender_total.get(ath.gender, 0.0) + rw_amount

    total_valid_activities = sso_act_count + non_sso_act_count
    participating_athletes = sso_active_ath_count + non_sso_active_ath_count
    total_kcal_burned = round(sso_kcal + non_sso_kcal, 1)
    total_distance = round(sso_dist + non_sso_dist, 1)
    total_moving_time_min = sso_time + non_sso_time
    total_hours = round(total_moving_time_min / 60.0, 1)

    # 2. Thống kê theo Môn Thể Thao
    sport_table_query = (
        db.query(
            Activity.sport_type,
            Athlete.department,
            func.count(Activity.id).label("cnt"),
            func.sum(Activity.distance_km).label("total_km"),
            func.sum(Activity.kcal_burned).label("total_kcal"),
        )
        .join(Athlete, Activity.athlete_id == Athlete.id)
        .filter(*base_act_filters)
        .group_by(Activity.sport_type, Athlete.department)
        .all()
    )

    sport_dict: dict[str, dict[str, Any]] = {}
    for s in sport_table_query:
        stype = s.sport_type or "Khác"
        dept = s.department or ""
        is_sso = dept.strip().upper().startswith("SSO")
        if stype not in sport_dict:
            sport_dict[stype] = {
                "sport_type": stype,
                "count": 0,
                "total_km": 0.0,
                "total_kcal": 0.0,
                "sso_count": 0,
                "sso_km": 0.0,
                "sso_kcal": 0.0,
                "non_sso_count": 0,
                "non_sso_km": 0.0,
                "non_sso_kcal": 0.0,
            }
        cnt = int(s.cnt or 0)
        km = float(s.total_km or 0.0)
        kcal = float(s.total_kcal or 0.0)

        sport_dict[stype]["count"] += cnt
        sport_dict[stype]["total_km"] += km
        sport_dict[stype]["total_kcal"] += kcal
        if is_sso:
            sport_dict[stype]["sso_count"] += cnt
            sport_dict[stype]["sso_km"] += km
            sport_dict[stype]["sso_kcal"] += kcal
        else:
            sport_dict[stype]["non_sso_count"] += cnt
            sport_dict[stype]["non_sso_km"] += km
            sport_dict[stype]["non_sso_kcal"] += kcal

    sport_table = list(sport_dict.values())
    sport_table.sort(key=lambda x: x["count"], reverse=True)
    for item in sport_table:
        item["total_km"] = round(item["total_km"], 1)
        item["total_kcal"] = round(item["total_kcal"], 1)
        item["sso_km"] = round(item["sso_km"], 1)
        item["sso_kcal"] = round(item["sso_kcal"], 1)
        item["non_sso_km"] = round(item["non_sso_km"], 1)
        item["non_sso_kcal"] = round(item["non_sso_kcal"], 1)
        item["share_pct"] = (
            round(item["count"] / total_valid_activities * 100.0, 1)
            if total_valid_activities > 0
            else 0.0
        )
        item["kcal_pct"] = (
            round(item["total_kcal"] / total_kcal_burned * 100.0, 1)
            if total_kcal_burned > 0
            else 0.0
        )

    # 3. Top VĐV Chạy & Đi bộ (Nam / Nữ)
    run_walk_top: dict[str, list[dict[str, Any]]] = {}
    for gender in ["Nam", "Nữ"]:
        rows = (
            db.query(
                Athlete.id,
                Athlete.full_name,
                Athlete.department,
                Athlete.avatar_url,
                func.sum(Activity.distance_km).label("total_dist"),
                func.sum(Activity.kcal_burned).label("total_kcal"),
                func.sum(Activity.moving_time_min).label("total_time"),
                func.count(Activity.id).label("act_count"),
            )
            .join(Activity, Athlete.id == Activity.athlete_id)
            .join(
                CompetitionRegistration,
                (Athlete.id == CompetitionRegistration.athlete_id)
                & (CompetitionRegistration.event_id == event_id),
            )
            .filter(
                Athlete.is_active == True,
                Athlete.gender == gender,
                Activity.sport_type.in_(["Run", "Walk"]),
                *base_act_filters,
            )
            .group_by(Athlete.id)
            .order_by(func.sum(Activity.distance_km).desc())
            .all()
        )
        run_walk_top[gender] = [
            {
                "rank": idx + 1,
                "athlete_id": r.id,
                "full_name": r.full_name,
                "department": r.department or "Chưa rõ",
                "avatar_url": r.avatar_url or "",
                "total_dist": round(float(r.total_dist or 0.0), 1),
                "total_kcal": int(round(float(r.total_kcal or 0.0))),
                "total_hours": round(float(r.total_time or 0.0) / 60.0, 1),
                "act_count": int(r.act_count or 0),
            }
            for idx, r in enumerate(rows)
        ]

    # 4. Top VĐV Nội bộ SSO theo KCAL (Nam / Nữ)
    sso_kcal_top: dict[str, list[dict[str, Any]]] = {}
    for gender in ["Nam", "Nữ"]:
        rows = (
            db.query(
                Athlete.id,
                Athlete.full_name,
                Athlete.department,
                Athlete.avatar_url,
                func.sum(Activity.distance_km).label("total_dist"),
                func.sum(Activity.kcal_burned).label("total_kcal"),
                func.sum(Activity.moving_time_min).label("total_time"),
                func.count(Activity.id).label("act_count"),
            )
            .join(Activity, Athlete.id == Activity.athlete_id)
            .join(
                CompetitionRegistration,
                (Athlete.id == CompetitionRegistration.athlete_id)
                & (CompetitionRegistration.event_id == event_id),
            )
            .filter(
                Athlete.is_active == True,
                Athlete.gender == gender,
                func.upper(func.trim(Athlete.department)).like("SSO%"),
                *base_act_filters,
            )
            .group_by(Athlete.id)
            .order_by(func.sum(Activity.kcal_burned).desc())
            .all()
        )
        sso_kcal_top[gender] = [
            {
                "rank": idx + 1,
                "athlete_id": r.id,
                "full_name": r.full_name,
                "department": r.department or "Chưa rõ",
                "avatar_url": r.avatar_url or "",
                "total_dist": round(float(r.total_dist or 0.0), 1),
                "total_kcal": int(round(float(r.total_kcal or 0.0))),
                "total_hours": round(float(r.total_time or 0.0) / 60.0, 1),
                "act_count": int(r.act_count or 0),
            }
            for idx, r in enumerate(rows)
        ]

    # 5. Bảng xếp hạng Phòng ban
    dept_member_q = (
        db.query(Athlete.department, func.count(Athlete.id).label("cnt"))
        .join(
            CompetitionRegistration,
            (Athlete.id == CompetitionRegistration.athlete_id)
            & (CompetitionRegistration.event_id == event_id),
        )
        .filter(Athlete.is_active == True)
        .group_by(Athlete.department)
        .all()
    )
    dept_member_map = {dm.department: int(dm.cnt or 0) for dm in dept_member_q}

    dept_stats_q = (
        db.query(
            Athlete.department,
            func.sum(Activity.kcal_burned).label("total_kcal"),
            func.sum(Activity.distance_km).label("total_dist"),
            func.sum(Activity.moving_time_min).label("total_time"),
            func.count(func.distinct(Athlete.id)).label("active_members"),
        )
        .join(Activity, Athlete.id == Activity.athlete_id)
        .join(
            CompetitionRegistration,
            (Athlete.id == CompetitionRegistration.athlete_id)
            & (CompetitionRegistration.event_id == event_id),
        )
        .filter(Athlete.is_active == True, *base_act_filters)
        .group_by(Athlete.department)
        .all()
    )

    dept_ranking = []
    for d in dept_stats_q:
        members = dept_member_map.get(d.department, d.active_members or 1) or 1
        tk = float(d.total_kcal or 0.0)
        td = float(d.total_dist or 0.0)
        tt = float(d.total_time or 0.0)
        active = int(d.active_members or 0)
        dept_ranking.append(
            {
                "department": d.department or "Chưa rõ",
                "members": members,
                "active": active,
                "participation_rate": int(round(active / members * 100.0)) if members > 0 else 0,
                "total_km": round(td, 1),
                "total_kcal": int(round(tk)),
                "total_hours": round(tt / 60.0, 1),
                "avg_kcal": int(round(tk / members)),
                "avg_km": round(td / members, 2),
            }
        )

    if is_distance_metric:
        dept_ranking.sort(key=lambda x: x["avg_km"], reverse=True)
    else:
        dept_ranking.sort(key=lambda x: x["avg_kcal"], reverse=True)
    for idx, row in enumerate(dept_ranking, 1):
        row["rank"] = idx

    # 6. Tỷ lệ tham gia theo phòng ban
    participation = []
    for dm in dept_member_q:
        dept_name = dm.department or "Chưa rõ"
        registered = int(dm.cnt or 0)
        active_cnt = (
            db.query(func.count(func.distinct(Activity.athlete_id)))
            .join(Athlete, Athlete.id == Activity.athlete_id)
            .filter(Athlete.department == dm.department, *base_act_filters)
            .scalar()
            or 0
        )
        rate = int(round(active_cnt / registered * 100.0)) if registered > 0 else 0
        participation.append(
            {
                "department": dept_name,
                "registered": registered,
                "active": int(active_cnt),
                "rate": rate,
            }
        )
    participation.sort(key=lambda x: (x["active"], x["rate"]), reverse=True)

    # 7. Xu hướng theo tháng & điểm nhấn nổi bật trong kỳ
    monthly_trend, highlights = _compute_trend_and_highlights(db, base_act_filters, allowed_sports)

    reward_by_dept = [
        {"department": dept_name, "count": info["count"], "total": int(round(info["total"]))}
        for dept_name, info in sorted(reward_dept_map.items(), key=lambda x: x[1]["total"], reverse=True)
    ]

    return {
        "schema": "sso-hc.summary-snapshot/v1",
        "is_legacy": False,
        "has_data": total_valid_activities > 0,
        "event_id": event_id,
        "event_title": event_title,
        "source_event_title": event.title or event_title,
        "ranking_metric": "distance" if is_distance_metric else "kcal",
        "period_type": period_type,
        "period_label": eff_label,
        "start_date": eff_start,
        "end_date": eff_end,
        "start_date_vi": _fmt_date_vi(eff_start),
        "end_date_vi": _fmt_date_vi(eff_end),
        "kpis": {
            "total_registered_athletes": total_registered_athletes,
            "participating_athletes": participating_athletes,
            "sso_athletes": sso_ath_count,
            "non_sso_athletes": non_sso_ath_count,
            "sso_active_athletes": sso_active_ath_count,
            "non_sso_active_athletes": non_sso_active_ath_count,
            "total_activities": total_valid_activities,
            "sso_activities": sso_act_count,
            "non_sso_activities": non_sso_act_count,
            "total_distance_km": total_distance,
            "sso_distance_km": round(sso_dist, 1),
            "non_sso_distance_km": round(non_sso_dist, 1),
            "total_kcal": int(round(total_kcal_burned)),
            "sso_kcal": int(round(sso_kcal)),
            "non_sso_kcal": int(round(non_sso_kcal)),
            "total_hours": total_hours,
            "sso_hours": round(sso_time / 60.0, 1),
            "non_sso_hours": round(non_sso_time / 60.0, 1),
            "total_reward_amount": int(round(total_reward_amount)),
        },
        "sports": sport_table,
        "run_walk_top": run_walk_top,
        "sso_kcal_top": sso_kcal_top,
        "dept_ranking": dept_ranking,
        "rewards": {
            "total_amount": int(round(total_reward_amount)),
            "reward_athletes_count": reward_athletes_with,
            "gender_total": {
                "Nam": int(round(reward_gender_total.get("Nam", 0.0))),
                "Nữ": int(round(reward_gender_total.get("Nữ", 0.0))),
            },
            "by_department": reward_by_dept,
        },
        "participation": participation,
        "monthly_trend": monthly_trend,
        "highlights": highlights,
    }


def render_summary_text(data: dict[str, Any]) -> str:
    """Render structured summary snapshot to the 7-section text format used by event_detail and Word export."""
    k = data["kpis"]
    event_title = data.get("event_title") or "Giải chạy"
    is_distance_metric = data.get("ranking_metric") == "distance"

    text = f"🏆 SƠ KẾT PHONG TRÀO THỂ THAO - {event_title.upper()} 🏆\n"
    text += "==================================================\n\n"

    # MỤC 1: KPIs TỔNG QUAN
    text += "📊 1. TỔNG QUAN GIẢI ĐẤU:\n"
    text += f"  - Thời gian diễn ra: {data.get('start_date') or ''} đến {data.get('end_date') or ''}\n"
    text += f"  - Tổng số VĐV tham gia: {k['total_registered_athletes']} VĐV (SSO: {k['sso_athletes']} | Ngoài SSO: {k['non_sso_athletes']})\n"
    text += f"  - Tổng lượt hoạt động: {k['total_activities']:,} lượt (SSO: {k['sso_activities']:,} | Ngoài SSO: {k['non_sso_activities']:,})\n"
    text += f"  - Tổng quãng đường: {k['total_distance_km']:,} km (SSO: {k['sso_distance_km']:,} km | Ngoài SSO: {k['non_sso_distance_km']:,} km)\n"
    text += f"  - Tổng calo tiêu thụ: {k['total_kcal']:,} KCAL (SSO: {k['sso_kcal']:,} KCAL | Ngoài SSO: {k['non_sso_kcal']:,} KCAL)\n"
    text += f"  - Tổng thời gian vận động: {k['total_hours']:,} giờ (SSO: {k['sso_hours']:,}h | Ngoài SSO: {k['non_sso_hours']:,}h)\n"
    text += f"  - Tổng chi phí giải thưởng: {k['total_reward_amount']:,} VNĐ\n\n"

    # MỤC 2: CƠ CẤU BỘ MÔN
    if data.get("sports"):
        text += "🚴 2. THỐNG KÊ THEO MÔN THỂ THAO:\n"
        for s in data["sports"]:
            text += f"  • Môn {s['sport_type']}: {s['count']:,} lượt | {s['total_km']:,} km | {s['total_kcal']:,} KCAL\n"
            text += f"    + Khối SSO: {s['sso_count']:,} lượt ({s['sso_km']:,} km, {s['sso_kcal']:,} KCAL)\n"
            text += f"    + Khối Khách mời: {s['non_sso_count']:,} lượt ({s['non_sso_km']:,} km, {s['non_sso_kcal']:,} KCAL)\n"
        text += "\n"

    # MỤC 3: TOP VĐV CHẠY & ĐI BỘ
    rw = data.get("run_walk_top") or {}
    text += "🏃 3. BẢNG XẾP HẠNG VĐV CHẠY & ĐI BỘ (TOÀN BỘ VĐV):\n"
    for gender in ("Nam", "Nữ"):
        rows = rw.get(gender) or []
        if rows:
            text += f"  [{gender.upper()}]:\n"
            for i, a in enumerate(rows):
                medal = "🥇" if i == 0 else ("🥈" if i == 1 else ("🥉" if i == 2 else f"  {i+1}."))
                text += f"    {medal} {a['full_name']} ({a['department']}): {a['total_dist']} km / {a['total_kcal']:,} kcal ({a['act_count']} buổi)\n"
    text += "\n"

    # MỤC 4: TOP VĐV NỘI BỘ SSO THEO KCAL
    sso_top = data.get("sso_kcal_top") or {}
    text += "🔥 4. BẢNG XẾP HẠNG VĐV SSO THEO KCAL TÍCH LŨY:\n"
    for gender in ("Nam", "Nữ"):
        rows = sso_top.get(gender) or []
        if rows:
            text += f"  [{gender.upper()} - SSO]:\n"
            for i, a in enumerate(rows):
                medal = "🥇" if i == 0 else ("🥈" if i == 1 else ("🥉" if i == 2 else f"  {i+1}."))
                text += f"    {medal} {a['full_name']} ({a['department']}): {a['total_kcal']:,} KCAL ({a['total_dist']} km)\n"
    text += "\n"

    # MỤC 5: BẢNG XẾP HẠNG PHÒNG BAN
    if data.get("dept_ranking"):
        text += "🏢 5. BẢNG XẾP HẠNG PHÒNG BAN (TOÀN BỘ PHÒNG BAN):\n"
        for i, d in enumerate(data["dept_ranking"]):
            medal = "🥇" if i == 0 else ("🥈" if i == 1 else ("🥉" if i == 2 else f"  {i+1}."))
            val_str = f"{d['avg_km']} km/người" if is_distance_metric else f"{d['avg_kcal']:,} kcal/người"
            text += f"  {medal} {d['department']}: TB {val_str} ({d['active']}/{d['members']} VĐV tham gia | Tổng {d['total_km']} km | {d['total_kcal']:,} kcal)\n"
        text += "\n"

    # MỤC 6: TỔNG HỢP CHI PHÍ GIẢI THƯỞNG
    rewards = data.get("rewards") or {}
    if rewards.get("by_department"):
        text += "💰 6. TỔNG HỢP CHI PHÍ GIẢI THƯỞNG (TOÀN BỘ PHÒNG BAN):\n"
        text += f"  - Tổng VĐV đạt thưởng: {rewards['reward_athletes_count']} VĐV\n"
        text += f"  - Tổng tiền thưởng: {rewards['total_amount']:,} VNĐ\n"
        gt = rewards.get("gender_total") or {}
        text += f"  - Phân bổ giới tính: Nam {gt.get('Nam', 0):,} VNĐ | Nữ {gt.get('Nữ', 0):,} VNĐ\n"
        text += "  - Chi tiết theo phòng ban:\n"
        for item in rewards["by_department"]:
            text += f"    + {item['department']}: {item['count']} VĐV ({item['total']:,} VNĐ)\n"
        text += "\n"

    # MỤC 7: TỶ LỆ THAM GIA THEO PHÒNG BAN
    if data.get("participation"):
        text += "📈 7. TỶ LỆ VĐV HOẠT ĐỘNG THEO PHÒNG BAN:\n"
        for p in data["participation"]:
            text += f"  • {p['department']}: {p['active']}/{p['registered']} VĐV ({p['rate']}%)\n"

    return text


def _parse_num(val: str) -> float:
    cleaned = (val or "").strip().replace(",", "")
    if not cleaned:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _extract_leading_number(text_val: str) -> float:
    m = re.search(r"([\d.,]+)", text_val or "")
    if not m:
        return 0.0
    return _parse_num(m.group(1))


def _extract_sso_split(text_val: str) -> tuple[float, float]:
    """Extract (sso_val, non_sso_val) from '(SSO: X ... | Ngoài SSO: Y ...)'."""
    m = re.search(
        r"SSO:\s*([\d.,]+).*?\|\s*Ngoài SSO:\s*([\d.,]+)",
        text_val or "",
        flags=re.IGNORECASE,
    )
    if not m:
        return 0.0, 0.0
    return _parse_num(m.group(1)), _parse_num(m.group(2))


_SPORT_MAIN_RE = re.compile(
    r"^[•\-*]\s*Môn\s+(.+?):\s*([\d.,]+)\s*lượt\s*\|\s*([\d.,]+)\s*km\s*\|\s*([\d.,]+)\s*KCAL",
    flags=re.IGNORECASE,
)
_SPORT_SSO_RE = re.compile(
    r"^\+\s*Khối\s+SSO:\s*([\d.,]+)\s*lượt\s*\(([\d.,]+)\s*km\s*,\s*([\d.,]+)\s*KCAL\)",
    flags=re.IGNORECASE,
)
_SPORT_GUEST_RE = re.compile(
    r"^\+\s*Khối\s+Khách\s+mời:\s*([\d.,]+)\s*lượt\s*\(([\d.,]+)\s*km\s*,\s*([\d.,]+)\s*KCAL\)",
    flags=re.IGNORECASE,
)
_RUN_WALK_ROW_RE = re.compile(
    r"^(?:🥇|🥈|🥉|\d+\.)\s+(.+)\s+\(([^()]+)\):\s*([\d.,]+)\s*km\s*/\s*([\d.,]+)\s*kcal\s*\(([\d.,]+)\s*buổi\)",
    flags=re.IGNORECASE,
)
_SSO_KCAL_ROW_RE = re.compile(
    r"^(?:🥇|🥈|🥉|\d+\.)\s+(.+)\s+\(([^()]+)\):\s*([\d.,]+)\s*KCAL\s*\(([\d.,]+)\s*km\)",
    flags=re.IGNORECASE,
)
_DEPT_RANK_ROW_RE = re.compile(
    r"^(?:🥇|🥈|🥉|\d+\.)\s+(.+?):\s*TB\s+([\d.,]+)\s*(kcal|km)/người\s*\((\d+)/(\d+)\s*VĐV\s+tham\s+gia\s*\|\s*Tổng\s+([\d.,]+)\s*km\s*\|\s*([\d.,]+)\s*kcal\)",
    flags=re.IGNORECASE,
)
_REWARD_GENDER_RE = re.compile(
    r"Nam\s+([\d.,]+)\s*VNĐ\s*\|\s*Nữ\s+([\d.,]+)\s*VNĐ",
    flags=re.IGNORECASE,
)
_REWARD_DEPT_RE = re.compile(
    r"^\+\s*(.+?):\s*([\d.,]+)\s*VĐV\s*\(([\d.,]+)\s*VNĐ\)",
    flags=re.IGNORECASE,
)
_PARTICIPATION_RE = re.compile(
    r"^[•\-*]\s*(.+?):\s*(\d+)/(\d+)\s*VĐV\s*\((\d+)%\)",
    flags=re.IGNORECASE,
)


def parse_legacy_summary_text(
    title: str,
    summary_text: str,
    period_label: Optional[str] = None,
    period_start: Optional[str] = None,
    period_end: Optional[str] = None,
) -> dict[str, Any]:
    """Parse legacy 7-section plain-text summary into structured slide data without fabricating metrics."""
    raw = (summary_text or "").strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("====")]

    kpis = {
        "total_registered_athletes": 0,
        "participating_athletes": 0,
        "sso_athletes": 0,
        "non_sso_athletes": 0,
        "sso_active_athletes": 0,
        "non_sso_active_athletes": 0,
        "total_activities": 0,
        "sso_activities": 0,
        "non_sso_activities": 0,
        "total_distance_km": 0.0,
        "sso_distance_km": 0.0,
        "non_sso_distance_km": 0.0,
        "total_kcal": 0,
        "sso_kcal": 0,
        "non_sso_kcal": 0,
        "total_hours": 0.0,
        "sso_hours": 0.0,
        "non_sso_hours": 0.0,
        "total_reward_amount": 0,
    }

    extracted_start = (period_start or "").strip()
    extracted_end = (period_end or "").strip()
    ranking_metric = "kcal"

    sports: list[dict[str, Any]] = []
    run_walk_top: dict[str, list[dict[str, Any]]] = {"Nam": [], "Nữ": []}
    sso_kcal_top: dict[str, list[dict[str, Any]]] = {"Nam": [], "Nữ": []}
    dept_ranking: list[dict[str, Any]] = []
    reward_athletes_count = 0
    reward_total_amount = 0
    reward_gender_total = {"Nam": 0, "Nữ": 0}
    reward_by_dept: list[dict[str, Any]] = []
    participation: list[dict[str, Any]] = []

    current_section: Optional[int] = None
    current_gender: Optional[str] = None
    current_sport: Optional[dict[str, Any]] = None

    for ln in lines:
        upper = ln.upper()
        # Nhận diện tiêu đề 7 mục
        if "1. TỔNG QUAN" in upper:
            current_section = 1
            current_gender = None
            current_sport = None
            continue
        if "2. THỐNG KÊ THEO MÔN THỂ THAO" in upper:
            current_section = 2
            current_gender = None
            current_sport = None
            continue
        if "3. BẢNG XẾP HẠNG VĐV CHẠY" in upper:
            current_section = 3
            current_gender = None
            current_sport = None
            continue
        if "4. BẢNG XẾP HẠNG VĐV SSO" in upper:
            current_section = 4
            current_gender = None
            current_sport = None
            continue
        if "5. BẢNG XẾP HẠNG PHÒNG BAN" in upper:
            current_section = 5
            current_gender = None
            current_sport = None
            continue
        if "6. TỔNG HỢP CHI PHÍ GIẢI THƯỞNG" in upper:
            current_section = 6
            current_gender = None
            current_sport = None
            continue
        if "7. TỶ LỆ VĐV HOẠT ĐỘNG THEO PHÒNG BAN" in upper:
            current_section = 7
            current_gender = None
            current_sport = None
            continue

        # Mục 1 (hoặc dòng tổng quan ở đầu văn bản legacy chưa đánh số mục)
        if current_section in (None, 1):
            if "Thời gian diễn ra:" in ln and not (extracted_start and extracted_end):
                m = re.search(r"(\d{4}-\d{2}-\d{2})\s+đến\s+(\d{4}-\d{2}-\d{2})", ln)
                if m:
                    extracted_start, extracted_end = m.group(1), m.group(2)
            elif "Tổng số VĐV tham gia:" in ln:
                rhs = ln.split(":", 1)[1]
                kpis["total_registered_athletes"] = int(round(_extract_leading_number(rhs)))
                s_val, n_val = _extract_sso_split(rhs)
                kpis["sso_athletes"] = int(round(s_val))
                kpis["non_sso_athletes"] = int(round(n_val))
            elif "Tổng lượt hoạt động:" in ln:
                rhs = ln.split(":", 1)[1]
                kpis["total_activities"] = int(round(_extract_leading_number(rhs)))
                s_val, n_val = _extract_sso_split(rhs)
                kpis["sso_activities"] = int(round(s_val))
                kpis["non_sso_activities"] = int(round(n_val))
            elif "Tổng quãng đường:" in ln:
                rhs = ln.split(":", 1)[1]
                kpis["total_distance_km"] = round(_extract_leading_number(rhs), 1)
                s_val, n_val = _extract_sso_split(rhs)
                kpis["sso_distance_km"] = round(s_val, 1)
                kpis["non_sso_distance_km"] = round(n_val, 1)
            elif "Tổng calo tiêu thụ:" in ln:
                rhs = ln.split(":", 1)[1]
                kpis["total_kcal"] = int(round(_extract_leading_number(rhs)))
                s_val, n_val = _extract_sso_split(rhs)
                kpis["sso_kcal"] = int(round(s_val))
                kpis["non_sso_kcal"] = int(round(n_val))
            elif "Tổng thời gian vận động:" in ln:
                rhs = ln.split(":", 1)[1]
                kpis["total_hours"] = round(_extract_leading_number(rhs), 1)
                s_val, n_val = _extract_sso_split(rhs)
                kpis["sso_hours"] = round(s_val, 1)
                kpis["non_sso_hours"] = round(n_val, 1)
            elif "Tổng chi phí giải thưởng:" in ln:
                kpis["total_reward_amount"] = int(round(_extract_leading_number(ln.split(":", 1)[1])))
            continue

        if current_section == 2:
            m_main = _SPORT_MAIN_RE.match(ln)
            if m_main:
                current_sport = {
                    "sport_type": m_main.group(1).strip(),
                    "count": int(round(_parse_num(m_main.group(2)))),
                    "total_km": round(_parse_num(m_main.group(3)), 1),
                    "total_kcal": round(_parse_num(m_main.group(4)), 1),
                    "sso_count": 0,
                    "sso_km": 0.0,
                    "sso_kcal": 0.0,
                    "non_sso_count": 0,
                    "non_sso_km": 0.0,
                    "non_sso_kcal": 0.0,
                    "share_pct": 0.0,
                    "kcal_pct": 0.0,
                }
                sports.append(current_sport)
                continue
            if current_sport is not None:
                m_sso = _SPORT_SSO_RE.match(ln)
                if m_sso:
                    current_sport["sso_count"] = int(round(_parse_num(m_sso.group(1))))
                    current_sport["sso_km"] = round(_parse_num(m_sso.group(2)), 1)
                    current_sport["sso_kcal"] = round(_parse_num(m_sso.group(3)), 1)
                    continue
                m_guest = _SPORT_GUEST_RE.match(ln)
                if m_guest:
                    current_sport["non_sso_count"] = int(round(_parse_num(m_guest.group(1))))
                    current_sport["non_sso_km"] = round(_parse_num(m_guest.group(2)), 1)
                    current_sport["non_sso_kcal"] = round(_parse_num(m_guest.group(3)), 1)
                    continue
            continue

        if current_section in (3, 4):
            if ln.startswith("[") and ln.endswith("]:"):
                tag = upper
                if "NỮ" in tag:
                    current_gender = "Nữ"
                elif "NAM" in tag:
                    current_gender = "Nam"
                continue
            if current_gender not in ("Nam", "Nữ"):
                continue
            if current_section == 3:
                m_rw = _RUN_WALK_ROW_RE.match(ln)
                if m_rw:
                    rows = run_walk_top[current_gender]
                    rows.append({
                        "rank": len(rows) + 1,
                        "athlete_id": None,
                        "full_name": m_rw.group(1).strip(),
                        "department": m_rw.group(2).strip() or "Chưa rõ",
                        "avatar_url": "",
                        "total_dist": round(_parse_num(m_rw.group(3)), 1),
                        "total_kcal": int(round(_parse_num(m_rw.group(4)))),
                        "total_hours": 0.0,
                        "act_count": int(round(_parse_num(m_rw.group(5)))),
                    })
            else:
                m_sso_row = _SSO_KCAL_ROW_RE.match(ln)
                if m_sso_row:
                    rows = sso_kcal_top[current_gender]
                    rows.append({
                        "rank": len(rows) + 1,
                        "athlete_id": None,
                        "full_name": m_sso_row.group(1).strip(),
                        "department": m_sso_row.group(2).strip() or "Chưa rõ",
                        "avatar_url": "",
                        "total_dist": round(_parse_num(m_sso_row.group(4)), 1),
                        "total_kcal": int(round(_parse_num(m_sso_row.group(3)))),
                        "total_hours": 0.0,
                        "act_count": 0,
                    })
            continue

        if current_section == 5:
            m_dept = _DEPT_RANK_ROW_RE.match(ln)
            if m_dept:
                dept_name = m_dept.group(1).strip() or "Chưa rõ"
                avg_val = _parse_num(m_dept.group(2))
                unit = m_dept.group(3).lower()
                active = int(m_dept.group(4))
                members = int(m_dept.group(5))
                total_km = round(_parse_num(m_dept.group(6)), 1)
                total_kcal = int(round(_parse_num(m_dept.group(7))))
                if unit == "km":
                    ranking_metric = "distance"
                    avg_km = round(avg_val, 2)
                    avg_kcal = int(round(total_kcal / members)) if members > 0 else 0
                else:
                    avg_kcal = int(round(avg_val))
                    avg_km = round(total_km / members, 2) if members > 0 else 0.0
                dept_ranking.append({
                    "rank": len(dept_ranking) + 1,
                    "department": dept_name,
                    "members": members,
                    "active": active,
                    "participation_rate": int(round(active / members * 100.0)) if members > 0 else 0,
                    "total_km": total_km,
                    "total_kcal": total_kcal,
                    "total_hours": 0.0,
                    "avg_kcal": avg_kcal,
                    "avg_km": avg_km,
                })
            continue

        if current_section == 6:
            if "Tổng VĐV đạt thưởng:" in ln:
                reward_athletes_count = int(round(_extract_leading_number(ln.split(":", 1)[1])))
            elif "Tổng tiền thưởng:" in ln:
                reward_total_amount = int(round(_extract_leading_number(ln.split(":", 1)[1])))
                if kpis["total_reward_amount"] == 0:
                    kpis["total_reward_amount"] = reward_total_amount
            elif "Phân bổ giới tính:" in ln:
                m_g = _REWARD_GENDER_RE.search(ln)
                if m_g:
                    reward_gender_total = {
                        "Nam": int(round(_parse_num(m_g.group(1)))),
                        "Nữ": int(round(_parse_num(m_g.group(2)))),
                    }
            else:
                m_rd = _REWARD_DEPT_RE.match(ln)
                if m_rd:
                    reward_by_dept.append({
                        "department": m_rd.group(1).strip(),
                        "count": int(round(_parse_num(m_rd.group(2)))),
                        "total": int(round(_parse_num(m_rd.group(3)))),
                    })
            continue

        if current_section == 7:
            m_part = _PARTICIPATION_RE.match(ln)
            if m_part:
                participation.append({
                    "department": m_part.group(1).strip(),
                    "active": int(m_part.group(2)),
                    "registered": int(m_part.group(3)),
                    "rate": int(m_part.group(4)),
                })

    # Tính tỷ trọng % cho các bộ môn
    if sports:
        base_cnt = kpis["total_activities"] or sum(s["count"] for s in sports)
        base_kcal = kpis["total_kcal"] or sum(s["total_kcal"] for s in sports)
        for s in sports:
            s["share_pct"] = round(s["count"] / base_cnt * 100.0, 1) if base_cnt > 0 else 0.0
            s["kcal_pct"] = round(s["total_kcal"] / base_kcal * 100.0, 1) if base_kcal > 0 else 0.0

    # Tính lại số VĐV hoạt động thực tế từ Mục 7 nếu có
    if participation:
        total_active = sum(p["active"] for p in participation)
        sso_active = sum(
            p["active"] for p in participation if (p["department"] or "").strip().upper().startswith("SSO")
        )
        kpis["participating_athletes"] = total_active
        kpis["sso_active_athletes"] = sso_active
        kpis["non_sso_active_athletes"] = max(0, total_active - sso_active)
    else:
        kpis["participating_athletes"] = kpis["total_registered_athletes"]
        kpis["sso_active_athletes"] = kpis["sso_athletes"]
        kpis["non_sso_active_athletes"] = kpis["non_sso_athletes"]

    if reward_total_amount == 0 and kpis["total_reward_amount"] > 0:
        reward_total_amount = kpis["total_reward_amount"]

    has_structured_kpis = (
        kpis["total_activities"] > 0
        or kpis["total_distance_km"] > 0
        or kpis["total_kcal"] > 0
    )
    has_structured_details = bool(
        sports
        or run_walk_top["Nam"]
        or run_walk_top["Nữ"]
        or sso_kcal_top["Nam"]
        or sso_kcal_top["Nữ"]
        or dept_ranking
        or reward_by_dept
        or participation
    )

    return {
        "schema": "sso-hc.summary-snapshot/v1",
        "is_legacy": True,
        "has_data": has_structured_kpis or has_structured_details or bool(lines),
        "has_structured_kpis": has_structured_kpis,
        "has_structured_details": has_structured_details,
        "event_title": title,
        "source_event_title": title,
        "ranking_metric": ranking_metric,
        "period_type": "legacy",
        "period_label": period_label or "Sự kiện lịch sử",
        "start_date": extracted_start,
        "end_date": extracted_end,
        "start_date_vi": _fmt_date_vi(extracted_start),
        "end_date_vi": _fmt_date_vi(extracted_end),
        "kpis": kpis,
        "sports": sports,
        "run_walk_top": run_walk_top,
        "sso_kcal_top": sso_kcal_top,
        "dept_ranking": dept_ranking,
        "rewards": {
            "total_amount": reward_total_amount,
            "reward_athletes_count": reward_athletes_count,
            "gender_total": reward_gender_total,
            "by_department": reward_by_dept,
        },
        "participation": participation,
        "monthly_trend": [],
        "highlights": {},
        "raw_lines": lines[:40],
    }


def enrich_legacy_slide_data_from_db(
    db: Session,
    event: Any,
    slide_data: dict[str, Any],
) -> dict[str, Any]:
    """Supplement legacy slide data with monthly_trend & highlights from matching source CompetitionEvent without overwriting archived KPIs/tables."""
    if not slide_data or not slide_data.get("is_legacy"):
        return slide_data
    if not slide_data.get("has_structured_kpis"):
        return slide_data
    has_trend = bool(slide_data.get("monthly_trend"))
    hl_existing = slide_data.get("highlights") or {}
    has_highlights = any(bool(v) for v in hl_existing.values())
    if has_trend and has_highlights:
        return slide_data

    comp = None
    source_event_id = getattr(event, "source_event_id", None)
    if source_event_id:
        comp = db.query(CompetitionEvent).filter(CompetitionEvent.id == source_event_id).first()
    else:
        title_norm = (getattr(event, "title", None) or "").strip().lower()
        if title_norm:
            q = db.query(CompetitionEvent).filter(func.lower(func.trim(CompetitionEvent.title)) == title_norm)
            s_date = (slide_data.get("start_date") or "").strip()
            e_date = (slide_data.get("end_date") or "").strip()
            if s_date and e_date:
                q = q.filter(CompetitionEvent.start_date == s_date, CompetitionEvent.end_date == e_date)
            comp = q.first()

    if not comp:
        return slide_data

    eff_start = (slide_data.get("start_date") or getattr(comp, "start_date", None) or "2020-01-01").strip()
    eff_end = (slide_data.get("end_date") or getattr(comp, "end_date", None) or "2030-12-31").strip()
    allowed_sports = [s.strip() for s in (comp.ranking_sports or "All").split(",") if s.strip()]
    base_act_filters = [
        Activity.event_id == comp.id,
        Activity.activity_date >= str(eff_start),
        Activity.activity_date <= str(eff_end),
        valid_activity_clause(),
    ]

    monthly_trend, highlights = _compute_trend_and_highlights(db, base_act_filters, allowed_sports)
    added = False
    if not has_trend and monthly_trend:
        slide_data["monthly_trend"] = monthly_trend
        added = True
    if not has_highlights and any(bool(v) for v in highlights.values()):
        slide_data["highlights"] = highlights
        added = True

    if added:
        slide_data["source_event_title"] = comp.title
        slide_data["supplemental_source"] = {
            "source": "live_db",
            "event_id": comp.id,
            "note": "Biểu đồ theo tháng & điểm nhấn được bổ sung từ dữ liệu hoạt động trong DB; toàn bộ số liệu tổng kết giữ nguyên theo bản chốt lịch sử.",
        }

    return slide_data
