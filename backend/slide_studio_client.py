"""Client fail-closed gọi owner service image_to_text (slide-compose.v1) từ SSO_HC."""
from __future__ import annotations

import os
from typing import Any, Dict, List
from urllib.parse import urlsplit

import httpx


class SlideStudioClientError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)


def _fmt_num(val: Any, decimals: int = 0) -> str:
    try:
        n = float(val or 0)
    except (TypeError, ValueError):
        n = 0.0
    if decimals <= 0:
        return f"{int(round(n)):,}".replace(",", ".")
    s = f"{n:,.{decimals}f}"
    return s.replace(",", "_").replace(".", ",").replace("_", ".")


def _validate_base_url(raw_url: str) -> str:
    value = str(raw_url or "").strip().rstrip("/")
    if not value:
        raise SlideStudioClientError(
            503,
            "UNCONFIGURED",
            "Chưa cấu hình IMAGE_TO_TEXT_URL để kết nối Slide Studio.",
        )
    try:
        parsed = urlsplit(value)
        parsed.port  # validate port if present
    except ValueError as exc:
        raise SlideStudioClientError(
            503,
            "UNCONFIGURED",
            "Giá trị IMAGE_TO_TEXT_URL không hợp lệ.",
        ) from exc
    host = (parsed.hostname or "").lower()
    is_local = host in {"127.0.0.1", "localhost", "::1", "host.docker.internal"} or host.endswith(".localhost")
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (parsed.scheme == "http" and not is_local)
    ):
        raise SlideStudioClientError(
            503,
            "UNCONFIGURED",
            "IMAGE_TO_TEXT_URL phải dùng HTTPS (chỉ cho phép HTTP với localhost).",
        )
    return value


def _build_studio_url(base_url: str, editor_url: str, public_url: str) -> str:
    pub = str(public_url or "").strip()
    if pub.startswith("https://") or pub.startswith("http://"):
        return pub
    pub_base = str(os.environ.get("IMAGE_TO_TEXT_PUBLIC_URL") or "").strip().rstrip("/")
    path = editor_url if str(editor_url or "").startswith("/") else f"/{editor_url}"
    if pub_base.startswith("https://") or pub_base.startswith("http://"):
        return f"{pub_base}{path}"
    return f"{base_url}{path}"


def build_sso_hc_slide_deck(event_meta: Dict[str, Any], slide_data: Dict[str, Any]) -> Dict[str, Any]:
    """Chuyển snapshot tổng kết thật (sso-hc.summary-snapshot/v1) sang deck JSON của Slide Studio."""
    if not isinstance(slide_data, dict):
        raise SlideStudioClientError(400, "NO_DATA", "Chưa có dữ liệu tổng kết để tạo Slide.")

    kpis = slide_data.get("kpis") if isinstance(slide_data.get("kpis"), dict) else {}
    sports = slide_data.get("sports") if isinstance(slide_data.get("sports"), list) else []
    run_walk_top = slide_data.get("run_walk_top") if isinstance(slide_data.get("run_walk_top"), dict) else {}
    sso_kcal_top = slide_data.get("sso_kcal_top") if isinstance(slide_data.get("sso_kcal_top"), dict) else {}
    dept_ranking = slide_data.get("dept_ranking") if isinstance(slide_data.get("dept_ranking"), list) else []
    rewards = slide_data.get("rewards") if isinstance(slide_data.get("rewards"), dict) else {}
    highlights = slide_data.get("highlights") if isinstance(slide_data.get("highlights"), dict) else {}
    monthly_trend = slide_data.get("monthly_trend") if isinstance(slide_data.get("monthly_trend"), list) else []

    has_any_table = bool(
        sports
        or dept_ranking
        or any(isinstance(v, list) and len(v) > 0 for v in run_walk_top.values())
        or any(isinstance(v, list) and len(v) > 0 for v in sso_kcal_top.values())
    )
    has_data = bool(slide_data.get("has_data")) or int(kpis.get("total_activities") or 0) > 0 or has_any_table
    if not has_data:
        raise SlideStudioClientError(
            400,
            "NO_DATA",
            "Chưa ghi nhận hoạt động hợp lệ nào trong sự kiện này để xuất sang Slide Studio.",
        )

    event_id = event_meta.get("id") or slide_data.get("event_id") or ""
    title = str(event_meta.get("title") or slide_data.get("event_title") or "Tổng kết sự kiện SSO's HC").strip()
    period_label = str(slide_data.get("period_label") or "Tổng kết giải đấu").strip()
    start_vi = str(slide_data.get("start_date_vi") or "").strip()
    end_vi = str(slide_data.get("end_date_vi") or "").strip()
    date_line = f"{start_vi} – {end_vi}" if (start_vi and end_vi) else period_label

    provenance = {
        "source_app": "sso-hc",
        "source_ref": f"event:{event_id}",
        "status": "verified",
    }

    slides: List[Dict[str, Any]] = [
        {
            "id": "s_01_cover",
            "layout": "cover",
            "duration_sec": 7,
            "transition": "fade-slide",
            "provenance": provenance,
            "content": {
                "eyebrow": f"SSO'S HC • {period_label.upper()}",
                "title": title,
                "subtitle": "Báo cáo tổng kết kết quả rèn luyện sức khỏe & phong trào thể thao",
                "meta": date_line,
            },
        },
        {
            "id": "s_02_kpis",
            "layout": "kpi_grid",
            "duration_sec": 9,
            "transition": "fade-slide",
            "provenance": provenance,
            "content": {
                "eyebrow": "TỔNG QUAN CHỈ SỐ",
                "title": f"Kết quả nổi bật • {period_label}",
                "kpis": [
                    {
                        "label": "VĐV tham gia",
                        "value": _fmt_num(kpis.get("participating_athletes") or kpis.get("total_registered_athletes")),
                        "delta": f"/ {_fmt_num(kpis.get('total_registered_athletes'))} đăng ký",
                        "tone": "neutral",
                    },
                    {
                        "label": "Lượt hoạt động hợp lệ",
                        "value": _fmt_num(kpis.get("total_activities")),
                        "delta": f"SSO: {_fmt_num(kpis.get('sso_activities'))}",
                        "tone": "positive",
                    },
                    {
                        "label": "Tổng quãng đường",
                        "value": f"{_fmt_num(kpis.get('total_distance_km'), 1)} km",
                        "delta": f"SSO: {_fmt_num(kpis.get('sso_distance_km'), 1)} km",
                        "tone": "neutral",
                    },
                    {
                        "label": "Tổng KCAL tiêu thụ",
                        "value": _fmt_num(kpis.get("total_kcal")),
                        "delta": f"{_fmt_num(kpis.get('total_hours'), 1)} giờ tập",
                        "tone": "warning",
                    },
                ],
                "note": (
                    f"Tổng giải thưởng: {_fmt_num(kpis.get('total_reward_amount'))} đ"
                    if float(kpis.get("total_reward_amount") or 0) > 0
                    else f"Khung thời gian dữ liệu: {date_line}"
                ),
            },
        },
    ]

    if sports:
        slides.append(
            {
                "id": "s_03_sports_bar",
                "layout": "chart_bar",
                "duration_sec": 9,
                "transition": "fade-slide",
                "provenance": provenance,
                "content": {
                    "eyebrow": "CƠ CẤU BỘ MÔN",
                    "title": "Lượt hoạt động theo môn thể thao",
                    "unit": "lượt",
                    "items": [
                        {
                            "label": str(sp.get("sport_type") or "Khác")[:60],
                            "value": float(sp.get("count") or 0),
                        }
                        for sp in sports[:12]
                    ],
                },
            }
        )

    rw_rows: List[List[str]] = []
    for gender in ("Nam", "Nữ"):
        entries = run_walk_top.get(gender)
        if not isinstance(entries, list):
            continue
        for item in entries[:5]:
            if not isinstance(item, dict):
                continue
            rw_rows.append([
                gender,
                f"#{item.get('rank') or ''}",
                str(item.get("full_name") or ""),
                str(item.get("department") or ""),
                f"{_fmt_num(item.get('total_dist'), 1)} km",
                _fmt_num(item.get("total_kcal")),
            ])
    if rw_rows:
        slides.append(
            {
                "id": "s_04_run_walk",
                "layout": "data_table",
                "duration_sec": 10,
                "transition": "fade-slide",
                "provenance": provenance,
                "content": {
                    "eyebrow": "BẢNG XẾP HẠNG CHẠY & ĐI BỘ",
                    "title": "Top VĐV Chạy & Đi bộ (Nam / Nữ)",
                    "headers": ["Bảng", "Hạng", "Họ và tên", "Đơn vị", "Quãng đường", "KCAL"],
                    "rows": rw_rows[:12],
                },
            }
        )

    sso_rows: List[List[str]] = []
    for gender in ("Nam", "Nữ"):
        entries = sso_kcal_top.get(gender)
        if not isinstance(entries, list):
            continue
        for item in entries[:5]:
            if not isinstance(item, dict):
                continue
            sso_rows.append([
                gender,
                f"#{item.get('rank') or ''}",
                str(item.get("full_name") or ""),
                str(item.get("department") or ""),
                _fmt_num(item.get("total_kcal")),
                f"{_fmt_num(item.get('total_dist'), 1)} km",
            ])
    if sso_rows:
        slides.append(
            {
                "id": "s_05_sso_kcal",
                "layout": "data_table",
                "duration_sec": 10,
                "transition": "fade-slide",
                "provenance": provenance,
                "content": {
                    "eyebrow": "KHỐI NỘI BỘ SSO",
                    "title": "Top VĐV Nội bộ SSO theo KCAL",
                    "headers": ["Bảng", "Hạng", "Họ và tên", "Phòng ban", "KCAL", "Quãng đường"],
                    "rows": sso_rows[:12],
                },
            }
        )

    if dept_ranking:
        slides.append(
            {
                "id": "s_06_dept",
                "layout": "data_table",
                "duration_sec": 10,
                "transition": "fade-slide",
                "provenance": provenance,
                "content": {
                    "eyebrow": "XẾP HẠNG TẬP THỂ",
                    "title": "Bảng xếp hạng Phòng ban",
                    "headers": ["Hạng", "Phòng ban", "Tham gia", "TB KCAL/người", "Tổng KCAL", "Tổng km"],
                    "rows": [
                        [
                            f"#{d.get('rank') or ''}",
                            str(d.get("department") or ""),
                            f"{d.get('active') or 0}/{d.get('members') or 0} ({d.get('participation_rate') or 0}%)",
                            _fmt_num(d.get("avg_kcal")),
                            _fmt_num(d.get("total_kcal")),
                            f"{_fmt_num(d.get('total_km'), 1)} km",
                        ]
                        for d in dept_ranking[:12]
                    ],
                },
            }
        )

    by_dept = rewards.get("by_department") if isinstance(rewards.get("by_department"), list) else []
    reward_total = float(rewards.get("total_amount") or kpis.get("total_reward_amount") or 0)
    if reward_total > 0 or by_dept:
        slides.append(
            {
                "id": "s_07_rewards",
                "layout": "data_table" if by_dept else "kpi_grid",
                "duration_sec": 9,
                "transition": "fade-slide",
                "provenance": provenance,
                "content": (
                    {
                        "eyebrow": "TỔNG HỢP KHEN THƯỞNG",
                        "title": f"Cơ cấu giải thưởng ({_fmt_num(reward_total)} đ)",
                        "headers": ["Phòng ban", "Số VĐV nhận", "Tổng tiền thưởng (đ)"],
                        "rows": [
                            [
                                str(b.get("department") or ""),
                                _fmt_num(b.get("count")),
                                _fmt_num(b.get("total")),
                            ]
                            for b in by_dept[:12]
                        ],
                    }
                    if by_dept
                    else {
                        "eyebrow": "TỔNG HỢP KHEN THƯỞNG",
                        "title": "Kinh phí giải thưởng kỳ tổng kết",
                        "kpis": [
                            {"label": "Tổng giải thưởng", "value": f"{_fmt_num(reward_total)} đ", "tone": "positive"},
                            {"label": "Số VĐV đạt thưởng", "value": _fmt_num(rewards.get("reward_athletes_count")), "tone": "neutral"},
                        ],
                    }
                ),
            }
        )

    takeaways: List[Dict[str, str]] = []
    if isinstance(highlights.get("most_active_athlete"), dict):
        a = highlights["most_active_athlete"]
        takeaways.append({
            "badge": "CHĂM CHỈ",
            "title": str(a.get("full_name") or ""),
            "detail": f"{a.get('department') or ''} • {_fmt_num(a.get('activities'))} buổi • {_fmt_num(a.get('total_kcal'))} KCAL",
            "tone": "positive",
        })
    if isinstance(highlights.get("longest_activity"), dict):
        a = highlights["longest_activity"]
        takeaways.append({
            "badge": "XA NHẤT",
            "title": f"{a.get('athlete_name') or ''} — {_fmt_num(a.get('distance_km'), 2)} km",
            "detail": f"{a.get('activity_name') or ''} ({a.get('sport_type') or ''})",
            "tone": "focus",
        })
    if isinstance(highlights.get("highest_kcal_activity"), dict):
        a = highlights["highest_kcal_activity"]
        takeaways.append({
            "badge": "KCAL CAO",
            "title": f"{a.get('athlete_name') or ''} — {_fmt_num(a.get('kcal_burned'))} KCAL",
            "detail": f"{a.get('activity_name') or ''} • {_fmt_num(a.get('distance_km'), 1)} km",
            "tone": "warning",
        })
    if isinstance(highlights.get("busiest_day"), dict):
        b = highlights["busiest_day"]
        takeaways.append({
            "badge": "SÔI ĐỘNG",
            "title": str(b.get("date_vi") or b.get("date") or ""),
            "detail": f"{_fmt_num(b.get('activities'))} lượt • {_fmt_num(b.get('total_km'), 1)} km",
            "tone": "neutral",
        })
    if takeaways or monthly_trend:
        slides.append(
            {
                "id": "s_08_recap",
                "layout": "recap",
                "duration_sec": 9,
                "transition": "fade-slide",
                "provenance": provenance,
                "content": {
                    "eyebrow": "ĐIỂM NHẤN TRONG KỲ",
                    "title": f"Tổng kết dấu ấn {period_label}",
                    "takeaways": takeaways[:4],
                    "next_steps": [
                        f"Ghi nhận {len(monthly_trend)} mốc tháng có hoạt động trong kỳ." if monthly_trend else f"Nguồn dữ liệu thật từ sự kiện #{event_id}.",
                    ],
                },
            }
        )

    slides.append(
        {
            "id": "s_99_closing",
            "layout": "quote_closing",
            "duration_sec": 6,
            "transition": "fade-slide",
            "provenance": provenance,
            "content": {
                "eyebrow": "SSO'S HC • NSMO (A2)",
                "title": "TRÂN TRỌNG CẢM ƠN!",
                "subtitle": f"{title} • {date_line}",
            },
        }
    )

    return {
        "title": title,
        "theme": "nsmo-official",
        "provenance": provenance,
        "slides": slides,
    }


def compose_event_on_slide_studio(
    event_meta: Dict[str, Any],
    slide_data: Dict[str, Any],
    owner_user: str = "",
) -> Dict[str, Any]:
    """Đẩy deck tổng kết thật sang image_to_text (/api/v1/slides/agent/compose)."""
    base_url = _validate_base_url(os.environ.get("IMAGE_TO_TEXT_URL", ""))
    token = str(os.environ.get("IMAGE_TO_TEXT_SERVICE_TOKEN") or "").strip()
    if len(token) < 24:
        raise SlideStudioClientError(
            503,
            "UNCONFIGURED",
            "Chưa cấu hình IMAGE_TO_TEXT_SERVICE_TOKEN (>= 24 ký tự) để gọi Slide Studio.",
        )

    payload = build_sso_hc_slide_deck(event_meta, slide_data)
    if owner_user:
        payload["owner_user"] = owner_user

    try:
        with httpx.Client(timeout=15.0, trust_env=False, follow_redirects=False) as client:
            resp = client.post(
                f"{base_url}/api/v1/slides/agent/compose",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Caller-App": "sso-hc",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise SlideStudioClientError(
            503,
            "UNAVAILABLE",
            f"Không kết nối được tới Slide Studio (image_to_text): {exc.__class__.__name__}",
        ) from exc

    if resp.status_code in {401, 403}:
        raise SlideStudioClientError(
            502,
            "AUTH_REJECTED",
            "Slide Studio từ chối service token của SSO_HC.",
        )
    if resp.status_code not in {200, 201}:
        raise SlideStudioClientError(
            502,
            "UPSTREAM_ERROR",
            f"Slide Studio trả về mã lỗi HTTP {resp.status_code}.",
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise SlideStudioClientError(
            502,
            "UPSTREAM_ERROR",
            "Phản hồi từ Slide Studio không phải JSON hợp lệ.",
        ) from exc

    deck_id = str(data.get("deck_id") or "").strip() if isinstance(data, dict) else ""
    editor_url = str(data.get("editor_url") or "").strip() if isinstance(data, dict) else ""
    if not deck_id or not editor_url:
        raise SlideStudioClientError(
            502,
            "UPSTREAM_ERROR",
            "Phản hồi từ Slide Studio thiếu deck_id hoặc editor_url.",
        )

    public_url = str(data.get("public_url") or editor_url).strip()
    return {
        "deck_id": deck_id,
        "version": data.get("version"),
        "slides_count": data.get("slides_count"),
        "theme": data.get("theme"),
        "editor_url": editor_url,
        "export_html_url": data.get("export_html_url") or f"/api/v1/slides/decks/{deck_id}/export/html",
        "public_url": public_url,
        "studio_url": _build_studio_url(base_url, editor_url, public_url),
    }
