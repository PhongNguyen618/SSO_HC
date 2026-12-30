import os
import hashlib
import time
import json
import requests
from contextlib import asynccontextmanager
from typing import Optional
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Depends, Request, Form, HTTPException, status, File, UploadFile, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv

# Tải các biến môi trường từ file .env
load_dotenv()

# Domain công khai của ứng dụng, dùng để build redirect_uri cho Strava OAuth
# Ví dụ: https://yourdomain.com hoặc http://localhost:8000 khi dev local
APP_URL = os.getenv("APP_URL", "").rstrip("/")

from backend.database import SessionLocal, engine, init_db, get_db, Config, Athlete, Activity, MetsRule, RewardRule, hash_password, CompetitionEvent, CompetitionRegistration, EventMultiplier, SupportTicket, HiddenRewardConfig, ArchivedEvent, get_sqlite_db_path, backup_sqlite_database, get_private_storage_dir, get_private_backup_dir, get_private_audit_log_path, safe_restrict_permissions
from backend.calculations import get_award_info, get_multiplier_for_date, check_suspicious_activity
from backend.sync_engine import sync_club_activities, get_config_dict, update_config, link_unlinked_activities, import_excel_files, run_serialized_maintenance
from backend.upload_utils import safe_remove_upload, save_optimized_image
from backend.summary_analytics import (
    build_event_summary_data,
    compute_period_bounds,
    enrich_legacy_slide_data_from_db,
    normalize_youtube_embed_url,
    parse_legacy_summary_text,
    render_summary_text,
)
from backend.auth import (
    get_admin_session, COOKIE_NAME, verify_password, needs_password_rehash,
    ATHLETE_COOKIE_NAME, OAUTH_NONCE_COOKIE, create_athlete_session,
    get_athlete_session, athlete_action_allowed, create_oauth_state, verify_oauth_state,
    create_admin_session, revoke_admin_session, revoke_all_admin_sessions
)

app = FastAPI(title="Strava SSO HC Web App")

# --- SECURITY HELPERS -------------------------------------------------------
def _request_is_https(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _set_athlete_session_cookie(response, request: Request, db: Session, athlete_id: int):
    response.set_cookie(
        key=ATHLETE_COOKIE_NAME,
        value=create_athlete_session(db, athlete_id),
        max_age=30 * 24 * 3600,
        httponly=True,
        secure=_request_is_https(request),
        samesite="lax",
    )
    return response


def _set_oauth_nonce_cookie(response, request: Request, nonce: str):
    response.set_cookie(
        key=OAUTH_NONCE_COOKIE,
        value=nonce,
        max_age=15 * 60,
        httponly=True,
        secure=_request_is_https(request),
        samesite="lax",
    )
    return response


def get_effective_strava_config(request: Request, db: Session):
    """
    Trả về (client_id, client_secret, redirect_base_url).
    Tự động phân biệt môi trường Localhost (chạy qua run.bat / port 8008) và VPS Production:
    - Nếu request tới từ localhost / 127.0.0.1:
      + Ưu tiên sử dụng STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET từ .env nếu có (App 164041 hỗ trợ localhost).
      + Sử dụng base URL của request hiện tại (ví dụ http://localhost:8008 hoặc http://127.0.0.1:8008).
    - Nếu request tới từ VPS / domain production (như ssohc.ppt-sso.com):
      + Ưu tiên sử dụng Client ID/Secret từ bảng configs (hoặc .env) và APP_URL.
    """
    configs = get_config_dict(db)
    host = (request.headers.get("host") or "").lower()
    is_local = "localhost" in host or "127.0.0.1" in host
    scheme = "https" if _request_is_https(request) else "http"

    env_client_id = (os.getenv("STRAVA_CLIENT_ID") or os.getenv("\ufeffSTRAVA_CLIENT_ID") or "").strip()
    env_client_secret = (os.getenv("STRAVA_CLIENT_SECRET") or os.getenv("\ufeffSTRAVA_CLIENT_SECRET") or "").strip()
    db_client_id = (configs.get("strava_client_id") or "").strip()
    db_client_secret = (configs.get("strava_client_secret") or "").strip()

    if is_local:
        client_id = env_client_id or db_client_id
        client_secret = env_client_secret or db_client_secret
        app_url = f"{scheme}://{host}"
    else:
        client_id = db_client_id or env_client_id
        client_secret = db_client_secret or env_client_secret
        app_url = APP_URL or f"{scheme}://{host}"

    return client_id, client_secret, app_url



def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


_rate_limit_store = {}
_rate_limit_lock = __import__("threading").Lock()
_RATE_LIMIT_MAX_KEYS = 5000


def _prune_rate_limit_store(now: float) -> None:
    stale_keys = []
    for k, entry in _rate_limit_store.items():
        if isinstance(entry, tuple):
            hits, win = entry
        else:
            hits, win = entry, 3600
        active = [ts for ts in hits if now - ts < win]
        if not active:
            stale_keys.append(k)
        else:
            _rate_limit_store[k] = (active, win)
    for k in stale_keys:
        _rate_limit_store.pop(k, None)
    if len(_rate_limit_store) > _RATE_LIMIT_MAX_KEYS:
        excess = len(_rate_limit_store) - _RATE_LIMIT_MAX_KEYS
        for k in list(_rate_limit_store.keys())[:excess]:
            _rate_limit_store.pop(k, None)


def _rate_limit(request: Request, bucket: str, limit: int, window_seconds: int) -> bool:
    """Small in-process limiter for CPU-heavy/public endpoints."""
    now = time.time()
    key = (bucket, _client_ip(request))
    with _rate_limit_lock:
        if len(_rate_limit_store) > 200:
            _prune_rate_limit_store(now)
        entry = _rate_limit_store.get(key)
        raw_hits = entry[0] if isinstance(entry, tuple) else (entry or [])
        hits = [ts for ts in raw_hits if now - ts < window_seconds]
        if len(hits) >= limit:
            _rate_limit_store[key] = (hits, window_seconds)
            return False
        hits.append(now)
        _rate_limit_store[key] = (hits, window_seconds)
    return True


def _identity_words(value: str):
    import re
    import unicodedata
    if not value:
        return []
    normalized = unicodedata.normalize("NFKD", value.strip().lower())
    normalized = "".join(c for c in normalized if not unicodedata.combining(c)).replace("đ", "d")
    return [w for w in re.findall(r"[a-z0-9]+", normalized) if len(w) >= 2]


def _strava_identity_matches(athlete: Athlete, strava_data: dict) -> bool:
    """Verify that the OAuth identity plausibly belongs to the selected athlete."""
    incoming_id = str(strava_data.get("id") or "").strip()
    if not incoming_id:
        return False

    # 1. Nếu ID trả về trùng khớp với ID đã lưu trong DB -> Hợp lệ ngay
    if athlete.strava_athlete_id and incoming_id == str(athlete.strava_athlete_id).strip():
        return True

    # 2. Nếu VĐV này đã từng xác minh OAuth thật trước đó (đã có refresh_token trong DB),
    # thì ID này là bất biến, ngăn chặn việc liên kết nhầm tài khoản Strava khác.
    if athlete.strava_athlete_id and athlete.strava_refresh_token:
        return False

    firstname = strava_data.get("firstname") or ""
    lastname = strava_data.get("lastname") or ""
    incoming_name = f"{firstname} {lastname}".strip()
    if not incoming_name:
        return False

    candidates = [athlete.full_name or ""]
    if athlete.strava_name:
        candidates.extend([x.strip() for x in athlete.strava_name.split(",") if x.strip()])

    incoming_clean = clean_name(incoming_name)
    incoming_words = set(_identity_words(incoming_name))
    for candidate in candidates:
        candidate_clean = clean_name(candidate)
        if incoming_clean and candidate_clean and incoming_clean == candidate_clean:
            return True
        if min(len(incoming_clean), len(candidate_clean)) >= 5 and (
            incoming_clean in candidate_clean or candidate_clean in incoming_clean
        ):
            return True
        candidate_words = set(_identity_words(candidate))
        overlap = incoming_words & candidate_words
        if len(overlap) >= 2:
            return True
        if len(overlap) == 1 and any(len(w) >= 4 for w in overlap) and min(len(incoming_words), len(candidate_words)) == 1:
            return True
    return False

def _valid_activity_clause():
    """Suspicious activities stay visible for audit but never contribute to ranking/rewards/KPIs."""
    return func.coalesce(Activity.is_suspicious, False) == False


def extract_strava_club_id(input_str: str) -> str:
    """Tự động trích xuất ID nhóm Strava từ đường link URL hoặc chuỗi nhập vào."""
    if not input_str:
        return ""
    input_str = input_str.strip()
    import re
    # Hỗ trợ link định dạng: https://www.strava.com/clubs/1534169 hoặc strava.com/clubs/1534169/...
    match = re.search(r'clubs/(\d+)', input_str)
    if match:
        return match.group(1)
    # Hỗ trợ link định dạng query param: club_id=1534169
    match2 = re.search(r'club.*?=(\d+)', input_str)
    if match2:
        return match2.group(1)
    # Nếu chỉ có chữ số thì trả về luôn
    if input_str.isdigit():
        return input_str
    return input_str

def clean_name(name: str) -> str:
    """Chuẩn hóa họ tên: viết thường, bỏ khoảng trắng và bỏ dấu tiếng Việt để so sánh trùng."""
    if not name:
        return ""
    import unicodedata
    name = name.strip().lower()
    name = "".join(name.split())
    # Loại bỏ dấu tiếng Việt
    name = unicodedata.normalize('NFKD', name)
    name = "".join([c for c in name if not unicodedata.combining(c)])
    # Thay thế chữ đ/Đ
    name = name.replace("đ", "d")
    return name

def duc_lo_frame_neu_duc(frame_image, scale=0.72, offset_x=0.0, offset_y=0.0):
    """
    Tự động đục lỗ tròn ở vị trí tùy chỉnh (offset X, Y theo phần trăm) nếu ảnh khung viền là ảnh đặc.
    Nếu ảnh đã được đục lỗ sẵn (điểm ở tâm đã trong suốt), giữ nguyên để tránh làm hỏng thiết kế.
    """
    try:
        from PIL import Image, ImageDraw
        img = frame_image.convert("RGBA")
        width, height = img.size
        
        # Tính toán tọa độ tâm dựa trên offset (offset_x, offset_y ở dạng số thực từ -0.5 đến 0.5)
        center_x = int(width * (0.5 + offset_x))
        center_y = int(height * (0.5 + offset_y))
        
        # Kiểm tra pixel ở tâm đục lỗ mới (đảm bảo nằm trong giới hạn ảnh)
        check_x = max(0, min(width - 1, center_x))
        check_y = max(0, min(height - 1, center_y))
        center_pixel = img.getpixel((check_x, check_y))
        
        # Nếu alpha = 0, tức là tâm đã trong suốt (đã được đục lỗ sẵn), trả về ảnh gốc
        if center_pixel[3] == 0:
            return frame_image
            
        # Ngược lại, tiến hành đục lỗ hình tròn
        empty = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        mask = Image.new("L", (width, height), 0)
        draw = ImageDraw.Draw(mask)
        
        r = int((min(width, height) * scale) / 2)
        draw.ellipse((center_x - r, center_y - r, center_x + r, center_y + r), fill=255)
        
        img.paste(empty, (0, 0), mask=mask)
        return img
    except Exception as e:
        print(f"Error in duc_lo_frame_neu_duc: {e}")
        return frame_image

def tao_frame_mau_neu_thieu(path_frame, size=1000):
    """
    Tu dong tao mot khung hinh dac mau dep mat (frame.png) neu chua co san.
    """
    from PIL import Image, ImageDraw
    if os.path.exists(path_frame):
        return
    
    print("Khong tim thay file frame.png, dang tu dong tao mot khung vien mau dac ky niem...")
    # Tao anh dac mau toi trung voi giao dien Studio
    frame = Image.new("RGB", (size, size), (24, 20, 42))
    draw = ImageDraw.Draw(frame)
    
    # Vien day hon de trung khop voi ty le lo duc mac dinh 65% (moi ben 17.5% vien)
    vien_day = int(size * 0.175)
    draw.ellipse((vien_day, vien_day, size - vien_day, size - vien_day), outline=(65, 105, 225), width=vien_day)
    draw.ellipse((vien_day + 15, vien_day + 15, size - vien_day - 15, size - vien_day - 15), 
                 outline=(255, 215, 0, 200), width=4)
    
    draw.arc((10, 10, size // 4, size // 4), start=180, end=270, fill=(255, 215, 0, 255), width=8)
    draw.arc((size - size // 4, size - size // 4, size - 10, size - 10), start=0, end=90, fill=(255, 215, 0, 255), width=8)
    
    draw.polygon([
        (size // 4, size - vien_day),
        (3 * size // 4, size - vien_day),
        (size - vien_day, size - size // 4),
        (vien_day, size - size // 4)
    ], fill=(220, 20, 60, 240)) # Crimson
    
    frame.save(path_frame, "PNG")
    print(f"Da tao thanh cong khung vien mau tai: {path_frame}")

# Đảm bảo các thư mục templates và static tồn tại
os.makedirs("templates", exist_ok=True)
os.makedirs("static/css", exist_ok=True)
os.makedirs("static/js", exist_ok=True)

app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/branding", StaticFiles(directory="branding"), name="branding")

@app.get("/favicon.ico", include_in_schema=False)
async def get_favicon():
    favicon_path = "static/favicon.ico"
    if os.path.exists(favicon_path):
        return FileResponse(favicon_path, media_type="image/x-icon")
    return Response(status_code=204)
APP_VERSION = "v1.4.0"
# Lấy thời gian deploy tự động từ ngày sửa đổi file main.py
try:
    main_path = os.path.abspath(__file__)
    mtime = os.path.getmtime(main_path)
    deploy_dt = datetime.fromtimestamp(mtime)
    DEPLOY_TIME = deploy_dt.strftime("%d/%m/%Y %H:%M:%S")
except Exception:
    DEPLOY_TIME = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

templates = Jinja2Templates(directory="templates")
templates.env.globals["APP_VERSION"] = APP_VERSION
templates.env.globals["DEPLOY_TIME"] = DEPLOY_TIME

scheduler = BackgroundScheduler()

def deduplicate_activities_logic(db: Session, mode: str = "all", dry_run: bool = False) -> dict:
    """Core logic dọn dẹp dữ liệu trùng lặp trong DB, hỗ trợ sai số (dung sai) nhỏ và lệch ngày."""
    try:
        activities = db.query(Activity).all()
        
        from collections import defaultdict
        from datetime import datetime
        import hashlib
        
        # Nhóm các hoạt động theo VĐV
        by_athlete = defaultdict(list)
        for act in activities:
            ath_key = act.athlete_id if act.athlete_id is not None else act.athlete_name_raw
            by_athlete[ath_key].append(act)
        
        # *** TỐI ƯU: Bỏ qua VĐV đã liên kết Strava OAuth trong Post-sync Dedup ***
        # VĐV đã kết nối tài khoản Strava (có strava_refresh_token) sẽ có hoạt động
        # với ID Strava chính xác (dạng {strava_id}_{event_id}), không bao giờ trùng lặp.
        # Việc so sánh chéo n×n là thừa và tốn tài nguyên cho những VĐV này.
        linked_athlete_ids = set()
        linked_athletes = db.query(Athlete.id).filter(Athlete.strava_refresh_token.isnot(None)).all()
        linked_athlete_ids = {a.id for a in linked_athletes}
        skipped_linked = 0
            
        to_delete = []
        updated_count = 0
        deleted_details = []
        
        for ath_key, act_list in by_athlete.items():
            if len(act_list) < 2:
                continue
            
            # Skip VĐV đã liên kết Strava - hoạt động có ID duy nhất, không cần fuzzy dedup
            if isinstance(ath_key, int) and ath_key in linked_athlete_ids:
                skipped_linked += 1
                continue
                
            # Sắp xếp các hoạt động để giữ lại bản ghi có thông tin tốt nhất
            def sort_key(x):
                has_athlete = 1 if x.athlete_id is not None else 0
                is_generic_name = 1 if x.name in ["Activity", "Hoạt động Strava"] else 0
                date_val = x.activity_date or "9999-12-31"
                return (-has_athlete, is_generic_name, date_val, x.id)
                
            act_list.sort(key=sort_key)
            
            # Đánh dấu các phần tử đã bị gộp để không so sánh trùng lặp nữa
            merged_indices = set()
            
            for i in range(len(act_list)):
                if i in merged_indices:
                    continue
                    
                act1 = act_list[i]
                act1_idx = i
                
                # So sánh chéo với các hoạt động phía sau
                for j in range(i + 1, len(act_list)):
                    if j in merged_indices:
                        continue
                        
                    act2 = act_list[j]
                    
                    # 1. Phải cùng giải đấu (event_id)
                    if act1.event_id != act2.event_id:
                        continue
                        
                    # 2. Phải cùng loại hình thể thao (sport_type)
                    if act1.sport_type != act2.sport_type:
                        continue
                        
                    # 3. Chênh lệch ngày không quá 4 ngày (để xử lý lệch múi giờ sâu hoặc đồng bộ trễ lịch sử)
                    date_diff_days = 999
                    if act1.activity_date and act2.activity_date:
                        try:
                            d1 = datetime.strptime(act1.activity_date, "%Y-%m-%d")
                            d2 = datetime.strptime(act2.activity_date, "%Y-%m-%d")
                            date_diff_days = abs((d1 - d2).days)
                        except Exception:
                            pass
                            
                    if date_diff_days > 4:
                        continue
                        
                    # Check overlap thời gian (bổ sung cho trường hợp ghi song song nhiều thiết bị)
                    time_overlap_dup = False
                    h_diff_val = 0
                    if act1.activity_date == act2.activity_date and act1.activity_time and act2.activity_time:
                        try:
                            parts1 = act1.activity_time.split(":")
                            parts2 = act2.activity_time.split(":")
                            h1, m1 = int(parts1[0]), int(parts1[1])
                            h2, m2 = int(parts2[0]), int(parts2[1])
                            start1 = h1 * 60 + m1
                            start2 = h2 * 60 + m2
                            
                            dur1 = act1.elapsed_time_min if act1.elapsed_time_min is not None else act1.moving_time_min
                            dur2 = act2.elapsed_time_min if act2.elapsed_time_min is not None else act2.moving_time_min
                            
                            dur1 = dur1 or 0.0
                            dur2 = dur2 or 0.0
                            
                            end1 = start1 + dur1
                            end2 = start2 + dur2
                            
                            overlap_mins = max(0.0, min(end1, end2) - max(start1, start2))
                            min_dur = min(dur1, dur2)
                            
                            diff_mins = abs(start1 - start2)
                            if min_dur > 0:
                                overlap_ratio = overlap_mins / min_dur
                                if overlap_ratio > 0.5 and diff_mins <= 15:
                                    time_overlap_dup = True
                                    
                            # Nếu chưa trùng overlap, kiểm tra trùng lệch múi giờ chẵn tiếng (h_diff từ 1 đến 14 tiếng)
                            if not time_overlap_dup:
                                h_diff = round(diff_mins / 60.0)
                                if 1 <= h_diff <= 14 and abs(diff_mins - h_diff * 60) <= 15:
                                    time_overlap_dup = True
                                    h_diff_val = h_diff
                        except Exception:
                            pass

                    # 5. Kiểm tra độ lệch cự ly (distance_km_raw)
                    dist1 = act1.distance_km_raw if act1.distance_km_raw is not None else act1.distance_km
                    dist2 = act2.distance_km_raw if act2.distance_km_raw is not None else act2.distance_km
                    dist_diff = abs((dist1 or 0.0) - (dist2 or 0.0))
                    
                    # 6. Kiểm tra độ lệch thời gian di chuyển (moving_time_min)
                    time_diff = abs((act1.moving_time_min or 0.0) - (act2.moving_time_min or 0.0))
                    
                    # 7. Kiểm tra độ lệch độ cao tăng thêm (elevation_gain_m)
                    elev_diff = abs((act1.elevation_gain_m or 0.0) - (act2.elevation_gain_m or 0.0))

                    # 4. Quy tắc về tên hoạt động: để tránh xóa nhầm hai hoạt động thực tế khác nhau tự đặt tên riêng
                    name1_clean = (act1.name or "").strip().lower()
                    name2_clean = (act2.name or "").strip().lower()
                    
                    generic_keywords = [
                        "activity", "hoạt động strava", "hoạt động", "workout", "run", "walk", "ride",
                        "morning run", "afternoon run", "evening run", "night run",
                        "morning walk", "afternoon walk", "evening walk", "night walk",
                        "morning ride", "afternoon ride", "evening ride", "night ride",
                        "lunch run", "lunch walk", "lunch ride"
                    ]
                    is_generic1 = name1_clean in generic_keywords or name1_clean == ""
                    is_generic2 = name2_clean in generic_keywords or name2_clean == ""
                    
                    # Nếu không phải trùng overlap thời gian và không quá giống nhau tuyệt đối (chặt chẽ) thì mới kiểm tra tên hoạt động nghiêm ngặt
                    is_similar_tight = dist_diff <= 0.05 and time_diff <= 1.0 and elev_diff <= 10.0
                    if name1_clean != name2_clean and (not is_generic1 or not is_generic2) and not time_overlap_dup and not is_similar_tight:
                        continue
                        
                    # Ngưỡng gộp an toàn:
                    # - Mặc định cự ly lệch <= 0.05 km, thời gian lệch <= 1.0 phút, độ cao lệch <= 10.0 m
                    # - Nếu lệch > 2 ngày: thắt chặt cự ly <= 0.02 km, thời gian <= 0.5 phút để tránh xóa nhầm hoạt động thật
                    max_dist_diff = 0.05
                    max_time_diff = 1.0
                    max_elev_diff = 10.0
                    if date_diff_days > 2:
                        max_dist_diff = 0.02
                        max_time_diff = 0.5
                        max_elev_diff = 5.0
                        
                    # Nếu phát hiện trùng lặp thời gian (overlap), ta nới lỏng dung sai thành tỷ lệ tương đối:
                    # - Cự ly lệch không quá 8% cự ly hoạt động (tối thiểu 0.05 km)
                    # - Thời gian lệch không quá 5% thời lượng hoạt động (tối thiểu 1.0 phút)
                    # - Độ cao lệch không quá 15m
                    if time_overlap_dup:
                        min_dist = min(dist1 or 0.0, dist2 or 0.0)
                        min_time = min(act1.moving_time_min or 0.0, act2.moving_time_min or 0.0)
                        max_dist_diff = max(0.05, 0.08 * min_dist)
                        max_time_diff = max(1.0, 0.05 * min_time)
                        max_elev_diff = max(10.0, 15.0)
                        
                    is_similar_static = dist_diff <= max_dist_diff and time_diff <= max_time_diff and elev_diff <= max_elev_diff
                    
                    # Xác định xem hoạt động này có nên được gộp ở chế độ hiện tại không
                    should_merge = False
                    reason = ""
                    if is_similar_tight:
                        if mode in ["all", "standard"]:
                            should_merge = True
                            reason = "Trùng thông số tuyệt đối (cự ly <= 50m, thời gian <= 1m)"
                    elif time_overlap_dup and is_similar_static:
                        if mode in ["all", "two_devices"]:
                            should_merge = True
                            if h_diff_val > 0:
                                reason = f"Trùng 2 thiết bị lệch múi giờ (lệch ~{h_diff_val}h, cự ly lệch <= 8%)"
                            else:
                                reason = "Trùng lặp 2 thiết bị (chồng chéo thời gian > 50%, lệch cự ly <= 8%)"

                    # Chế độ dọn trùng Chủ nhật: cùng thông số chặt, KHÁC ngày, 1 bản là CN
                    if not should_merge and mode in ["all", "sunday_dup"] and is_similar_tight and date_diff_days >= 1:
                        day1 = d1.weekday() if 'd1' in dir() else -1
                        day2 = d2.weekday() if 'd2' in dir() else -1
                        # Chỉ xét khi 1 trong 2 bản là CN (weekday=6) và bản kia không phải CN
                        if (day1 == 6) != (day2 == 6):
                            should_merge = True
                            sun_date = act1.activity_date if day1 == 6 else act2.activity_date
                            real_date = act2.activity_date if day1 == 6 else act1.activity_date
                            reason = f"Trùng lặp CN (grace period gán nhầm {real_date} → {sun_date})"
                            
                    if should_merge:
                        # Quyết định giữ lại bản ghi tối ưu hơn
                        mult1 = act1.multiplier or 1.0
                        mult2 = act2.multiplier or 1.0
                        
                        act_to_delete = None
                        act_to_keep = None
                        
                        if mult1 > mult2:
                            act_to_delete = act2
                            act_to_keep = act1
                            to_delete.append(act2.id)
                            merged_indices.add(j)
                        elif mult2 > mult1:
                            act_to_delete = act1
                            act_to_keep = act2
                            to_delete.append(act1.id)
                            merged_indices.add(act1_idx)
                            act1 = act2
                            act1_idx = j
                        else: # mult1 == mult2 (Bằng hệ số nhân, giữ lại bản ghi có cự ly dài hơn)
                            dist_1_val = act1.distance_km_raw if act1.distance_km_raw is not None else act1.distance_km
                            dist_2_val = act2.distance_km_raw if act2.distance_km_raw is not None else act2.distance_km
                            if (dist_1_val or 0.0) >= (dist_2_val or 0.0):
                                act_to_delete = act2
                                act_to_keep = act1
                                to_delete.append(act2.id)
                                merged_indices.add(j)
                            else:
                                act_to_delete = act1
                                act_to_keep = act2
                                to_delete.append(act1.id)
                                merged_indices.add(act1_idx)
                                act1 = act2
                                act1_idx = j
                                
                        if act_to_delete and act_to_keep:
                            ath_name = db.query(Athlete.full_name).filter(Athlete.id == act1.athlete_id).scalar() or act1.athlete_name_raw or "VĐV ẩn danh"
                            deleted_details.append({
                                "athlete_name": ath_name,
                                "deleted": {
                                    "id": act_to_delete.id,
                                    "name": act_to_delete.name or "Hoạt động Strava",
                                    "distance": act_to_delete.distance_km,
                                    "time": act_to_delete.moving_time_min,
                                    "date": act_to_delete.activity_date
                                },
                                "kept": {
                                    "id": act_to_keep.id,
                                    "name": act_to_keep.name or "Hoạt động Strava",
                                    "distance": act_to_keep.distance_km,
                                    "time": act_to_keep.moving_time_min,
                                    "date": act_to_keep.activity_date
                                },
                                "reason": reason
                            })
                            
                # Giữ nguyên ID nguyên bản của hoạt động chính (act1) để tránh việc Strava đồng bộ lại
                pass

                        
        deleted_count = 0
        if to_delete:
            if not dry_run:
                # BACKUP LOGIC: Lưu trữ bản sao của các hoạt động sắp bị xóa tự động vào file jsonl
                try:
                    import json
                    import os
                    backup_activities = db.query(Activity).filter(Activity.id.in_(to_delete)).all()
                    backup_file = get_private_audit_log_path()
                    os.makedirs(os.path.dirname(backup_file), exist_ok=True)
                    
                    with open(backup_file, "a", encoding="utf-8") as f:
                        for act in backup_activities:
                            act_dict = {
                                "id": act.id,
                                "athlete_id": act.athlete_id,
                                "event_id": act.event_id,
                                "athlete_name_raw": act.athlete_name_raw,
                                "name": act.name,
                                "type": act.type,
                                "sport_type": act.sport_type,
                                "distance_km": act.distance_km,
                                "moving_time_min": act.moving_time_min,
                                "elapsed_time_min": act.elapsed_time_min,
                                "pace_min_km": act.pace_min_km,
                                "elevation_gain_m": act.elevation_gain_m,
                                "activity_date": act.activity_date,
                                "activity_time": act.activity_time,
                                "kcal_burned": act.kcal_burned,
                                "mets_value": act.mets_value,
                                "is_suspicious": act.is_suspicious,
                                "suspicion_reason": act.suspicion_reason,
                                "distance_km_raw": act.distance_km_raw,
                                "kcal_burned_raw": act.kcal_burned_raw,
                                "multiplier": act.multiplier,
                                "backup_time": datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                            }
                            f.write(json.dumps(act_dict, ensure_ascii=False) + "\n")
                except Exception as backup_err:
                    print(f"Deduplicate Backup Error: {backup_err}")
                
                deleted_count = db.query(Activity).filter(Activity.id.in_(to_delete)).delete(synchronize_session=False)
                db.commit()
            else:
                deleted_count = len(to_delete)
        else:
            if not dry_run:
                db.commit()
            
        mode_vi = "tất cả"
        if mode == "standard":
            mode_vi = "cơ bản"
        elif mode == "two_devices":
            mode_vi = "2 thiết bị"
        elif mode == "sunday_dup":
            mode_vi = "trùng CN"
            
        action_word = "Phát hiện" if dry_run else "Đã dọn dẹp thành công"
        skip_msg = f" (bỏ qua {skipped_linked} VĐV đã liên kết Strava)" if skipped_linked > 0 else ""
        return {
            "deleted_count": deleted_count,
            "updated_count": updated_count,
            "deleted_details": deleted_details,
            "skipped_linked_athletes": skipped_linked,
            "message": f"{action_word} {deleted_count} hoạt động trùng lặp ở chế độ {mode_vi}.{skip_msg}"
        }
    except Exception as e:
        db.rollback()
        raise e

def _deduplicate_if_sync_idle():
    """Deduplicate under the same lock used by sync to avoid concurrent SQLite writes."""
    def _work():
        db = SessionLocal()
        try:
            print("Background Sync: Auto deduplicating activities...")
            return deduplicate_activities_logic(db)
        finally:
            db.close()

    acquired, result = run_serialized_maintenance(_work)
    if not acquired:
        print("Background Sync: Skip deduplication because another sync has already started.")
        return None
    return result


def run_background_sync():
    print("Background Sync: Starting periodic sync...")
    res = sync_club_activities()
    print(f"Background Sync: Completed. Status: {res.get('status')}, New activities: {res.get('new_activities')}")

    # Chỉ hậu xử lý sau một lượt sync thực sự thành công/partial.
    if res.get("status") in ("success", "partial"):
        try:
            dedup_res = _deduplicate_if_sync_idle()
            if dedup_res:
                print(f"Background Sync: Auto deduplicated. Deleted: {dedup_res['deleted_count']}, Updated: {dedup_res['updated_count']}")
        except Exception as e:
            print(f"Background Sync: Error during auto deduplication: {e}")

    # Tự động tổng kết & tạo Slide lịch sử cho các giải đấu đã quá ngày kết thúc
    run_auto_archive_ended_competitions()

def run_auto_db_backup():
    """Tự động sao lưu SQLite nhất quán định kỳ hàng ngày, giữ tối đa 5 bản gần nhất."""
    print("Auto Backup: Starting database backup...")
    db_path = get_sqlite_db_path()
    if not db_path or not os.path.exists(db_path):
        print(f"Auto Backup: Main DB file not found at {db_path}. Skip.")
        return

    backup_dir = get_private_backup_dir()
    time_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_filename = f"SSO_HC_auto_{APP_VERSION}_{time_str}.db"
    backup_path = os.path.join(backup_dir, backup_filename)

    try:
        backup_sqlite_database(backup_path)
        print(f"Auto Backup: Successfully created consistent backup at {backup_path}")
        backups = [os.path.join(backup_dir, f) for f in os.listdir(backup_dir) if f.startswith("SSO_HC_auto_") and f.endswith(".db")]
        backups.sort(key=os.path.getmtime)
        while len(backups) > 5:
            oldest = backups.pop(0)
            try:
                os.remove(oldest)
            except Exception as rm_ex:
                print(f"Auto Backup: Failed to remove oldest backup: {rm_ex}")
    except Exception as e:
        print(f"Auto Backup: Error during database backup: {e}")

def start_scheduler():
    db = SessionLocal()
    try:
        interval_val = db.query(Config).filter(Config.key == "sync_interval_hours").first()
        interval = int(interval_val.value) if interval_val and interval_val.value else 1
    except Exception:
        interval = 1
    finally:
        db.close()
        
    # Xóa job cũ nếu tồn tại
    if scheduler.get_job("strava_sync_job"):
        scheduler.remove_job("strava_sync_job")
        
    scheduler.add_job(
        run_background_sync,
        "interval",
        hours=interval,
        id="strava_sync_job",
        replace_existing=True
    )
    
    # Đăng ký job tự động backup DB mỗi 24 giờ
    if scheduler.get_job("db_auto_backup_job"):
        scheduler.remove_job("db_auto_backup_job")
    scheduler.add_job(
        run_auto_db_backup,
        "interval",
        hours=24,
        id="db_auto_backup_job",
        replace_existing=True
    )

    # Đăng ký job kiểm tra và tự động tổng kết Slide cho các giải đã kết thúc mỗi 6 giờ
    if scheduler.get_job("auto_archive_ended_competitions_job"):
        scheduler.remove_job("auto_archive_ended_competitions_job")
    scheduler.add_job(
        run_auto_archive_ended_competitions,
        "interval",
        hours=6,
        id="auto_archive_ended_competitions_job",
        replace_existing=True
    )
    
    if not scheduler.running:
        scheduler.start()
    print(f"Scheduler: Started periodic background sync every {interval} hours.")

def _migrate_legacy_public_backups():
    """Move legacy DB/audit backups out of /static so they cannot be downloaded anonymously."""
    import shutil

    private_backup_dir = get_private_backup_dir()
    legacy_backup_dir = os.path.join("static", "uploads", "backups")
    if os.path.isdir(legacy_backup_dir):
        for name in os.listdir(legacy_backup_dir):
            src = os.path.join(legacy_backup_dir, name)
            if not os.path.isfile(src) or not name.lower().endswith(".db"):
                continue
            dest = os.path.join(private_backup_dir, name)
            if os.path.exists(dest):
                stem, ext = os.path.splitext(name)
                dest = os.path.join(private_backup_dir, f"{stem}_legacy_{int(time.time())}{ext}")
            try:
                shutil.move(src, dest)
                safe_restrict_permissions(dest, 0o600)
                print(f"Security Migration: moved public DB backup to {dest}")
            except Exception as exc:
                print(f"Security Migration: could not move {src}: {exc}")
        try:
            if not os.listdir(legacy_backup_dir):
                os.rmdir(legacy_backup_dir)
        except Exception:
            pass

    legacy_audit = os.path.join("static", "uploads", "deleted_activities_backup.jsonl")
    if os.path.isfile(legacy_audit):
        private_audit = get_private_audit_log_path()
        try:
            os.makedirs(os.path.dirname(private_audit), exist_ok=True)
            with open(private_audit, "ab") as out_f, open(legacy_audit, "rb") as in_f:
                shutil.copyfileobj(in_f, out_f)
            os.remove(legacy_audit)
            print(f"Security Migration: moved public activity audit log to {private_audit}")
        except Exception as exc:
            print(f"Security Migration: could not move legacy audit log: {exc}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Đảm bảo thư mục public cần thiết và vùng lưu trữ riêng tư tồn tại.
    os.makedirs("static/uploads", exist_ok=True)
    os.makedirs("static/uploads/avatars", exist_ok=True)
    get_private_backup_dir()
    os.makedirs(os.path.dirname(get_private_audit_log_path()), exist_ok=True)
    _migrate_legacy_public_backups()
    # Khởi tạo frame mặc định nếu thiếu
    tao_frame_mau_neu_thieu("static/uploads/frame.png")
    # Khởi tạo database và di chuyển dữ liệu cũ từ Excel nếu có
    init_db()
    # Khởi chạy Scheduler đồng bộ ngầm
    start_scheduler()
    # Đồng bộ lần đầu khi chạy ứng dụng (chạy bất đồng bộ để tránh block startup)
    import threading
    threading.Thread(target=run_background_sync, daemon=True).start()
    threading.Thread(target=run_auto_db_backup, daemon=True).start()
    try:
        yield
    finally:
        if scheduler.running:
            scheduler.shutdown()


app.router.lifespan_context = lifespan

# --- CUSTOM JINJA FILTERS ---
def format_currency(value):
    try:
        return f"{int(value):,} VND".replace(",", ".")
    except (ValueError, TypeError):
        return "0 VND"

templates.env.filters["currency"] = format_currency

# --- GLOBAL JINJA CONTEXT ---
def get_global_configs():
    db = SessionLocal()
    try:
        from backend.sync_engine import get_config_dict
        configs = get_config_dict(db)
        
        # Chỉ hiện Welcome Banner cho các giải đấu mới đang hoạt động (không hiện cho giải trường kỳ SSO's HC ID=1)
        active_event = db.query(CompetitionEvent).filter(
            CompetitionEvent.is_active == True,
            CompetitionEvent.id != 1
        ).order_by(CompetitionEvent.id.desc()).first()
        if active_event:
            if active_event.title:
                configs["rules_title"] = active_event.title
            if active_event.rules_description or active_event.description:
                configs["rules_description"] = active_event.rules_description or active_event.description
            if active_event.rules_banner_text:
                configs["rules_banner_text"] = active_event.rules_banner_text
            if active_event.rules_general_text:
                configs["rules_general_text"] = active_event.rules_general_text
            if active_event.banner_image:
                configs["rules_banner_image"] = active_event.banner_image
            configs["active_event_id"] = active_event.id
            
        # Tạo mã hash duy nhất cho nội dung quy chế/banner để tự động kích hoạt lại popup ở client-side khi có thay đổi
        import hashlib
        r_ver = configs.get("rules_version", "1.0")
        r_txt = configs.get("rules_banner_text", "")
        r_img = configs.get("rules_banner_image", "")
        raw_str = f"{r_ver}_{r_txt}_{r_img}"
        configs["rules_hash"] = hashlib.md5(raw_str.encode("utf-8")).hexdigest()[:8]
                
        return configs
    except Exception:
        return {}
    finally:
        db.close()

templates.env.globals["get_configs"] = get_global_configs

def get_department_members(db: Session, start_date: str = None, end_date: str = None, event_id: int = None) -> dict:
    """Calculate department member counts dynamically based on active registered athletes who have activities in the timeframe, or configured event department sizes."""
    dept_members = {}
    
    # 1. Nếu có event_id và giải đấu đó cấu hình sĩ số phòng ban riêng (JSON)
    if event_id:
        event = db.query(CompetitionEvent).filter(CompetitionEvent.id == event_id).first()
        if event and event.department_members:
            try:
                import json
                configured = json.loads(event.department_members)
                if isinstance(configured, dict):
                    # Trích xuất sĩ số từ JSON
                    dept_members = {k: int(v) for k, v in configured.items() if v}
            except Exception as e:
                print(f"Error parsing event department_members JSON: {e}")
                
    # 2. Nếu không có cấu hình riêng hoặc cấu hình bị lỗi, lấy cấu hình chung từ Config
    if not dept_members:
        try:
            import json
            dept_members_conf = db.query(Config).filter(Config.key == "department_members").first()
            if dept_members_conf and dept_members_conf.value:
                configured = json.loads(dept_members_conf.value)
                if isinstance(configured, dict):
                    dept_members = {k: int(v) for k, v in configured.items() if v}
        except Exception as e:
            print(f"Error parsing global department_members Config: {e}")
            
    # 3. Tính toán bổ sung động cho các phòng ban dựa trên số VĐV thực tế nếu không có cấu hình cố định
    try:
        # Lấy danh sách phòng ban thực tế từ database
        all_depts = db.query(Athlete.department).filter(Athlete.department != None, Athlete.department != '').distinct().all()
        for row in all_depts:
            dept_name = row[0]
            if dept_name and dept_name not in dept_members:
                # Nếu chưa được cấu hình, đếm số VĐV thực tế đang hoạt động
                if event_id:
                    active_count = db.query(Athlete).join(
                        CompetitionRegistration,
                        Athlete.id == CompetitionRegistration.athlete_id
                    ).filter(
                        Athlete.department == dept_name,
                        Athlete.is_active == True,
                        CompetitionRegistration.event_id == event_id
                    ).count()
                else:
                    active_count = db.query(Athlete).filter(Athlete.department == dept_name, Athlete.is_active == True).count()
                dept_members[dept_name] = active_count or 1
    except Exception as e:
        print(f"Error resolving dynamic department members fallback: {e}")
        
    return dept_members

# --- FRONTEND ROUTES ---
@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    event_id: Optional[str] = None,
    start_date: str = None,
    end_date: str = None,
    db: Session = Depends(get_db)
):
    """
    Trang chủ hiển thị Bảng xếp hạng (BXH), Tìm kiếm và Thống kê tổng quan theo khung thời gian.
    Hỗ trợ lọc theo giải đấu (event_id).
    """
    configs = get_config_dict(db)
    
    # Bổ sung thông tin active event và rules_hash vào configs để welcome modal hoạt động chính xác
    active_event = db.query(CompetitionEvent).filter(
        CompetitionEvent.is_active == True,
        CompetitionEvent.id != 1
    ).order_by(CompetitionEvent.id.desc()).first()
    if active_event:
        configs["active_event_id"] = active_event.id
        if active_event.title:
            configs["rules_title"] = active_event.title
        if active_event.rules_description or active_event.description:
            configs["rules_description"] = active_event.rules_description or active_event.description
        if active_event.rules_banner_text:
            configs["rules_banner_text"] = active_event.rules_banner_text
        if active_event.rules_general_text:
            configs["rules_general_text"] = active_event.rules_general_text
        if active_event.banner_image:
            configs["rules_banner_image"] = active_event.banner_image
        if active_event.rules_group_qr:
            configs["rules_group_qr"] = active_event.rules_group_qr
            
    import hashlib
    r_ver = configs.get("rules_version", "1.0")
    r_txt = configs.get("rules_banner_text", "")
    r_img = configs.get("rules_banner_image", "")
    configs["rules_hash"] = hashlib.md5(f"{r_ver}_{r_txt}_{r_img}".encode("utf-8")).hexdigest()[:8]
    
    # Lấy danh sách giải đấu đang hoạt động
    active_competitions = db.query(CompetitionEvent).filter(CompetitionEvent.is_active == True).order_by(CompetitionEvent.id).all()
    
    # Parse event_id safely to avoid 422 errors for empty queries like event_id=
    parsed_event_id = None
    if event_id is not None and str(event_id).strip():
        try:
            parsed_event_id = int(str(event_id).strip())
        except ValueError:
            pass

    # Xác định giải đấu được chọn
    selected_event = None
    if parsed_event_id:
        selected_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == parsed_event_id).first()
    if not selected_event and active_competitions:
        # Ưu tiên chọn giải đấu mới hoạt động (ID != 1) sắp xếp theo ID giảm dần, nếu không có thì fallback giải ID=1
        new_active = [c for c in active_competitions if c.id != 1]
        if new_active:
            selected_event = sorted(new_active, key=lambda x: x.id, reverse=True)[0]
        else:
            selected_event = active_competitions[0]
        event_id = selected_event.id
    else:
        event_id = selected_event.id if selected_event else None
    
    # Lấy cấu hình hiển thị cột của BXH Cá nhân
    col_configs = {
        "show_col_gender": configs.get("show_col_gender", "true").lower() == "true",
        "show_col_dept": configs.get("show_col_dept", "true").lower() == "true",
        "show_col_dist": configs.get("show_col_dist", "true").lower() == "true",
        "show_col_time": configs.get("show_col_time", "true").lower() == "true",
        "show_col_award": configs.get("show_col_award", "true").lower() == "true",
    }
    
    # 0. Xử lý khung thời gian mặc định
    # Nếu có giải đấu được chọn, sử dụng khoảng thời gian của giải đấu đó
    if not start_date or not end_date:
        if selected_event and selected_event.start_date and selected_event.end_date:
            if not start_date:
                start_date = selected_event.start_date
            if not end_date:
                end_date = selected_event.end_date
        else:
            # Fallback: 7 ngày từ ngày có hoạt động mới nhất
            base_query = db.query(func.max(Activity.activity_date)).filter(_valid_activity_clause())
            if event_id:
                base_query = base_query.filter(Activity.event_id == event_id)
            max_date_str = base_query.scalar()
            if max_date_str:
                try:
                    end_dt = datetime.strptime(max_date_str, "%Y-%m-%d")
                except ValueError:
                    end_dt = datetime.now()
            else:
                end_dt = datetime.now()
            
            start_dt = end_dt - timedelta(days=6)
            
            if not start_date:
                start_date = start_dt.strftime("%Y-%m-%d")
            if not end_date:
                end_date = end_dt.strftime("%Y-%m-%d")

    # Xây dựng bộ lọc cơ bản cho giải đấu + khoảng thời gian
    base_filters = [Activity.activity_date >= start_date, Activity.activity_date <= end_date, _valid_activity_clause()]
    if event_id:
        base_filters.append(Activity.event_id == event_id)
        if selected_event:
            allowed_sports = [s.strip() for s in (selected_event.ranking_sports or "All").split(",") if s.strip()]
            if "All" not in allowed_sports:
                base_filters.append(Activity.sport_type.in_(allowed_sports))

    # 1. Thống kê tổng quan (Kpi Cards)
    total_kcal = db.query(func.sum(Activity.kcal_burned))\
        .filter(*base_filters)\
        .scalar() or 0
    total_dist = db.query(func.sum(Activity.distance_km))\
        .filter(*base_filters)\
        .scalar() or 0
    if event_id:
        total_athletes = db.query(CompetitionRegistration).filter(CompetitionRegistration.event_id == event_id).count()
    else:
        total_athletes = db.query(Athlete).filter(Athlete.is_active == True).count()
    
    # 2. Xếp hạng cá nhân (BXH Tổng) theo KCAL (Chỉ các VĐV đã đăng ký giải đấu này)
    query_stats = db.query(
        Athlete.id,
        Athlete.full_name,
        Athlete.gender,
        Athlete.department,
        Athlete.avatar_url,
        func.sum(Activity.distance_km).label("total_dist"),
        func.sum(Activity.moving_time_min).label("total_time"),
        func.sum(Activity.kcal_burned).label("total_kcal")
    ).join(Activity, Athlete.id == Activity.athlete_id)
    
    if event_id:
        query_stats = query_stats.join(
            CompetitionRegistration,
            (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id)
        )
        
    athlete_stats_query = query_stats.filter(Athlete.is_active == True, *base_filters)\
     .group_by(Athlete.id)
     
    is_distance = selected_event and getattr(selected_event, "ranking_metric", "kcal") == "distance"
    if is_distance:
        athlete_stats = athlete_stats_query.order_by(func.sum(Activity.distance_km).desc()).all()
    else:
        athlete_stats = athlete_stats_query.order_by(func.sum(Activity.kcal_burned).desc()).all()
     
    # Tính giải thưởng tương ứng cho từng VĐV trên BXH
    hidden_depts = set()
    if event_id:
        hidden_depts = {r.department for r in db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == event_id).all()}

    ranked_athletes = []
    for rank, item in enumerate(athlete_stats, 1):
        metric_value = item.total_dist if is_distance else item.total_kcal
        award_info = get_award_info(item.gender, metric_value or 0, db, event_id=event_id)
        is_sso = (item.department or "").strip().upper().startswith("SSO")
        is_hidden = (not is_sso) or (item.department in hidden_depts)
        ranked_athletes.append({
            "rank": rank,
            "id": item.id,
            "full_name": item.full_name,
            "gender": item.gender,
            "department": item.department,
            "avatar_url": item.avatar_url,
            "total_dist": round(item.total_dist or 0, 1),
            "total_time": round((item.total_time or 0) / 60.0, 1), # Đổi sang giờ
            "total_kcal": int(item.total_kcal or 0),
            "award": 0 if is_hidden else award_info["reward_amount"],
            "has_award": False if is_hidden else award_info["has_award"],
            "hide_rewards": is_hidden
        })

    # 3. Xếp hạng theo Phòng ban
    dept_members = get_department_members(db, start_date, end_date, event_id=event_id)
    
    dept_query = db.query(
        Athlete.department,
        func.sum(Activity.kcal_burned).label("total_kcal"),
        func.sum(Activity.distance_km).label("total_dist"),
        func.sum(Activity.moving_time_min).label("total_time")
    ).join(Activity, Athlete.id == Activity.athlete_id)
    
    if event_id:
        dept_query = dept_query.join(
            CompetitionRegistration,
            (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id)
        )
        
    dept_query = dept_query.filter(Athlete.is_active == True, *base_filters)\
     .group_by(Athlete.department)
    dept_stats_raw = dept_query.all()
     
    dept_stats = []
    for item in dept_stats_raw:
        dept_name = item.department
        members = dept_members.get(dept_name, 1)
        total_k = item.total_kcal or 0
        total_d = item.total_dist or 0
        total_t = item.total_time or 0
        avg_k = total_k / members
        avg_d = total_d / members
        avg_t = (total_t / 60.0) / members
        
        dept_stats.append({
            "department": dept_name,
            "total_kcal": int(total_k),
            "total_distance": round(total_d, 1),
            "total_time": round(total_t / 60.0, 1),
            "members": members,
            "avg_kcal": round(avg_k, 0),
            "avg_distance": round(avg_d, 2),
            "avg_time": round(avg_t, 2)
        })
        
    if is_distance:
        dept_stats = sorted(dept_stats, key=lambda x: x["avg_distance"], reverse=True)
    else:
        dept_stats = sorted(dept_stats, key=lambda x: x["avg_kcal"], reverse=True)
        
    for idx, d in enumerate(dept_stats, 1):
        d["rank"] = idx

    # 4. Xếp hạng theo Môn Thể Thao (Nam / Nữ riêng)
    def get_sport_ranking(gender: str):
        stats_query = db.query(
            Athlete.id,
            Athlete.full_name,
            Activity.sport_type,
            func.sum(Activity.kcal_burned).label("total_kcal"),
            func.sum(Activity.distance_km).label("total_dist"),
            func.sum(Activity.moving_time_min).label("total_time")
        ).join(Activity, Athlete.id == Activity.athlete_id)
        
        if event_id:
            stats_query = stats_query.join(
                CompetitionRegistration,
                (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id)
            )
            
        if is_distance:
            stats = stats_query.filter(Athlete.is_active == True, Athlete.gender == gender, *base_filters)\
             .group_by(Athlete.id, Activity.sport_type)\
             .order_by(Activity.sport_type, func.sum(Activity.distance_km).desc()).all()
        else:
            stats = stats_query.filter(Athlete.is_active == True, Athlete.gender == gender, *base_filters)\
             .group_by(Athlete.id, Activity.sport_type)\
             .order_by(Activity.sport_type, func.sum(Activity.kcal_burned).desc()).all()
         
        grouped = {}
        for item in stats:
            sport = item.sport_type
            if sport not in grouped:
                grouped[sport] = []
            grouped[sport].append({
                "id": item.id,
                "full_name": item.full_name,
                "total_kcal": int(item.total_kcal or 0),
                "total_dist": round(item.total_dist or 0, 1),
                "total_time": round((item.total_time or 0) / 60.0, 1)
            })
            
        # Thêm thứ hạng vào danh sách
        for sport in grouped:
            for rank, ath in enumerate(grouped[sport], 1):
                ath["rank"] = rank

        # --- BỔ SUNG: Xếp hạng gộp Chạy & Đi bộ (Walk + Run) ---
        run_walk_query = db.query(
            Athlete.id,
            Athlete.full_name,
            func.sum(Activity.kcal_burned).label("total_kcal"),
            func.sum(Activity.distance_km).label("total_dist"),
            func.sum(Activity.moving_time_min).label("total_time")
        ).join(Activity, Athlete.id == Activity.athlete_id)\
         .filter(Activity.sport_type.in_(["Run", "Walk"]))

        if event_id:
            run_walk_query = run_walk_query.join(
                CompetitionRegistration,
                (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id)
            )

        if is_distance:
            run_walk_stats = run_walk_query.filter(Athlete.is_active == True, Athlete.gender == gender, *base_filters)\
             .group_by(Athlete.id)\
             .order_by(func.sum(Activity.distance_km).desc()).all()
        else:
            run_walk_stats = run_walk_query.filter(Athlete.is_active == True, Athlete.gender == gender, *base_filters)\
             .group_by(Athlete.id)\
             .order_by(func.sum(Activity.kcal_burned).desc()).all()

        run_walk_list = []
        for item in run_walk_stats:
            run_walk_list.append({
                "id": item.id,
                "full_name": item.full_name,
                "total_kcal": int(item.total_kcal or 0),
                "total_dist": round(item.total_dist or 0, 1),
                "total_time": round((item.total_time or 0) / 60.0, 1)
            })

        for rank, ath in enumerate(run_walk_list, 1):
            ath["rank"] = rank

        if run_walk_list:
            grouped["Chạy & Đi bộ"] = run_walk_list
        # --- KẾT THÚC BỔ SUNG ---
        
        return grouped

    sport_rank_male = get_sport_ranking("Nam")
    sport_rank_female = get_sport_ranking("Nữ")

    # Danh sách VĐV dùng cho tính năng tìm kiếm (search dropdown)
    all_athletes = db.query(Athlete).filter(Athlete.is_active == True).all()

    from backend.database import ArchivedEvent
    db_events = db.query(ArchivedEvent).order_by(ArchivedEvent.id.desc()).all()
    archived_events = [
        {
            "id": ev.id,
            "title": ev.title,
            "banner_image": ev.banner_image,
            "video_url": ev.video_url,
            "summary_text": ev.summary_text,
            "gallery_images": ev.gallery_images,
            "period_label": ev.period_label,
            "period_start": ev.period_start,
            "period_end": ev.period_end,
        }
        for ev in db_events
    ]

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "configs": configs,
            "total_kcal": int(total_kcal),
            "total_dist": round(total_dist, 1),
            "total_athletes": total_athletes,
            "ranked_athletes": ranked_athletes,
            "dept_stats": dept_stats,
            "sport_rank_male": sport_rank_male,
            "sport_rank_female": sport_rank_female,
            "all_athletes": all_athletes,
            "club_id": configs.get("strava_club_id"),
            "start_date": start_date,
            "end_date": end_date,
            "archived_events": archived_events,
            "col_configs": col_configs,
            "active_competitions": active_competitions,
            "selected_event": selected_event,
            "selected_event_id": event_id,
            "selected_metric": "distance" if is_distance else "kcal"
        }
    )

@app.get("/rules", response_class=HTMLResponse)
def rules_page(
    request: Request,
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Trang quy chế giải đấu."""
    configs = get_config_dict(db)
    
    # Lấy danh sách giải đấu đang hoạt động
    active_competitions = db.query(CompetitionEvent).filter(CompetitionEvent.is_active == True).order_by(CompetitionEvent.id).all()
    
    # Parse event_id safely to avoid 422 errors for empty queries like event_id=
    parsed_event_id = None
    if event_id is not None and str(event_id).strip():
        try:
            parsed_event_id = int(str(event_id).strip())
        except ValueError:
            pass

    # Xác định giải đấu được chọn
    selected_event = None
    if parsed_event_id:
        selected_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == parsed_event_id).first()
    if not selected_event and active_competitions:
        # Ưu tiên chọn giải đấu mới hoạt động (ID != 1) sắp xếp theo ID giảm dần, nếu không có thì fallback giải ID=1
        new_active = [c for c in active_competitions if c.id != 1]
        if new_active:
            selected_event = sorted(new_active, key=lambda x: x.id, reverse=True)[0]
        else:
            selected_event = active_competitions[0]
        
    if selected_event:
        if selected_event.title:
            configs["rules_title"] = selected_event.title
        if selected_event.rules_description or selected_event.description:
            configs["rules_description"] = selected_event.rules_description or selected_event.description
        if selected_event.rules_banner_text:
            configs["rules_banner_text"] = selected_event.rules_banner_text
        if selected_event.rules_general_text:
            configs["rules_general_text"] = selected_event.rules_general_text
        if selected_event.banner_image:
            configs["rules_banner_image"] = selected_event.banner_image
        if selected_event.rules_group_qr:
            configs["rules_group_qr"] = selected_event.rules_group_qr
            
    selected_event_id = selected_event.id if selected_event else None
    
    # Tạo mã hash quy chế sau khi đã ghi đè từ giải đấu
    import hashlib
    r_ver = configs.get("rules_version", "1.0")
    r_txt = configs.get("rules_banner_text", "")
    r_img = configs.get("rules_banner_image", "")
    configs["rules_hash"] = hashlib.md5(f"{r_ver}_{r_txt}_{r_img}".encode("utf-8")).hexdigest()[:8]
    
    allowed_sports = None
    if selected_event:
        allowed_sports = [s.strip() for s in (selected_event.ranking_sports or "All").split(",") if s.strip()]

    mets = []
    if selected_event_id:
        mets = db.query(MetsRule).filter(MetsRule.event_id == selected_event_id).order_by(MetsRule.sport_type, MetsRule.min_speed).all()
    if not mets:
        mets = db.query(MetsRule).filter(MetsRule.event_id == None).order_by(MetsRule.sport_type, MetsRule.min_speed).all()
        
    if allowed_sports and "All" not in allowed_sports:
        mets = [m for m in mets if m.sport_type in allowed_sports]
        
    rewards = []
    if selected_event_id:
        rewards = db.query(RewardRule).filter(RewardRule.event_id == selected_event_id).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()
        # Chỉ fallback về mốc mặc định nếu giải đấu là milestone và chưa cấu hình mốc nào
        if not rewards and selected_event and (selected_event.reward_type or "milestone") == "milestone":
            rewards = db.query(RewardRule).filter(RewardRule.event_id == None).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()
    else:
        rewards = db.query(RewardRule).filter(RewardRule.event_id == None).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()
    return templates.TemplateResponse(
        request=request,
        name="rules.html",
        context={
            "configs": configs,
            "mets": mets,
            "rewards": rewards,
            "active_competitions": active_competitions,
            "selected_event": selected_event,
            "selected_event_id": selected_event.id if selected_event else None
        }
    )

@app.get("/avatar", response_class=HTMLResponse)
def get_avatar_page(
    request: Request,
    event_id: Optional[int] = None,
    db: Session = Depends(get_db)
):
    """Trang giao dien ghep frame avatar cho VDVs."""
    configs = get_config_dict(db)
    
    # Xác định đường dẫn khung viền avatar toàn cục
    global_frame = configs.get("global_avatar_frame")
    avatar_frame_url = "/static/uploads/frame.png"
    
    if global_frame:
        clean_path = global_frame.lstrip("/")
        if os.path.exists(clean_path):
            avatar_frame_url = global_frame
            
    # Thêm timestamp để tránh cache ảnh cũ của trình duyệt
    avatar_frame_url = f"{avatar_frame_url}?t={int(time.time())}"
    
    # Lấy đường dẫn khung viền raw chưa đục lỗ
    global_frame_raw = configs.get("global_avatar_frame_raw")
    avatar_frame_raw_url = "/static/uploads/frame_raw.png"
    
    if global_frame_raw:
        clean_path_raw = global_frame_raw.lstrip("/")
        if os.path.exists(clean_path_raw):
            avatar_frame_raw_url = global_frame_raw
    else:
        # Fallback dùng global_frame đã đục lỗ nếu không có file raw
        avatar_frame_raw_url = global_frame if global_frame else "/static/uploads/frame.png"
        
    avatar_frame_raw_url = f"{avatar_frame_raw_url}?t={int(time.time())}"
            
    # Lấy toàn bộ VĐV đang hoạt động (avatar là duy nhất cho mỗi người, không phụ thuộc giải đấu)
    all_athletes = db.query(Athlete).filter(
        Athlete.is_active == True
    ).order_by(Athlete.full_name).all()
    
    return templates.TemplateResponse(
        request=request,
        name="avatar.html",
        context={
            "request": request,
            "configs": configs,
            "all_athletes": all_athletes,
            "avatar_frame_url": avatar_frame_url,
            "avatar_frame_raw_url": avatar_frame_raw_url
        }
    )

@app.post("/api/avatar/sync-profile")
async def sync_profile_avatar(
    request: Request,
    db: Session = Depends(get_db)
):
    """API luu tru avatar da ghep va dong bo vao CSDL cho VDV."""
    try:
        data = await request.json()
        athlete_id = data.get("athlete_id")
        image_data = data.get("image_data")
        
        if not athlete_id or not image_data:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Thieu du lieu athlete_id hoac image_data"})
            
        athlete = db.query(Athlete).filter(Athlete.id == athlete_id).first()
        if not athlete:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Khong tim thay van dong vien"})
        if not athlete_action_allowed(request, db, athlete.id):
            return JSONResponse(status_code=403, content={"status": "error", "message": "Bạn không có quyền cập nhật ảnh của VĐV này. Vui lòng xác minh Strava."})
        
        # Xu ly chuoi Base64 gui tu Canvas
        if "," in image_data:
            header, base64_str = image_data.split(",", 1)
        else:
            base64_str = image_data
            
        import base64
        image_bytes = base64.b64decode(base64_str, validate=True)
        if len(image_bytes) > 10 * 1024 * 1024:
            return JSONResponse(status_code=413, content={"status": "error", "message": "Ảnh vượt quá giới hạn 10 MB."})
        
        import time
        # Luu file anh thuc te kem timestamp de tranh cache trinh duyet
        os.makedirs("static/uploads/avatars", exist_ok=True)
        
        # Xoa file anh cu neu co de don dep bo nho
        if athlete.avatar_url:
            old_path = athlete.avatar_url.lstrip("/")
            if os.path.exists(old_path) and "default" not in old_path:
                try:
                    os.remove(old_path)
                except Exception:
                    pass
        
        timestamp = int(time.time())
        file_name = f"athlete_{athlete_id}_{timestamp}.png"
        file_path = os.path.join("static/uploads/avatars", file_name)
        with open(file_path, "wb") as f:
            f.write(image_bytes)
            
        # Cap nhat duong dan avatar vao DB
        avatar_url = f"/static/uploads/avatars/{file_name}"
        athlete.avatar_url = avatar_url
        db.commit()
        
        return {"status": "success", "message": "Cap nhat anh dai dien thanh cong", "avatar_url": avatar_url}
    except Exception as e:
        db.rollback()
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"status": "error", "message": f"Loi he thong: {str(e)}"})

@app.post("/api/avatar/upload-direct")
async def upload_direct_avatar(
    request: Request,
    athlete_id: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """API cho phep VDV tai anh dai dien tho len truc tiep tu thiet bi (khong qua trang ghep frame)."""
    try:
        athlete = db.query(Athlete).filter(Athlete.id == athlete_id).first()
        if not athlete:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Khong tim thay van dong vien"})
        if not athlete_action_allowed(request, db, athlete.id):
            return JSONResponse(status_code=403, content={"status": "error", "message": "Bạn không có quyền cập nhật ảnh của VĐV này. Vui lòng xác minh Strava."})
            
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in [".png", ".jpg", ".jpeg", ".webp"]:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Dinh dang anh khong hop le (ho tro PNG, JPG, WEBP)"})
            
        content = await file.read()
        if len(content) > 10 * 1024 * 1024:
            return JSONResponse(status_code=413, content={"status": "error", "message": "Ảnh vượt quá giới hạn 10 MB."})
        
        os.makedirs("static/uploads/avatars", exist_ok=True)
        
        # Xoa file anh cu neu co
        if athlete.avatar_url:
            old_path = athlete.avatar_url.lstrip("/")
            if os.path.exists(old_path) and "default" not in old_path:
                try:
                    os.remove(old_path)
                except Exception:
                    pass
                    
        timestamp = int(time.time())
        file_name = f"athlete_direct_{athlete_id}_{timestamp}{ext}"
        file_path = os.path.join("static/uploads/avatars", file_name)
        with open(file_path, "wb") as f:
            f.write(content)
            
        avatar_url = f"/static/uploads/avatars/{file_name}"
        athlete.avatar_url = avatar_url
        db.commit()
        
        return {"status": "success", "message": "Cap nhat anh dai dien truc tiep thanh cong", "avatar_url": avatar_url}
    except Exception as e:
        db.rollback()
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"status": "error", "message": f"Loi he thong: {str(e)}"})

@app.post("/api/avatar/remove-bg")
async def api_remove_background(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """API nhan file anh chan dung, tu dong xoa nen bang rembg va tra ve file PNG trong suot."""
    if not get_admin_session(request, db) and get_athlete_session(request, db) is None:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Vui lòng xác minh VĐV trước khi dùng chức năng xóa nền."})
    if not _rate_limit(request, "remove_bg", limit=10, window_seconds=600):
        return JSONResponse(status_code=429, content={"status": "error", "message": "Bạn thao tác quá nhanh. Vui lòng thử lại sau."})
    try:
        content = await file.read()
        if len(content) > 15 * 1024 * 1024:
            return JSONResponse(status_code=413, content={"status": "error", "message": "Ảnh vượt quá giới hạn 15 MB."})

        # Kiểm tra đúng là ảnh và chặn ảnh có số pixel quá lớn trước khi chạy model CPU.
        import io
        from PIL import Image
        try:
            with Image.open(io.BytesIO(content)) as probe:
                width, height = probe.size
                if width <= 0 or height <= 0 or width * height > 30_000_000:
                    return JSONResponse(status_code=413, content={"status": "error", "message": "Kích thước ảnh quá lớn."})
                probe.verify()
        except Exception:
            return JSONResponse(status_code=400, content={"status": "error", "message": "File tải lên không phải ảnh hợp lệ."})
        
        # Su dung rembg de xoa nen
        from rembg import remove
        from fastapi.responses import StreamingResponse
        
        # Thuc hien xoa nen
        output_bytes = remove(content)
        
        # Tra ve file PNG trong suot cho client
        return StreamingResponse(io.BytesIO(output_bytes), media_type="image/png")
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"status": "error", "message": f"Loi xoa nen: {str(e)}"})

@app.post("/admin/upload-frame")
def upload_custom_frame(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """API cho phep admin tai len khung vien ky niem moi va tu dong duc lo."""
    # Kiem tra quyen Admin
    admin_user = get_admin_session(request, db)
    if not admin_user:
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_303_SEE_OTHER)
        
    try:
        contents = file.file.read()
        from io import BytesIO
        from PIL import Image
        
        img = Image.open(BytesIO(contents))
        
        # Duc lo tron o giua voi scale = 0.72
        processed_img = duc_lo_frame_neu_duc(img, scale=0.72)
        
        os.makedirs("static/uploads", exist_ok=True)
        path_frame = "static/uploads/frame.png"
        processed_img.save(path_frame, "PNG")
        
        return RedirectResponse(url="/admin?msg=frame_updated", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return HTMLResponse(content=f"<h3>Loi khi xu ly file anh: {str(e)}</h3>", status_code=500)

@app.get("/register", response_class=HTMLResponse)
def register_page(
    request: Request,
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Trang đăng ký tham gia cho vận động viên."""
    db_depts = db.query(Athlete.department).filter(Athlete.department != None, Athlete.department != '').distinct().order_by(Athlete.department).all()
    departments = [r[0] for r in db_depts] if db_depts else [
        "BAN GIÁM ĐỐC", "PHÒNG HÀNH CHÍNH NHÂN SỰ", "PHÒNG KỸ THUẬT", 
        "PHÒNG KINH DOANH", "PHÒNG TÀI CHÍNH KẾ TOÁN", "PHÒNG KHAI THÁC", "PHÒNG VẬN HÀNH"
    ]
    active_competitions = db.query(CompetitionEvent).filter(CompetitionEvent.is_active == True).order_by(CompetitionEvent.id).all()
    
    # Parse event_id safely to avoid 422 errors for empty queries like event_id=
    parsed_event_id = None
    if event_id is not None and str(event_id).strip():
        try:
            parsed_event_id = int(str(event_id).strip())
        except ValueError:
            pass

    selected_event_id = parsed_event_id
    if not selected_event_id and active_competitions:
        new_active = [c for c in active_competitions if c.id != 1]
        if new_active:
            selected_event_id = sorted(new_active, key=lambda x: x.id, reverse=True)[0].id
        else:
            selected_event_id = active_competitions[0].id
        
    # Lấy danh sách tên Strava từ các hoạt động chưa liên kết với bất kỳ VĐV nào để làm gợi ý đăng ký
    unlinked_names = db.query(Activity.athlete_name_raw)\
        .filter(Activity.athlete_id == None)\
        .group_by(Activity.athlete_name_raw).all()
    # Loại bỏ các tên thô đã trùng với bất kỳ tên Strava nào (kể cả tên phụ) của các VĐV đã đăng ký
    registered_names = set()
    athletes = db.query(Athlete).all()
    for a in athletes:
        if a.strava_name:
            for part in a.strava_name.split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    registered_names.add(cleaned)
    unlinked_athletes = [name[0] for name in unlinked_names if name[0] and name[0].strip().lower() not in registered_names]

    return templates.TemplateResponse(
        request=request,
        name="register.html",
        context={
            "configs": get_config_dict(db),
            "departments": departments,
            "active_competitions": active_competitions,
            "selected_event_id": selected_event_id,
            "unlinked_athletes": unlinked_athletes,
            "success": None,
            "error": None,
            "already_exists": False
        }
    )

@app.post("/register", response_class=HTMLResponse)
def register_athlete(
    request: Request,
    full_name: str = Form(...),
    gender: str = Form(...),
    department: str = Form(...),
    weight: float = Form(...),
    strava_name: str = Form(...),
    event_id: int = Form(...),
    is_update: str = Form("false"),
    db: Session = Depends(get_db)
):
    if not _rate_limit(request, "athlete_register", limit=10, window_seconds=600):
        raise HTTPException(status_code=429, detail="Quá nhiều yêu cầu đăng ký. Vui lòng thử lại sau.")
    db_depts = db.query(Athlete.department).filter(Athlete.department != None, Athlete.department != '').distinct().order_by(Athlete.department).all()
    departments = [r[0] for r in db_depts] if db_depts else [
        "BAN GIÁM ĐỐC", "PHÒNG HÀNH CHÍNH NHÂN SỰ", "PHÒNG KỸ THUẬT", 
        "PHÒNG KINH DOANH", "PHÒNG TÀI CHÍNH KẾ TOÁN", "PHÒNG KHAI THÁC", "PHÒNG VẬN HÀNH"
    ]
    active_competitions = db.query(CompetitionEvent).filter(CompetitionEvent.is_active == True).order_by(CompetitionEvent.id).all()
    configs = get_config_dict(db)
    full_name = full_name.strip()
    strava_name = strava_name.strip()
    
    # Kiểm tra ràng buộc giải đấu nội bộ (SSO's HC) chỉ dành cho người thuộc khối SSO
    chosen_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == event_id).first()
    if not chosen_event or not chosen_event.is_active:
        return templates.TemplateResponse(
            request=request,
            name="register.html",
            context={
                "configs": configs, "departments": departments,
                "active_competitions": active_competitions, "selected_event_id": event_id,
                "unlinked_athletes": [], "success": None,
                "error": "Giải đấu không khả dụng hoặc đã kết thúc.", "already_exists": False
            },
            status_code=400,
        )
    is_sso_hc = chosen_event and ("SSO'S HC" in chosen_event.title.upper() or "SSO’S HC" in chosen_event.title.upper())
    if is_sso_hc:
        if not department.strip().upper().startswith("SSO"):
            unlinked_names = db.query(Activity.athlete_name_raw)\
                .filter(Activity.athlete_id == None)\
                .group_by(Activity.athlete_name_raw).all()
            registered_names = set()
            for a in db.query(Athlete).all():
                if a.strava_name:
                    for part in a.strava_name.split(","):
                        cleaned = part.strip().lower()
                        if cleaned:
                            registered_names.add(cleaned)
            unlinked_athletes = [name[0] for name in unlinked_names if name[0] and name[0].strip().lower() not in registered_names]
            
            return templates.TemplateResponse(
                request=request,
                name="register.html",
                context={
                    "configs": configs,
                    "departments": departments,
                    "active_competitions": active_competitions,
                    "selected_event_id": event_id,
                    "unlinked_athletes": unlinked_athletes,
                    "success": None,
                    "error": "Giải đấu SSO's HC là giải đấu nội bộ, chỉ dành riêng cho nhân viên thuộc khối SSO. Vui lòng chọn đúng giải đấu của bạn.",
                    "already_exists": False,
                    "needs_strava_auth": False,
                    "auth_url": "",
                    "form_data": {
                        "full_name": full_name,
                        "gender": gender,
                        "weight": weight,
                        "department": department,
                        "strava_name": strava_name,
                        "event_id": event_id
                    }
                }
            )
    
    # Lấy danh sách tên Strava chưa liên kết để hiển thị gợi ý khi xảy ra lỗi/cập nhật
    unlinked_names = db.query(Activity.athlete_name_raw)\
        .filter(Activity.athlete_id == None)\
        .group_by(Activity.athlete_name_raw).all()
    # Loại bỏ các tên thô đã trùng với bất kỳ tên Strava nào (kể cả tên phụ) của các VĐV đã đăng ký
    registered_names = set()
    athletes = db.query(Athlete).all()
    for a in athletes:
        if a.strava_name:
            for part in a.strava_name.split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    registered_names.add(cleaned)
    unlinked_athletes = [name[0] for name in unlinked_names if name[0] and name[0].strip().lower() not in registered_names]

    # Kiểm tra xem tên Strava hoặc Họ tên đã được đăng ký chưa
    new_names = [n.strip().lower() for n in strava_name.split(",") if n.strip()]
    exists = None
    
    # 1. Kiểm tra trùng lặp theo Họ và tên đã chuẩn hóa
    new_clean_fullname = clean_name(full_name)
    for a in athletes:
        if clean_name(a.full_name) == new_clean_fullname:
            exists = a
            break
            
    # 2. Nếu chưa trùng họ tên, kiểm tra trùng lặp theo Strava Name
    if not exists:
        for a in athletes:
            if a.strava_name:
                existing_names = [n.strip().lower() for n in a.strava_name.split(",") if n.strip()]
                if set(new_names) & set(existing_names):
                    exists = a
                    break
                    
    if exists:
        if is_update == "true":
            if not athlete_action_allowed(request, db, exists.id):
                import urllib.parse
                msg = urllib.parse.quote("Hồ sơ này đã tồn tại. Vui lòng xác minh bằng Strava trước khi cập nhật thông tin.")
                return RedirectResponse(f"/connect-existing?error={msg}", status_code=303)
            try:
                # Chỉ chủ sở hữu đã xác minh hoặc Admin mới được cập nhật hồ sơ hiện có.
                exists.full_name = full_name.strip()
                exists.department = department.strip()
                exists.weight = weight
                if strava_name and strava_name.strip() and not exists.strava_athlete_id:
                    # Chỉ cho phép tên khai báo trước lần xác minh đầu tiên. Sau khi đã có
                    # Strava Athlete ID, display name phải lấy từ OAuth/API, không từ form.
                    exists.strava_name = strava_name.strip()
                db.commit()
                
                # Cập nhật và tính toán lại lượng calo (KCAL) của các hoạt động cũ dựa theo cân nặng mới
                acts = db.query(Activity).filter(Activity.athlete_id == exists.id).all()
                for act in acts:
                    dist_raw = act.distance_km_raw if act.distance_km_raw is not None else act.distance_km
                    speed_kmh = 0.0
                    if act.moving_time_min > 0:
                        speed_kmh = dist_raw / (act.moving_time_min / 60.0)
                    actual_time_min = act.elapsed_time_min if act.moving_time_min < 1.0 else act.moving_time_min
                    
                    from backend.calculations import get_mets_value, calculate_kcal
                    mets_val = get_mets_value(act.sport_type, speed_kmh, db, dist_raw, act.elevation_gain_m, event_id=act.event_id)
                    act.mets_value = mets_val
                    mult = get_multiplier_for_date(act.activity_date, act.event_id, db)
                    kcal_raw = calculate_kcal(mets_val, weight, actual_time_min, act.elevation_gain_m, act.sport_type)
                    act.kcal_burned_raw = kcal_raw
                    act.kcal_burned = round(kcal_raw * mult)
                    act.multiplier = mult
                    act.distance_km_raw = dist_raw
                    act.distance_km = round(dist_raw * mult, 2)
                db.commit()
                
                # ĐĂNG KÝ GIẢI ĐẤU NẾU CHƯA CÓ
                reg_exists = db.query(CompetitionRegistration).filter(
                    CompetitionRegistration.athlete_id == exists.id,
                    CompetitionRegistration.event_id == event_id
                ).first()
                if not reg_exists:
                    new_reg = CompetitionRegistration(athlete_id=exists.id, event_id=event_id)
                    db.add(new_reg)
                    db.commit()
                    print(f"Main.py: Registered existing Athlete {exists.full_name} for event {event_id} during update.")
                
                # Không tự gán activity chỉ theo tên nhập tay. Activity cũ chỉ được gán
                # sau OAuth xác minh danh tính, hoặc qua công cụ Admin.
                configs = get_config_dict(db)
                needs_auth = not exists.strava_refresh_token
                auth_url = ""
                if needs_auth:
                    return RedirectResponse(f"/connect-existing/start/{exists.id}", status_code=303)

                return templates.TemplateResponse(
                    request=request,
                    name="register.html",
                    context={
                        "configs": configs,
                        "departments": departments,
                        "active_competitions": active_competitions,
                        "selected_event_id": event_id,
                        "unlinked_athletes": unlinked_athletes,
                        "success": f"Đã cập nhật thông tin và đăng ký giải chạy thành công cho VĐV {exists.full_name}!",
                        "error": None,
                        "already_exists": False,
                        "needs_strava_auth": False,
                        "auth_url": "",
                        "athlete_id": exists.id,
                        "athlete_name": exists.full_name
                    }
                )
            except Exception as e:
                db.rollback()
                return templates.TemplateResponse(
                    request=request,
                    name="register.html",
                    context={
                        "configs": get_config_dict(db),
                        "departments": departments,
                        "active_competitions": active_competitions,
                        "selected_event_id": event_id,
                        "unlinked_athletes": unlinked_athletes,
                        "success": None,
                        "error": f"Lỗi hệ thống khi cập nhật: {str(e)}",
                        "already_exists": False
                    }
                )
        else:
            # Báo cho người dùng biết thông tin cũ và hỏi xem họ có muốn cập nhật không
            return templates.TemplateResponse(
                request=request,
                name="register.html",
                context={
                    "configs": get_config_dict(db),
                    "departments": departments,
                    "active_competitions": active_competitions,
                    "selected_event_id": event_id,
                    "unlinked_athletes": unlinked_athletes,
                    "success": None,
                    "error": f"Tên hiển thị Strava '{strava_name}' đã được đăng ký trong hệ thống.",
                    "already_exists": True,
                    "existing_athlete": exists,
                    "form_data": {
                        "full_name": full_name,
                        "gender": gender,
                        "department": department,
                        "weight": weight,
                        "strava_name": strava_name,
                        "event_id": event_id
                    }
                }
            )

    try:
        new_athlete = Athlete(
            full_name=full_name.strip(),
            gender=gender.strip(),
            department=department.strip(),
            weight=weight,
            strava_name=strava_name.strip(),
            is_active=True
        )
        db.add(new_athlete)
        db.commit()
        db.refresh(new_athlete)
        
        # ĐĂNG KÝ GIẢI ĐẤU CHO VĐV MỚI
        new_reg = CompetitionRegistration(athlete_id=new_athlete.id, event_id=event_id)
        db.add(new_reg)
        db.commit()
        print(f"Main.py: Registered new Athlete {new_athlete.full_name} for event {event_id}.")
        
        # Không tự nhận activity chỉ dựa trên tên trước khi xác minh Strava.
        # Việc gán activity cũ được thực hiện sau khi OAuth xác minh đúng danh tính.
        
        # Chưa cấp phiên sở hữu ở bước này: hồ sơ chỉ được coi là đã xác minh
        # sau callback OAuth Strava thành công.
        return RedirectResponse(f"/connect-existing/start/{new_athlete.id}", status_code=303)
    except Exception as e:
        db.rollback()
        return templates.TemplateResponse(
            request=request,
            name="register.html",
            context={
                "configs": get_config_dict(db),
                "departments": departments,
                "active_competitions": active_competitions,
                "selected_event_id": event_id,
                "unlinked_athletes": unlinked_athletes,
                "success": None,
                "error": f"Lỗi hệ thống: {str(e)}",
                "already_exists": False
            }
        )

@app.get("/profile/{athlete_id}", response_class=HTMLResponse)
def profile_page(
    request: Request,
    athlete_id: int,
    event_id: Optional[str] = None,
    page: int = 1,
    db: Session = Depends(get_db)
):
    """Trang thống kê chi tiết cá nhân vận động viên."""
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id, Athlete.is_active == True).first()
    if not athlete:
        raise HTTPException(status_code=404, detail="Không tìm thấy Vận động viên.")

    # Lấy danh sách các giải đấu VĐV đã đăng ký
    registered_events = db.query(CompetitionEvent).join(
        CompetitionRegistration,
        CompetitionEvent.id == CompetitionRegistration.event_id
    ).filter(CompetitionRegistration.athlete_id == athlete.id).all()
    
    # Sắp xếp danh sách giải đấu theo ID giảm dần để hiển thị tab mới nhất trước
    registered_events = sorted(registered_events, key=lambda x: x.id, reverse=True)
    
    # Parse event_id safely to avoid 422 errors for empty queries like event_id=
    parsed_event_id = None
    if event_id is not None and str(event_id).strip():
        try:
            parsed_event_id = int(str(event_id).strip())
        except ValueError:
            pass

    # Xác định giải đấu được chọn xem chi tiết
    selected_event = None
    if parsed_event_id:
        is_reg = db.query(CompetitionRegistration).filter(
            CompetitionRegistration.athlete_id == athlete.id,
            CompetitionRegistration.event_id == parsed_event_id
        ).first()
        if is_reg:
            selected_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == parsed_event_id).first()
            
    if not selected_event and registered_events:
        # Ưu tiên chọn:
        # 1. Các giải đang hoạt động (is_active == True) và ID != 1 (mới), sắp xếp theo ID giảm dần
        # 2. Giải đang hoạt động ID = 1
        # 3. Các giải đã đóng, sắp xếp theo ID giảm dần
        active_new = [e for e in registered_events if e.is_active and e.id != 1]
        active_default = [e for e in registered_events if e.is_active and e.id == 1]
        closed_events = [e for e in registered_events if not e.is_active]
        
        if active_new:
            selected_event = sorted(active_new, key=lambda x: x.id, reverse=True)[0]
        elif active_default:
            selected_event = active_default[0]
        elif closed_events:
            selected_event = sorted(closed_events, key=lambda x: x.id, reverse=True)[0]
        else:
            selected_event = registered_events[0]
            
    if not selected_event:
        # Fallback nếu chưa đăng ký giải nào, lấy giải đang hoạt động mới nhất giống trang chủ
        active_competitions = db.query(CompetitionEvent).filter(CompetitionEvent.is_active == True).all()
        if active_competitions:
            new_active = [c for c in active_competitions if c.id != 1]
            if new_active:
                selected_event = sorted(new_active, key=lambda x: x.id, reverse=True)[0]
            else:
                selected_event = active_competitions[0]
                
    selected_event_id = selected_event.id if selected_event else None

    # Lấy các giải đấu đang mở mà VĐV chưa đăng ký
    registered_ids = [re.id for re in registered_events]
    unregistered_events = db.query(CompetitionEvent).filter(
        CompetitionEvent.is_active == True,
        ~CompetitionEvent.id.in_(registered_ids) if registered_ids else True
    ).order_by(CompetitionEvent.id).all()

    # 1. Lấy danh sách hoạt động thuộc giải đấu được chọn
    activities_query = db.query(Activity).filter(Activity.athlete_id == athlete.id)
    if selected_event_id:
        activities_query = activities_query.filter(Activity.event_id == selected_event_id)
        if selected_event:
            allowed_sports = [s.strip() for s in (selected_event.ranking_sports or "All").split(",") if s.strip()]
            if "All" not in allowed_sports:
                activities_query = activities_query.filter(Activity.sport_type.in_(allowed_sports))
        
    all_activities = activities_query.order_by(Activity.activity_date.desc()).all()
    valid_activities = [a for a in all_activities if not bool(a.is_suspicious)]
    
    # Phân trang nhật ký hoạt động hiển thị (15 hoạt động trên trang)
    per_page = 15
    total_activities_count = len(all_activities)
    total_pages = (total_activities_count + per_page - 1) // per_page
    
    page = max(1, page)
    start_idx = (page - 1) * per_page
    end_idx = start_idx + per_page
    paginated_activities = all_activities[start_idx:end_idx]
    
    # 2. Tính toán các KPI
    total_kcal = sum(a.kcal_burned for a in valid_activities)
    total_dist = sum(a.distance_km for a in valid_activities)
    total_time = sum(a.moving_time_min for a in valid_activities)
    
    # Tính số ngày hoạt động liên tục tối đa (streak)
    dates = sorted(list(set(a.activity_date for a in valid_activities)))
    max_streak = 0
    current_streak = 0
    if dates:
        max_streak = 1
        current_streak = 1
        for i in range(1, len(dates)):
            d1 = datetime.strptime(dates[i-1], "%Y-%m-%d")
            d2 = datetime.strptime(dates[i], "%Y-%m-%d")
            if d2 - d1 == timedelta(days=1):
                current_streak += 1
            else:
                current_streak = 1
            max_streak = max(max_streak, current_streak)

    # 3. Trực quan hóa tiến độ giải thưởng
    is_distance = selected_event and getattr(selected_event, "ranking_metric", "kcal") == "distance"
    metric_value = total_dist if is_distance else total_kcal
    metric_unit = "KM" if is_distance else "KCAL"
    
    hide_rewards = False
    if selected_event_id and athlete.department:
        is_hidden = db.query(HiddenRewardConfig).filter(
            HiddenRewardConfig.event_id == selected_event_id,
            HiddenRewardConfig.department == athlete.department
        ).first()
        if is_hidden:
            hide_rewards = True
            
    award_info = get_award_info(athlete.gender, metric_value, db, event_id=selected_event_id)
    
    progress_percent = 100
    if award_info["next_threshold"] > 0:
        progress_percent = min(int((metric_value / award_info["next_threshold"]) * 100), 100)

    # 4. Tạo dữ liệu cho biểu đồ
    # Biểu đồ xu hướng (KCAL hoặc KM) theo ngày
    daily_stats = {}
    for a in reversed(valid_activities):
        val = a.distance_km if is_distance else a.kcal_burned
        daily_stats[a.activity_date] = daily_stats.get(a.activity_date, 0) + val
    
    # Biểu đồ tròn tỷ lệ môn thể thao (quãng đường)
    sport_stats = {}
    for a in valid_activities:
        sport_stats[a.sport_type] = sport_stats.get(a.sport_type, 0) + round(a.distance_km, 1)

    chart_dates = list(daily_stats.keys())
    chart_kcal = list(daily_stats.values())
    chart_sports = list(sport_stats.keys())
    chart_sport_dists = list(sport_stats.values())

    # 5. Tính toán các huy hiệu đạt được
    from backend.calculations import get_athlete_badges
    badges = get_athlete_badges(
        athlete=athlete,
        valid_activities=valid_activities,
        max_streak=max_streak,
        total_kcal=total_kcal,
        total_time_hours=total_time / 60.0,
        db=db,
        event_id=selected_event_id
    )

    # Kiểm tra quyền Admin
    is_admin = get_admin_session(request, db) is not None

    # Logic so khớp tên để phát hiện liên kết nhầm tài khoản Strava
    is_mismatched_name = False
    if athlete.strava_refresh_token and athlete.strava_name and athlete.full_name:
        import unicodedata
        import re
        
        def remove_accents(input_str):
            nfkd_form = unicodedata.normalize('NFKD', input_str)
            only_ascii = nfkd_form.encode('ASCII', 'ignore')
            return only_ascii.decode("utf-8")
            
        def get_clean_words(name):
            cleaned = remove_accents(name.strip().lower())
            words = re.findall(r'\b\w+\b', cleaned)
            return [w for w in words if len(w) > 1]
        
        def get_clean_string(name):
            """Chuỗi khử dấu liền mạch để kiểm tra substring"""
            return remove_accents(name.strip().lower()).replace(" ", "")
            
        words_full = get_clean_words(athlete.full_name)
        strava_parts = athlete.strava_name.split(",")
        mismatch_flag = True
        
        for part in strava_parts:
            words_strava = get_clean_words(part)
            # Cách 1: Trùng khớp ít nhất 1 từ chính xác (ví dụ: "Tuấn", "Anh", "Lê")
            intersection = set(words_full) & set(words_strava)
            if len(intersection) > 0:
                mismatch_flag = False
                break
            
            # Cách 2: Tên Strava là nickname viết liền (VD: "MinhntTV")
            # Kiểm tra xem tên Strava có CHỨA bất kỳ từ quan trọng nào của tên đăng ký không
            # Chỉ kiểm tra các từ >= 3 ký tự để tránh false positive với từ ngắn (an, ha, le...)
            strava_clean = get_clean_string(part)
            for word in words_full:
                if len(word) >= 3 and word in strava_clean:
                    mismatch_flag = False
                    break
            if not mismatch_flag:
                break
                
        is_mismatched_name = mismatch_flag

    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "is_mismatched_name": is_mismatched_name,
            "athlete": athlete,
            "activities": paginated_activities,
            "current_page": page,
            "total_pages": total_pages,
            "total_activities_count": total_activities_count,
            "total_kcal": total_kcal,
            "total_dist": round(total_dist, 1),
            "total_time": round(total_time / 60.0, 1), # Sang giờ
            "max_streak": max_streak,
            "award_info": award_info,
            "progress_percent": progress_percent,
            "chart_dates": chart_dates,
            "chart_kcal": chart_kcal,
            "chart_sports": chart_sports,
            "chart_sport_dists": chart_sport_dists,
            "badges": badges,
            "is_admin": is_admin,
            "registered_events": registered_events,
            "unregistered_events": unregistered_events,
            "selected_event": selected_event,
            "selected_event_id": selected_event_id,
            "metric_value": metric_value,
            "metric_unit": metric_unit,
            "hide_rewards": hide_rewards
        }
    )

@app.post("/profile/{athlete_id}/register-event")
def register_event_for_athlete(
    athlete_id: int,
    request: Request,
    event_id: int = Form(...),
    db: Session = Depends(get_db)
):
    """Đăng ký tham gia một giải đấu cho vận động viên."""
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id, Athlete.is_active == True).first()
    if not athlete:
        raise HTTPException(status_code=404, detail="Không tìm thấy Vận động viên.")
    if not athlete_action_allowed(request, db, athlete.id):
        raise HTTPException(status_code=403, detail="Bạn không có quyền đăng ký giải đấu cho VĐV này. Vui lòng xác minh Strava.")
        
    event = db.query(CompetitionEvent).filter(CompetitionEvent.id == event_id, CompetitionEvent.is_active == True).first()
    if not event:
        raise HTTPException(status_code=404, detail="Giải đấu không khả dụng hoặc đã kết thúc.")
        
    # Kiểm tra xem đã đăng ký chưa
    exists = db.query(CompetitionRegistration).filter(
        CompetitionRegistration.athlete_id == athlete.id,
        CompetitionRegistration.event_id == event_id
    ).first()
    
    if not exists:
        try:
            reg = CompetitionRegistration(athlete_id=athlete.id, event_id=event_id)
            db.add(reg)
            db.commit()
            print(f"Main.py: Registered Athlete {athlete.full_name} for event '{event.title}'.")
        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"Lỗi khi lưu đăng ký: {str(e)}")
            
    return RedirectResponse(url=f"/profile/{athlete_id}?event_id={event_id}", status_code=status.HTTP_303_SEE_OTHER)

@app.post("/profile/{athlete_id}/unlink")
def athlete_self_unlink(
    athlete_id: int,
    request: Request,
    db: Session = Depends(get_db)
):
    """VĐV tự hủy liên kết Strava cá nhân do nhầm lẫn trên giao diện."""
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id, Athlete.is_active == True).first()
    if not athlete:
        raise HTTPException(status_code=404, detail="Không tìm thấy Vận động viên.")
    if not athlete_action_allowed(request, db, athlete.id):
        raise HTTPException(status_code=403, detail="Bạn không có quyền hủy liên kết của VĐV này. Vui lòng xác minh Strava.")
        
    try:
        # Hủy liên kết, xóa đúng toàn bộ trường OAuth/Strava của Athlete.
        athlete.strava_athlete_id = None
        athlete.strava_access_token = None
        athlete.strava_refresh_token = None
        athlete.strava_expires_at = None
        
        # Giữ nguyên lịch sử hoạt động khi hủy liên kết. Hủy OAuth không được phép
        # làm mất dữ liệu thành tích; Admin có công cụ riêng để xử lý activity sai.
        db.commit()
        print(f"Profile: Athlete {athlete.full_name} (ID {athlete.id}) has unlinked their Strava account due to name mismatch.")
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Lỗi khi hủy liên kết: {str(e)}")
        
    return RedirectResponse(url=f"/profile/{athlete_id}", status_code=status.HTTP_303_SEE_OTHER)

def _load_archived_event_slide_context(event: ArchivedEvent, db: Optional[Session] = None) -> dict:
    """Load structured slide snapshot for an ArchivedEvent, falling back cleanly for legacy records."""
    images = []
    if event.gallery_images and event.gallery_images.strip():
        images = [img.strip() for img in event.gallery_images.split(",") if img.strip()]

    embed_url = normalize_youtube_embed_url(event.video_url)

    slide_data = None
    if getattr(event, "snapshot_json", None):
        try:
            parsed = json.loads(event.snapshot_json)
            if isinstance(parsed, dict):
                slide_data = parsed
        except (ValueError, TypeError):
            slide_data = None

    if slide_data is None:
        slide_data = parse_legacy_summary_text(
            title=event.title or "Sự kiện lịch sử",
            summary_text=event.summary_text or "",
            period_label=getattr(event, "period_label", None),
            period_start=getattr(event, "period_start", None),
            period_end=getattr(event, "period_end", None),
        )
        if db is not None:
            slide_data = enrich_legacy_slide_data_from_db(db, event, slide_data)

    return {
        "event": event,
        "images": images,
        "embed_url": embed_url,
        "slide_data": slide_data,
    }


@app.get("/event/{event_id}", response_class=HTMLResponse)
def event_detail_page(request: Request, event_id: int, db: Session = Depends(get_db)):
    """Trang chi tiết sự kiện lịch sử (giải chạy cũ)."""
    from backend.database import ArchivedEvent
    event = db.query(ArchivedEvent).filter(ArchivedEvent.id == event_id).first()
    if not event:
        raise HTTPException(status_code=404, detail="Không tìm thấy sự kiện.")

    configs = get_config_dict(db)
    ctx = _load_archived_event_slide_context(event, db=db)

    return templates.TemplateResponse(
        request=request,
        name="event_detail.html",
        context={
            "configs": configs,
            "event": event,
            "images": ctx["images"],
            "embed_url": ctx["embed_url"],
        }
    )


@app.get("/event/{event_id}/slides", response_class=HTMLResponse)
def event_slides_page(request: Request, event_id: int, db: Session = Depends(get_db)):
    """Trang trình chiếu Slide tổng kết toàn màn hình kiểu BallotVision."""
    from backend.database import ArchivedEvent
    event = db.query(ArchivedEvent).filter(ArchivedEvent.id == event_id).first()
    if not event:
        raise HTTPException(status_code=404, detail="Không tìm thấy sự kiện.")

    configs = get_config_dict(db)
    ctx = _load_archived_event_slide_context(event, db=db)

    return templates.TemplateResponse(
        request=request,
        name="event_slides.html",
        context={
            "configs": configs,
            "event": event,
            "images": ctx["images"],
            "embed_url": ctx["embed_url"],
            "slide_data": ctx["slide_data"],
        }
    )


@app.get("/api/event/{event_id}/slides-data")
def api_event_slides_data(event_id: int, db: Session = Depends(get_db)):
    """API JSON trả về dữ liệu trình chiếu slide của sự kiện lịch sử."""
    from backend.database import ArchivedEvent
    event = db.query(ArchivedEvent).filter(ArchivedEvent.id == event_id).first()
    if not event:
        return JSONResponse(status_code=404, content={"status": "error", "error": "Không tìm thấy sự kiện."})

    ctx = _load_archived_event_slide_context(event, db=db)
    return JSONResponse(content={
        "status": "success",
        "event": {
            "id": event.id,
            "title": event.title,
            "banner_image": event.banner_image,
            "video_url": event.video_url,
            "period_type": getattr(event, "period_type", None),
            "period_label": getattr(event, "period_label", None),
            "period_start": getattr(event, "period_start", None),
            "period_end": getattr(event, "period_end", None),
        },
        "images": ctx["images"],
        "embed_url": ctx["embed_url"],
        "slide_data": ctx["slide_data"],
    })


@app.post("/api/event/{event_id}/slides/compose-studio")
def api_event_slides_compose_studio(request: Request, event_id: int, db: Session = Depends(get_db)):
    """Đẩy snapshot tổng kết thật của sự kiện sang Slide Studio (image_to_text slide-compose.v1)."""
    from backend.database import ArchivedEvent
    from backend.slide_studio_client import SlideStudioClientError, compose_event_on_slide_studio

    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(
            status_code=401,
            content={
                "status": "error",
                "code": "ADMIN_LOGIN_REQUIRED",
                "message": "Cần đăng nhập Quản trị viên để xuất sang Slide Studio.",
            },
        )
    event = db.query(ArchivedEvent).filter(ArchivedEvent.id == event_id).first()
    if not event:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "code": "NOT_FOUND", "message": "Không tìm thấy sự kiện."},
        )
    ctx = _load_archived_event_slide_context(event, db=db)
    event_meta = {
        "id": event.id,
        "title": event.title,
        "banner_image": event.banner_image,
        "video_url": event.video_url,
    }
    owner_user = str(
        (admin_session.get("username") if isinstance(admin_session, dict) else admin_session) or ""
    ).strip()
    try:
        receipt = compose_event_on_slide_studio(event_meta, ctx["slide_data"], owner_user=owner_user)
    except SlideStudioClientError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"status": "error", "code": exc.code, "message": exc.message},
        )
    return JSONResponse(status_code=201, content={"status": "success", **receipt})

# --- ADMIN PANEL ROUTES ---

@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    error: str = None,
    success: str = None,
    event_id: str = None,
    db: Session = Depends(get_db)
):
    """Trang quản trị (Admin Dashboard)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return templates.TemplateResponse(
            request=request,
            name="admin.html",
            context={
                "logged_in": False,
                "error": error,
                "success": success
            }
        )
        
    configs = get_config_dict(db)
    
    selected_event_id = None
    if event_id is not None:
        if event_id.strip():
            try:
                selected_event_id = int(event_id)
            except ValueError:
                pass
    else:
        # Tự động chọn giải đấu đang hoạt động làm mặc định giống trang chủ
        active_competitions = db.query(CompetitionEvent).filter(CompetitionEvent.is_active == True).order_by(CompetitionEvent.id).all()
        if active_competitions:
            new_active = [c for c in active_competitions if c.id != 1]
            if new_active:
                selected_event_id = sorted(new_active, key=lambda x: x.id, reverse=True)[0].id
            else:
                selected_event_id = active_competitions[0].id

    if selected_event_id:
        athletes = db.query(Athlete).join(
            CompetitionRegistration,
            Athlete.id == CompetitionRegistration.athlete_id
        ).filter(CompetitionRegistration.event_id == selected_event_id).order_by(Athlete.id).all()
    else:
        athletes = db.query(Athlete).order_by(Athlete.id).all()

    # Thống kê ngày giờ đăng ký giải chạy của các VĐV
    reg_map = {}
    if selected_event_id:
        reg_map = {r.athlete_id: r.registered_at for r in db.query(CompetitionRegistration).filter(CompetitionRegistration.event_id == selected_event_id).all()}
    else:
        # Nếu xem tất cả giải đấu, lấy ngày đăng ký gần nhất của từng VĐV
        all_regs = db.query(CompetitionRegistration).order_by(CompetitionRegistration.registered_at.desc()).all()
        for r in all_regs:
            if r.athlete_id not in reg_map:
                reg_map[r.athlete_id] = r.registered_at

    for a in athletes:
        reg_time = reg_map.get(a.id)
        if reg_time:
            # Quy đổi sang GMT+7 và định dạng chuỗi
            local_time = reg_time + timedelta(hours=7)
            a.registered_at_str = local_time.strftime("%d/%m/%Y %H:%M")
        else:
            a.registered_at_str = "N/A"

    # Lấy METs Rules
    mets = []
    if selected_event_id:
        mets = db.query(MetsRule).filter(MetsRule.event_id == selected_event_id).order_by(MetsRule.sport_type, MetsRule.min_speed).all()
    if not mets:
        mets = db.query(MetsRule).filter(MetsRule.event_id == None).order_by(MetsRule.sport_type, MetsRule.min_speed).all()

    # Lấy Reward Rules
    rewards = []
    if selected_event_id:
        rewards = db.query(RewardRule).filter(RewardRule.event_id == selected_event_id).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()
    if not rewards:
        rewards = db.query(RewardRule).filter(RewardRule.event_id == None).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()

    # Lấy Badge Rules
    from backend.database import BadgeRule
    badges = []
    if selected_event_id:
        badges = db.query(BadgeRule).filter(BadgeRule.event_id == selected_event_id).order_by(BadgeRule.id).all()
    if not badges:
        badges = db.query(BadgeRule).filter(BadgeRule.event_id == None).order_by(BadgeRule.id).all()

    # Lấy danh sách thành viên Strava có hoạt động nhưng chưa đăng ký Web App
    unlinked_names = db.query(Activity.athlete_name_raw)\
        .filter(Activity.athlete_id == None)\
        .group_by(Activity.athlete_name_raw).all()
    # Loại bỏ các tên thô đã trùng với bất kỳ tên Strava nào (kể cả tên phụ) của các VĐV đã đăng ký
    registered_names = set()
    all_registered_athletes = db.query(Athlete).all()
    for a in all_registered_athletes:
        if a.strava_name:
            for part in a.strava_name.split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    registered_names.add(cleaned)
    unlinked_athletes = [name[0] for name in unlinked_names if name[0] and name[0].strip().lower() not in registered_names]

    # OAuth Admin bắt đầu qua endpoint nội bộ để tạo signed state + nonce chống CSRF.
    client_id = configs.get("strava_client_id")
    auth_url = "/admin/strava/connect" if client_id else "#"

    from backend.database import ArchivedEvent
    archived_events = db.query(ArchivedEvent).order_by(ArchivedEvent.id.desc()).all()

    # Lấy danh sách giải đấu để hiển thị trong tab quản lý
    all_competitions = db.query(CompetitionEvent).order_by(CompetitionEvent.id.desc()).all()

    # --- LOGIC THỐNG KÊ PHÂN TÍCH CHO ADMIN ---
    # --- LOGIC THỐNG KÊ PHÂN TÍCH CHO ADMIN ---
    # 1. Chỉ số KPIs tổng hợp
    selected_event = None
    allowed_sports = None
    if selected_event_id:
        selected_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == selected_event_id).first()
        if selected_event:
            allowed_sports = [s.strip() for s in (selected_event.ranking_sports or "All").split(",") if s.strip()]

    if selected_event_id:
        total_active_athletes = db.query(Athlete).join(
            CompetitionRegistration,
            Athlete.id == CompetitionRegistration.athlete_id
        ).filter(CompetitionRegistration.event_id == selected_event_id, Athlete.is_active == True).count()
        
        act_query = db.query(Activity).filter(Activity.event_id == selected_event_id, _valid_activity_clause())
        kcal_query = db.query(func.sum(Activity.kcal_burned)).filter(Activity.event_id == selected_event_id, _valid_activity_clause())
        dist_query = db.query(func.sum(Activity.distance_km)).filter(Activity.event_id == selected_event_id, _valid_activity_clause())
        time_query = db.query(func.sum(Activity.moving_time_min)).filter(Activity.event_id == selected_event_id, _valid_activity_clause())
        
        if allowed_sports and "All" not in allowed_sports:
            act_query = act_query.filter(Activity.sport_type.in_(allowed_sports))
            kcal_query = kcal_query.filter(Activity.sport_type.in_(allowed_sports))
            dist_query = dist_query.filter(Activity.sport_type.in_(allowed_sports))
            time_query = time_query.filter(Activity.sport_type.in_(allowed_sports))
            
        total_valid_activities = act_query.count()
        total_kcal_burned = kcal_query.scalar() or 0.0
        total_distance = dist_query.scalar() or 0.0
        total_moving_time_min = time_query.scalar() or 0.0
    else:
        total_active_athletes = db.query(Athlete).filter(Athlete.is_active == True).count()
        total_valid_activities = db.query(Activity).filter(_valid_activity_clause()).count()
        total_kcal_burned = db.query(func.sum(Activity.kcal_burned)).filter(_valid_activity_clause()).scalar() or 0.0
        total_distance = db.query(func.sum(Activity.distance_km)).filter(_valid_activity_clause()).scalar() or 0.0
        total_moving_time_min = db.query(func.sum(Activity.moving_time_min)).filter(_valid_activity_clause()).scalar() or 0.0
        
    total_hours = total_moving_time_min / 60.0

    # Tính tổng chi phí giải thưởng (Tổng số tiền thưởng cần chi)
    total_reward = 0.0
    from backend.calculations import get_award_info
    
    hidden_depts = set()
    if selected_event_id:
        hidden_depts = {r.department for r in db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == selected_event_id).all()}
    # Lấy danh sách VĐV tương ứng
    if selected_event_id:
        athletes_for_reward = db.query(Athlete).join(
            CompetitionRegistration,
            Athlete.id == CompetitionRegistration.athlete_id
        ).filter(CompetitionRegistration.event_id == selected_event_id, Athlete.is_active == True).all()
    else:
        athletes_for_reward = db.query(Athlete).filter(Athlete.is_active == True).all()

    # Thống kê phân tách SSO vs Ngoài SSO
    sso_athletes_count = 0
    non_sso_athletes_count = 0
    sso_activities_count = 0
    non_sso_activities_count = 0
    sso_kcal = 0.0
    non_sso_kcal = 0.0
    sso_dist = 0.0
    non_sso_dist = 0.0
    sso_time = 0.0
    non_sso_time = 0.0

    # Tính giải thưởng cho từng VĐV và phân loại thống kê
    for ath in athletes_for_reward:
        act_ath_query = db.query(Activity).filter(Activity.athlete_id == ath.id, _valid_activity_clause())
        if selected_event_id:
            act_ath_query = act_ath_query.filter(Activity.event_id == selected_event_id)
            if allowed_sports and "All" not in allowed_sports:
                act_ath_query = act_ath_query.filter(Activity.sport_type.in_(allowed_sports))
        
        ath_activities = act_ath_query.all()
        
        # Tính metric_value (Kcal hoặc Km) của VĐV
        ath_kcal = sum(a.kcal_burned for a in ath_activities) or 0.0
        ath_dist = sum(a.distance_km for a in ath_activities) or 0.0
        ath_time = sum(a.moving_time_min for a in ath_activities) or 0.0
        ath_act_count = len(ath_activities)
        
        is_sso = (ath.department or "").strip().upper().startswith("SSO")
        if is_sso:
            sso_athletes_count += 1
            sso_kcal += ath_kcal
            sso_dist += ath_dist
            sso_time += ath_time
            sso_activities_count += ath_act_count
        else:
            non_sso_athletes_count += 1
            non_sso_kcal += ath_kcal
            non_sso_dist += ath_dist
            non_sso_time += ath_time
            non_sso_activities_count += ath_act_count
        
        is_distance = selected_event and getattr(selected_event, "ranking_metric", "kcal") == "distance"
        metric_value = ath_dist if is_distance else ath_kcal
        
        award_info = get_award_info(ath.gender, metric_value, db, event_id=selected_event_id)
        
        # Chỉ VĐV thuộc khối SSO mới được nhận giải thưởng tiền mặt
        is_hidden = (not is_sso) or (ath.department in hidden_depts)
        
        if not is_hidden:
            total_reward += award_info.get("reward_amount", 0.0)

    # 2. Thống kê Calo/Km theo tuần (12 tuần gần nhất) và tháng (6 tháng gần nhất)
    import datetime
    max_date_query = db.query(func.max(Activity.activity_date)).filter(_valid_activity_clause())
    if selected_event_id:
        max_date_query = max_date_query.filter(Activity.event_id == selected_event_id)
        if allowed_sports and "All" not in allowed_sports:
            max_date_query = max_date_query.filter(Activity.sport_type.in_(allowed_sports))
    max_date_str_db = max_date_query.scalar()
    if max_date_str_db:
        try:
            max_date = datetime.datetime.strptime(max_date_str_db, "%Y-%m-%d").date()
        except Exception:
            max_date = datetime.date.today()
    else:
        max_date = datetime.date.today()
    max_date_str = max_date.strftime("%Y-%m-%d")

    metric = "kcal"
    if selected_event and getattr(selected_event, "ranking_metric", "kcal") == "distance":
        metric = "distance"

    # C. Tính theo ngày (theo khoảng thời gian của giải chạy hoặc mặc định 30 ngày gần nhất)
    start_daily_date_str = ""
    chart_end_date_str = max_date_str
    daily_data = {}
    
    if selected_event and selected_event.start_date and selected_event.end_date:
        try:
            event_start = datetime.datetime.strptime(selected_event.start_date, "%Y-%m-%d").date()
            event_end = datetime.datetime.strptime(selected_event.end_date, "%Y-%m-%d").date()
            
            # Kết thúc tại min(event_end, max_date) để tránh vẽ các ngày trống tương lai
            chart_end = min(event_end, max_date)
            chart_start = event_start
            
            num_days = (chart_end - chart_start).days + 1
            
            # Giới hạn tối đa 60 ngày để tránh đơ/rối biểu đồ
            if num_days > 60:
                chart_start = chart_end - datetime.timedelta(days=59)
                num_days = 60
                
            for i in range(num_days):
                d = chart_start + datetime.timedelta(days=i)
                daily_data[d.strftime("%Y-%m-%d")] = {"sso": 0.0, "non_sso": 0.0}
                
            start_daily_date_str = chart_start.strftime("%Y-%m-%d")
            chart_end_date_str = chart_end.strftime("%Y-%m-%d")
        except Exception:
            # Fallback nếu parse ngày giải đấu lỗi
            daily_data = {}
            for i in range(30):
                d = max_date - datetime.timedelta(days=i)
                daily_data[d.strftime("%Y-%m-%d")] = {"sso": 0.0, "non_sso": 0.0}
            start_daily_date_str = (max_date - datetime.timedelta(days=29)).strftime("%Y-%m-%d")
            chart_end_date_str = max_date_str
    else:
        # Mặc định 30 ngày gần nhất
        daily_data = {}
        for i in range(30):
            d = max_date - datetime.timedelta(days=i)
            daily_data[d.strftime("%Y-%m-%d")] = {"sso": 0.0, "non_sso": 0.0}
        start_daily_date_str = (max_date - datetime.timedelta(days=29)).strftime("%Y-%m-%d")
        chart_end_date_str = max_date_str

    daily_query = db.query(Activity.activity_date, Activity.kcal_burned, Activity.distance_km, Athlete.department)\
        .join(Athlete, Activity.athlete_id == Athlete.id)\
        .filter(_valid_activity_clause(), Activity.activity_date >= start_daily_date_str)\
        .filter(Activity.activity_date <= chart_end_date_str)
    if selected_event_id:
        daily_query = daily_query.filter(Activity.event_id == selected_event_id)
        if allowed_sports and "All" not in allowed_sports:
            daily_query = daily_query.filter(Activity.sport_type.in_(allowed_sports))
    daily_activities = daily_query.all()

    for act_date_str, kcal, dist, dept in daily_activities:
        try:
            val = dist if metric == "distance" else kcal
            is_sso = (dept or "").strip().upper().startswith("SSO")
            group_key = "sso" if is_sso else "non_sso"
            if act_date_str in daily_data:
                daily_data[act_date_str][group_key] += val
        except Exception:
            continue

    sorted_days = sorted(daily_data.keys())
    daily_labels = []
    for d_str in sorted_days:
        try:
            d = datetime.datetime.strptime(d_str, "%Y-%m-%d").date()
            daily_labels.append(d.strftime("%d/%m"))
        except Exception:
            daily_labels.append(d_str)
            
    daily_kcal_sso = [round(daily_data[d_str]["sso"], 1) for d_str in sorted_days]
    daily_kcal_non_sso = [round(daily_data[d_str]["non_sso"], 1) for d_str in sorted_days]

    # A. Tính theo tuần (12 tuần gần nhất)
    weekly_data = {}  # Monday_date_str -> {"sso": 0.0, "non_sso": 0.0}
    max_date_monday = max_date - datetime.timedelta(days=max_date.weekday())
    for i in range(12):
        w_monday = max_date_monday - datetime.timedelta(weeks=i)
        weekly_data[w_monday.strftime("%Y-%m-%d")] = {"sso": 0.0, "non_sso": 0.0}

    start_week_date = max_date_monday - datetime.timedelta(weeks=11)
    start_week_date_str = start_week_date.strftime("%Y-%m-%d")
    
    week_query = db.query(Activity.activity_date, Activity.kcal_burned, Activity.distance_km, Athlete.department)\
        .join(Athlete, Activity.athlete_id == Athlete.id)\
        .filter(_valid_activity_clause(), Activity.activity_date >= start_week_date_str)\
        .filter(Activity.activity_date <= max_date_str)
    if selected_event_id:
        week_query = week_query.filter(Activity.event_id == selected_event_id)
        if allowed_sports and "All" not in allowed_sports:
            week_query = week_query.filter(Activity.sport_type.in_(allowed_sports))
    week_activities = week_query.all()

    for act_date_str, kcal, dist, dept in week_activities:
        try:
            val = dist if metric == "distance" else kcal
            is_sso = (dept or "").strip().upper().startswith("SSO")
            group_key = "sso" if is_sso else "non_sso"
            act_date = datetime.datetime.strptime(act_date_str, "%Y-%m-%d").date()
            act_monday = act_date - datetime.timedelta(days=act_date.weekday())
            act_monday_str = act_monday.strftime("%Y-%m-%d")
            if act_monday_str in weekly_data:
                weekly_data[act_monday_str][group_key] += val
        except Exception:
            continue

    sorted_weeks = sorted(weekly_data.keys())
    weekly_labels = []
    for w in sorted_weeks:
        d = datetime.datetime.strptime(w, "%Y-%m-%d").date()
        weekly_labels.append(d.strftime("Tuần %d/%m"))
        
    weekly_kcal_sso = [round(weekly_data[w]["sso"], 1) for w in sorted_weeks]
    weekly_kcal_non_sso = [round(weekly_data[w]["non_sso"], 1) for w in sorted_weeks]

    # B. Tính theo tháng (6 tháng gần nhất)
    monthly_data = {}  # YYYY-MM -> {"sso": 0.0, "non_sso": 0.0}
    curr_year = max_date.year
    curr_month = max_date.month
    for i in range(6):
        m = curr_month - i
        y = curr_year
        while m <= 0:
            m += 12
            y -= 1
        monthly_data[f"{y:04d}-{m:02d}"] = {"sso": 0.0, "non_sso": 0.0}

    sorted_months_keys = sorted(monthly_data.keys())
    start_month_str = sorted_months_keys[0]
    start_month_date_str = f"{start_month_str}-01"

    month_query = db.query(Activity.activity_date, Activity.kcal_burned, Activity.distance_km, Athlete.department)\
        .join(Athlete, Activity.athlete_id == Athlete.id)\
        .filter(_valid_activity_clause(), Activity.activity_date >= start_month_date_str)\
        .filter(Activity.activity_date <= max_date_str)
    if selected_event_id:
        month_query = month_query.filter(Activity.event_id == selected_event_id)
        if allowed_sports and "All" not in allowed_sports:
            month_query = month_query.filter(Activity.sport_type.in_(allowed_sports))
    month_activities = month_query.all()

    for act_date_str, kcal, dist, dept in month_activities:
        try:
            val = dist if metric == "distance" else kcal
            is_sso = (dept or "").strip().upper().startswith("SSO")
            group_key = "sso" if is_sso else "non_sso"
            ym = act_date_str[:7]
            if ym in monthly_data:
                monthly_data[ym][group_key] += val
        except Exception:
            continue

    monthly_labels = []
    for ym in sorted_months_keys:
        y, m = ym.split("-")
        monthly_labels.append(f"Tháng {m}/{y}")
        
    monthly_kcal_sso = [round(monthly_data[ym]["sso"], 1) for ym in sorted_months_keys]
    monthly_kcal_non_sso = [round(monthly_data[ym]["non_sso"], 1) for ym in sorted_months_keys]

    # 3. Cơ cấu hoạt động theo bộ môn (Sport Type Distribution)
    sport_query = db.query(
        Activity.sport_type,
        Athlete.department,
        func.count(Activity.id).label("count"),
        func.sum(Activity.kcal_burned).label("kcal"),
        func.sum(Activity.distance_km).label("dist")
    ).join(Athlete, Activity.athlete_id == Athlete.id)\
     .filter(_valid_activity_clause())
    if selected_event_id:
        sport_query = sport_query.filter(Activity.event_id == selected_event_id)
        if allowed_sports and "All" not in allowed_sports:
            sport_query = sport_query.filter(Activity.sport_type.in_(allowed_sports))
        # Áp dụng khoảng thời gian diễn ra giải đấu cho biểu đồ
        if selected_event:
            event_start = getattr(selected_event, "start_date", None)
            event_end = getattr(selected_event, "end_date", None)
            if event_start:
                sport_query = sport_query.filter(Activity.activity_date >= str(event_start))
            if event_end:
                sport_query = sport_query.filter(Activity.activity_date <= str(event_end))
    sport_stats = sport_query.group_by(Activity.sport_type, Athlete.department).all()

    # Phân nhóm theo SSO và non-SSO
    sports_dist = {}
    for stat in sport_stats:
        stype = stat.sport_type
        dept = stat.department or ""
        is_sso = dept.strip().upper().startswith("SSO")
        
        if stype not in sports_dist:
            sports_dist[stype] = {
                "sso": {"kcal": 0.0, "count": 0, "dist": 0.0},
                "non_sso": {"kcal": 0.0, "count": 0, "dist": 0.0},
                "all": {"kcal": 0.0, "count": 0, "dist": 0.0}
            }
        
        kcal_val = float(stat.kcal or 0.0)
        cnt_val = int(stat.count or 0)
        dist_val = float(stat.dist or 0.0)
        
        key = "sso" if is_sso else "non_sso"
        sports_dist[stype][key]["kcal"] += kcal_val
        sports_dist[stype][key]["count"] += cnt_val
        sports_dist[stype][key]["dist"] += dist_val
        
        sports_dist[stype]["all"]["kcal"] += kcal_val
        sports_dist[stype]["all"]["count"] += cnt_val
        sports_dist[stype]["all"]["dist"] += dist_val

    # Sắp xếp các nhãn theo thứ tự kcal giảm dần của 'all'
    sorted_sports = sorted(sports_dist.keys(), key=lambda x: sports_dist[x]["all"]["kcal"], reverse=True)

    sports_data_groups = {
        "all": {
            "labels": [s for s in sorted_sports if sports_dist[s]["all"]["kcal"] > 0],
            "kcal": [round(sports_dist[s]["all"]["kcal"], 1) for s in sorted_sports if sports_dist[s]["all"]["kcal"] > 0],
            "counts": [sports_dist[s]["all"]["count"] for s in sorted_sports if sports_dist[s]["all"]["kcal"] > 0],
            "dists": [round(sports_dist[s]["all"]["dist"], 1) for s in sorted_sports if sports_dist[s]["all"]["kcal"] > 0]
        },
        "sso": {
            "labels": [s for s in sorted_sports if sports_dist[s]["sso"]["kcal"] > 0],
            "kcal": [round(sports_dist[s]["sso"]["kcal"], 1) for s in sorted_sports if sports_dist[s]["sso"]["kcal"] > 0],
            "counts": [sports_dist[s]["sso"]["count"] for s in sorted_sports if sports_dist[s]["sso"]["kcal"] > 0],
            "dists": [round(sports_dist[s]["sso"]["dist"], 1) for s in sorted_sports if sports_dist[s]["sso"]["kcal"] > 0]
        },
        "non_sso": {
            "labels": [s for s in sorted_sports if sports_dist[s]["non_sso"]["kcal"] > 0],
            "kcal": [round(sports_dist[s]["non_sso"]["kcal"], 1) for s in sorted_sports if sports_dist[s]["non_sso"]["kcal"] > 0],
            "counts": [sports_dist[s]["non_sso"]["count"] for s in sorted_sports if sports_dist[s]["non_sso"]["kcal"] > 0],
            "dists": [round(sports_dist[s]["non_sso"]["dist"], 1) for s in sorted_sports if sports_dist[s]["non_sso"]["kcal"] > 0]
        }
    }

    stats_data = {
        "metric": metric,
        "kpis": {
            "total_athletes": total_active_athletes,
            "total_sso_athletes": sso_athletes_count,
            "total_non_sso_athletes": non_sso_athletes_count,
            "total_activities": total_valid_activities,
            "total_kcal": round(total_kcal_burned, 1),
            "total_dist": round(total_distance, 1),
            "total_hours": round(total_hours, 1),
            "total_reward": total_reward
        },
        "groups": {
            "sso": {
                "athletes": sso_athletes_count,
                "activities": sso_activities_count,
                "kcal": round(sso_kcal, 1),
                "dist": round(sso_dist, 1),
                "hours": round(sso_time / 60.0, 1),
            },
            "non_sso": {
                "athletes": non_sso_athletes_count,
                "activities": non_sso_activities_count,
                "kcal": round(non_sso_kcal, 1),
                "dist": round(non_sso_dist, 1),
                "hours": round(non_sso_time / 60.0, 1),
            }
        },
        "daily": {
            "labels": daily_labels,
            "sso": daily_kcal_sso,
            "non_sso": daily_kcal_non_sso
        },
        "weekly": {
            "labels": weekly_labels,
            "sso": weekly_kcal_sso,
            "non_sso": weekly_kcal_non_sso
        },
        "monthly": {
            "labels": monthly_labels,
            "sso": monthly_kcal_sso,
            "non_sso": monthly_kcal_non_sso
        },
        "sports": sports_data_groups
    }

    # === BÁO CÁO SƠ KẾT CHI TIẾT (chỉ khi chọn giải đấu cụ thể) ===
    if selected_event_id and selected_event:
        is_distance_metric = getattr(selected_event, "ranking_metric", "kcal") == "distance"
        event_start = getattr(selected_event, "start_date", None) or "2020-01-01"
        event_end = getattr(selected_event, "end_date", None) or "2030-12-31"
        base_act_filters = [
            Activity.event_id == selected_event_id,
            Activity.activity_date >= str(event_start),
            Activity.activity_date <= str(event_end),
            _valid_activity_clause(),
        ]

        # --- 1. Bảng thống kê theo Môn thể thao ---
        sport_table_query = db.query(
            Activity.sport_type,
            Athlete.department,
            func.count(Activity.id).label("cnt"),
            func.sum(Activity.distance_km).label("total_km"),
            func.sum(Activity.kcal_burned).label("total_kcal")
        ).join(Athlete, Activity.athlete_id == Athlete.id)\
         .filter(*base_act_filters)\
         .group_by(Activity.sport_type, Athlete.department).all()

        sport_dict = {}
        for s in sport_table_query:
            stype = s.sport_type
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
                    "non_sso_kcal": 0.0
                }
            
            cnt = s.cnt or 0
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
            item["total_kcal"] = int(item["total_kcal"])
            item["sso_km"] = round(item["sso_km"], 1)
            item["sso_kcal"] = int(item["sso_kcal"])
            item["non_sso_km"] = round(item["non_sso_km"], 1)
            item["non_sso_kcal"] = int(item["non_sso_kcal"])
            
        stats_data["sport_table"] = sport_table

        # --- 2. BXH Chạy bộ + Đi bộ (Run & Walk) Top 5 Nam/Nữ ---
        run_walk_top = {}
        for gender in ["Nam", "Nữ"]:
            rw_query = db.query(
                Athlete.id, Athlete.full_name, Athlete.department,
                func.sum(Activity.distance_km).label("total_dist"),
                func.sum(Activity.kcal_burned).label("total_kcal"),
                func.sum(Activity.moving_time_min).label("total_time"),
                func.count(Activity.id).label("act_count")
            ).join(Activity, Athlete.id == Activity.athlete_id)\
             .join(CompetitionRegistration, (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == selected_event_id))\
             .filter(
                 Athlete.is_active == True,
                 Athlete.gender == gender,
                 Activity.sport_type.in_(["Run", "Walk"]),
                 *base_act_filters
             ).group_by(Athlete.id)\
             .order_by(func.sum(Activity.distance_km).desc())\
             .all()

            rw_list = []
            for rank, item in enumerate(rw_query, 1):
                rw_list.append({
                    "rank": rank,
                    "full_name": item.full_name,
                    "department": item.department or "Chưa rõ",
                    "total_km": round(item.total_dist or 0, 1),
                    "total_kcal": int(item.total_kcal or 0),
                    "total_hours": round((item.total_time or 0.0) / 60.0, 1),
                    "act_count": item.act_count or 0
                })
            run_walk_top[gender] = rw_list
        stats_data["run_walk_top"] = run_walk_top

        # --- 2.5. BXH Tổng VĐV Nội Bộ SSO (Theo kCal) Top 10 Nam/Nữ ---
        sso_kcal_top = {}
        for gender in ["Nam", "Nữ"]:
            sso_kcal_query = db.query(
                Athlete.id, Athlete.full_name, Athlete.department,
                func.sum(Activity.distance_km).label("total_dist"),
                func.sum(Activity.kcal_burned).label("total_kcal"),
                func.sum(Activity.moving_time_min).label("total_time"),
                func.count(Activity.id).label("act_count")
            ).join(Activity, Athlete.id == Activity.athlete_id)\
             .join(CompetitionRegistration, (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == selected_event_id))\
             .filter(
                 Athlete.is_active == True,
                 Athlete.gender == gender,
                 func.upper(func.trim(Athlete.department)).like("SSO%"),
                 *base_act_filters
             ).group_by(Athlete.id)\
             .order_by(func.sum(Activity.kcal_burned).desc())\
             .all()

            sso_kcal_list = []
            for rank, item in enumerate(sso_kcal_query, 1):
                sso_kcal_list.append({
                    "rank": rank,
                    "full_name": item.full_name,
                    "department": item.department or "Chưa rõ",
                    "total_km": round(item.total_dist or 0, 1),
                    "total_kcal": int(item.total_kcal or 0),
                    "total_hours": round((item.total_time or 0.0) / 60.0, 1),
                    "act_count": item.act_count or 0
                })
            sso_kcal_top[gender] = sso_kcal_list
        stats_data["sso_kcal_top"] = sso_kcal_top

        # --- 3. BXH Phòng ban ---
        # Đếm thành viên đăng ký mỗi phòng ban
        dept_member_q = db.query(
            Athlete.department,
            func.count(Athlete.id).label("cnt")
        ).join(CompetitionRegistration, (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == selected_event_id))\
         .filter(Athlete.is_active == True)\
         .group_by(Athlete.department).all()
        dept_member_map = {dm.department: dm.cnt for dm in dept_member_q}

        # Thống kê hoạt động phòng ban
        dept_stats_q = db.query(
            Athlete.department,
            func.sum(Activity.kcal_burned).label("total_kcal"),
            func.sum(Activity.distance_km).label("total_dist"),
            func.sum(Activity.moving_time_min).label("total_time"),
            func.count(func.distinct(Athlete.id)).label("active_members")
        ).join(Activity, Athlete.id == Activity.athlete_id)\
         .join(CompetitionRegistration, (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == selected_event_id))\
         .filter(Athlete.is_active == True, *base_act_filters)\
         .group_by(Athlete.department).all()

        dept_ranking = []
        for d in dept_stats_q:
            members = dept_member_map.get(d.department, d.active_members or 1)
            if members == 0:
                members = 1
            tk = d.total_kcal or 0
            td = d.total_dist or 0
            tt = d.total_time or 0
            dept_ranking.append({
                "department": d.department or "Chưa rõ",
                "members": members,
                "active": d.active_members or 0,
                "total_km": round(td, 1),
                "total_kcal": int(tk),
                "total_hours": round(tt / 60.0, 1),
                "avg_kcal": round(tk / members, 0),
                "avg_km": round(td / members, 2)
            })

        if is_distance_metric:
            dept_ranking.sort(key=lambda x: x["avg_km"], reverse=True)
        else:
            dept_ranking.sort(key=lambda x: x["avg_kcal"], reverse=True)

        for idx, d in enumerate(dept_ranking, 1):
            d["rank"] = idx
        stats_data["dept_ranking"] = dept_ranking

        # --- 4. Tiền thưởng theo Phòng ban ---
        hidden_depts_set = {r.department for r in db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == selected_event_id).all()}

        reward_dept_map = {}  # dept -> {"count": 0, "total": 0, "male": 0, "female": 0}
        reward_gender_total = {"Nam": 0.0, "Nữ": 0.0}
        reward_athletes_with = 0

        for ath in athletes_for_reward:
            act_ath_q2 = db.query(Activity).filter(Activity.athlete_id == ath.id, Activity.event_id == selected_event_id, _valid_activity_clause())
            if allowed_sports and "All" not in allowed_sports:
                act_ath_q2 = act_ath_q2.filter(Activity.sport_type.in_(allowed_sports))
            ath_acts2 = act_ath_q2.all()

            ath_kcal2 = sum(a.kcal_burned for a in ath_acts2) or 0.0
            ath_dist2 = sum(a.distance_km for a in ath_acts2) or 0.0
            mv2 = ath_dist2 if is_distance_metric else ath_kcal2

            aw2 = get_award_info(ath.gender, mv2, db, event_id=selected_event_id)
            is_sso = (ath.department or "").strip().upper().startswith("SSO")
            is_hidden = (not is_sso) or ((ath.department or "") in hidden_depts_set)
            rw_amount = 0 if is_hidden else aw2.get("reward_amount", 0.0)

            if rw_amount > 0:
                reward_athletes_with += 1
                dept_key = ath.department or "Chưa rõ"
                if dept_key not in reward_dept_map:
                    reward_dept_map[dept_key] = {"count": 0, "total": 0.0}
                reward_dept_map[dept_key]["count"] += 1
                reward_dept_map[dept_key]["total"] += rw_amount
                reward_gender_total[ath.gender] = reward_gender_total.get(ath.gender, 0) + rw_amount

        reward_by_dept = []
        for dept_name, info in sorted(reward_dept_map.items(), key=lambda x: x[1]["total"], reverse=True):
            reward_by_dept.append({
                "department": dept_name,
                "count": info["count"],
                "total": info["total"]
            })

        stats_data["reward_by_dept"] = reward_by_dept
        stats_data["reward_athletes_with"] = reward_athletes_with
        stats_data["reward_gender"] = reward_gender_total

        # --- 5. Tỷ lệ tham gia theo Phòng ban ---
        participation = []
        for dm in dept_member_q:
            dept_name = dm.department or "Chưa rõ"
            registered = dm.cnt
            active_cnt = db.query(func.count(func.distinct(Activity.athlete_id))).join(
                Athlete, Athlete.id == Activity.athlete_id
            ).filter(
                Athlete.department == dm.department,
                *base_act_filters
            ).scalar() or 0
            rate = round(active_cnt / registered * 100, 0) if registered > 0 else 0
            participation.append({
                "department": dept_name,
                "registered": registered,
                "active": active_cnt,
                "rate": int(rate)
            })
        participation.sort(key=lambda x: x["active"], reverse=True)
        stats_data["participation"] = participation

    # Lấy danh sách phòng ban động để phục vụ autocomplete
    db_depts = db.query(Athlete.department).filter(Athlete.department != None, Athlete.department != '').distinct().order_by(Athlete.department).all()
    departments = [r[0] for r in db_depts] if db_depts else [
        "BAN GIÁM ĐỐC", "PHÒNG HÀNH CHÍNH NHÂN SỰ", "PHÒNG KỸ THUẬT", 
        "PHÒNG KINH DOANH", "PHÒNG TÀI CHÍNH KẾ TOÁN", "PHÒNG KHAI THÁC", "PHÒNG VẬN HÀNH"
    ]

    # Phát hiện các trường hợp trùng tên hiển thị Strava
    from collections import defaultdict
    strava_name_to_athletes = defaultdict(list)
    active_athletes = db.query(Athlete).filter(Athlete.is_active == True).all()
    for ath in active_athletes:
        if ath.strava_name:
            for part in ath.strava_name.split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    if ath not in strava_name_to_athletes[cleaned]:
                        strava_name_to_athletes[cleaned].append(ath)
                        
    dup_strava_alerts = []
    for name, aths in strava_name_to_athletes.items():
        if len(aths) > 1:
            dup_strava_alerts.append({
                "strava_name": name,
                "athletes": [{"id": a.id, "full_name": a.full_name, "department": a.department or "Chưa phân phòng", "strava_name_raw": a.strava_name} for a in aths]
            })

    # Phát hiện trùng lặp token cá nhân (Refresh Token dùng chung do đăng nhập chung thiết bị)
    dup_token_alerts = []
    dup_tokens_query = db.query(Athlete.strava_refresh_token, func.count(Athlete.id))\
        .filter(Athlete.strava_refresh_token != None)\
        .group_by(Athlete.strava_refresh_token)\
        .having(func.count(Athlete.id) > 1).all()
        
    for token_val, _ in dup_tokens_query:
        conflict_aths = db.query(Athlete).filter(Athlete.strava_refresh_token == token_val).all()
        dup_token_alerts.append({
            "token_suffix": token_val[-8:] if token_val else "N/A",
            "athletes": [{"id": a.id, "full_name": a.full_name, "department": a.department or "Chưa rõ", "strava_name": a.strava_name} for a in conflict_aths]
        })

    hidden_departments = []
    if selected_event_id:
        hidden_departments = [r.department for r in db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == selected_event_id).all()]

    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "logged_in": True,
            "error": error,
            "success": success,
            "configs": configs,
            "athletes": athletes,
            "mets": mets,
            "rewards": rewards,
            "auth_url": auth_url,
            "unlinked_athletes": unlinked_athletes,
            "badges": badges,
            "archived_events": archived_events,
            "stats_data": stats_data,
            "departments": departments,
            "all_competitions": all_competitions,
            "selected_event_id": selected_event_id,
            "selected_event": selected_event,
            "hidden_departments": hidden_departments,
            "time_stamp": int(time.time()),
            "dup_strava_alerts": dup_strava_alerts,
            "dup_token_alerts": dup_token_alerts
        }
    )

@app.post("/admin/login")
def admin_login(request: Request, username: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    """Xử lý đăng nhập Admin."""
    if not _rate_limit(request, "admin_login", limit=10, window_seconds=600):
        return RedirectResponse("/admin?error=Qua nhieu lan dang nhap. Vui long thu lai sau", status_code=303)
    admin_user = db.query(Config).filter(Config.key == "admin_username").first()
    admin_pass = db.query(Config).filter(Config.key == "admin_password_hash").first()

    if not admin_user or not admin_pass:
        return RedirectResponse("/admin?error=He thong chua duoc khoi tao", status_code=303)

    if username == admin_user.value and verify_password(password, admin_pass.value):
        # Tự động nâng cấp hash SHA-256 cũ sang PBKDF2 sau lần đăng nhập hợp lệ đầu tiên.
        if needs_password_rehash(admin_pass.value):
            admin_pass.value = hash_password(password)
            db.commit()

        # Thiết lập session token động (hỗ trợ đa phiên thiết bị)
        session_token = create_admin_session(db, username, max_age_seconds=86400 * 7)

        with _rate_limit_lock:
            _rate_limit_store.pop(("admin_login", _client_ip(request)), None)
        response = RedirectResponse("/admin", status_code=303)
        response.set_cookie(
            key=COOKIE_NAME, value=session_token, max_age=86400 * 7,
            httponly=True, secure=_request_is_https(request), samesite="lax"
        )
        return response
    else:
        return RedirectResponse("/admin?error=Sai ten dang nhap hoac mat khau", status_code=303)

@app.post("/admin/logout")
def admin_logout(request: Request, db: Session = Depends(get_db)):
    """Đăng xuất Admin; chỉ phiên Admin hiện hành mới được phép revoke session phía server."""
    if get_admin_session(request, db):
        revoke_admin_session(db, request.cookies.get(COOKIE_NAME))
    response = RedirectResponse("/admin", status_code=303)
    response.delete_cookie(key=COOKIE_NAME)
    return response

@app.post("/admin/config")
async def update_configs(
    request: Request,
    strava_client_id: str = Form(...),
    strava_client_secret: str = Form(...),
    strava_club_id: str = Form(...),
    sync_interval_hours: int = Form(...),
    sync_method: str = Form("api"),
    strava_cookie: str = Form(""),
    user_auth_banner_show: str = Form("false"),
    user_auth_banner_text: str = Form(""),
    user_auth_popup_show: str = Form("true"),
    user_auth_popup_title: str = Form(""),
    user_auth_popup_desc: str = Form(""),
    user_auth_popup_cooldown: str = Form("12"),
    rules_title: str = Form(...),
    rules_version: str = Form(...),
    rules_description: str = Form(...),
    rules_banner_text: str = Form(...),
    rules_general_text: str = Form(...),
    banner_file: UploadFile = File(None),
    group_qr_file: UploadFile = File(None),
    zalo_group_qr_file: UploadFile = File(None),
    rules_banner_mode: str = Form("version"),
    rules_banner_reset_days: str = Form("1"),
    apply_to_event_id: str = Form("active"),
    # Quy tắc chống gian lận
    rule_run_pace_min: str = Form(...),
    rule_run_pace_max: str = Form(...),
    rule_run_elev_ratio: str = Form(...),
    rule_ride_pace_min: str = Form(...),
    rule_ride_pace_max: str = Form(...),
    rule_ride_elev_ratio: str = Form(...),
    rule_walk_pace_min: str = Form(...),
    rule_walk_pace_max: str = Form(...),
    rule_walk_elev_ratio: str = Form(...),
    db: Session = Depends(get_db)
):
    # Xác thực quyền admin
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)

    try:
        # Xác định giải đấu để đồng bộ cấu hình quy chế & banner
        target_event = None
        if apply_to_event_id and apply_to_event_id.strip() != "active":
            try:
                target_event_id = int(apply_to_event_id.strip())
                target_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == target_event_id).first()
            except ValueError:
                pass
                
        if not target_event:
            # Fallback tìm giải đấu đang hoạt động mới (ID != 1) để đồng bộ cấu hình quy chế & banner
            target_event = db.query(CompetitionEvent).filter(
                CompetitionEvent.is_active == True,
                CompetitionEvent.id != 1
            ).order_by(CompetitionEvent.id.desc()).first()

        club_id_extracted = extract_strava_club_id(strava_club_id)
        
        # Tự động phát hiện đổi Client ID để reset token cũ của Admin (buộc Admin kết nối lại với App mới)
        old_client_id_conf = db.query(Config).filter(Config.key == "strava_client_id").first()
        old_client_id = old_client_id_conf.value if old_client_id_conf else ""
        if old_client_id and old_client_id.strip() != strava_client_id.strip():
            print(f"API Change Detected: Client ID changed from {old_client_id} to {strava_client_id}. Resetting Admin tokens...")
            update_config(db, "strava_access_token", "")
            update_config(db, "strava_refresh_token", "")
            update_config(db, "strava_expires_at", "0")
            db.commit()

        update_config(db, "strava_client_id", strava_client_id)
        update_config(db, "strava_client_secret", strava_client_secret)
        update_config(db, "strava_club_id", club_id_extracted)
        update_config(db, "sync_method", sync_method)
        update_config(db, "strava_cookie", strava_cookie.strip())
        update_config(db, "user_auth_banner_show", user_auth_banner_show)
        update_config(db, "user_auth_banner_text", user_auth_banner_text.strip())
        update_config(db, "user_auth_popup_show", user_auth_popup_show)
        update_config(db, "user_auth_popup_title", user_auth_popup_title.strip())
        update_config(db, "user_auth_popup_desc", user_auth_popup_desc.strip())
        update_config(db, "user_auth_popup_cooldown", user_auth_popup_cooldown)
        
        
        
        # Nếu thay đổi tần suất đồng bộ, cần cập nhật lại Scheduler
        old_interval = db.query(Config).filter(Config.key == "sync_interval_hours").first()
        old_val = int(old_interval.value) if old_interval else 1
        
        update_config(db, "sync_interval_hours", str(sync_interval_hours))
        
        # Cập nhật thông tin quy chế và banner
        update_config(db, "rules_title", rules_title.strip())
        update_config(db, "rules_version", rules_version.strip())
        update_config(db, "rules_description", rules_description.strip())
        update_config(db, "rules_banner_text", rules_banner_text.strip())
        update_config(db, "rules_general_text", rules_general_text.strip())
        update_config(db, "rules_banner_mode", rules_banner_mode.strip())
        update_config(db, "rules_banner_reset_days", rules_banner_reset_days.strip())
        
        if target_event:
            target_event.title = rules_title.strip()
            target_event.rules_description = rules_description.strip()
            target_event.rules_banner_text = rules_banner_text.strip()
            target_event.rules_general_text = rules_general_text.strip()
        
        # Xử lý upload ảnh banner tùy chỉnh
        if banner_file and banner_file.filename:
            ext = os.path.splitext(banner_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif"]:
                filename = f"banner_{int(time.time())}{ext}"
                upload_dir = "static/uploads"
                os.makedirs(upload_dir, exist_ok=True)
                file_path = os.path.join(upload_dir, filename)
                
                # Lưu file ảnh mới
                with open(file_path, "wb") as f:
                    content = await banner_file.read()
                    f.write(content)
                
                # Xóa file cũ của target_event (nếu có) hoặc config chung để giải phóng dung lượng
                if target_event and target_event.banner_image:
                    old_path = target_event.banner_image.lstrip("/")
                    if os.path.exists(old_path) and "static/uploads/" in old_path:
                        try:
                            os.remove(old_path)
                        except Exception as ex:
                            print(f"Error removing old event banner file: {ex}")
                else:
                    old_banner = db.query(Config).filter(Config.key == "rules_banner_image").first()
                    if old_banner and old_banner.value:
                        old_path = old_banner.value.lstrip("/")
                        if os.path.exists(old_path) and "static/uploads/" in old_path:
                            try:
                                os.remove(old_path)
                            except Exception as ex:
                                print(f"Error removing old banner file: {ex}")
                
                # Lưu đường dẫn vào database
                update_config(db, "rules_banner_image", f"/static/uploads/{filename}")
                if target_event:
                    target_event.banner_image = f"/static/uploads/{filename}"
        
        # Xử lý upload ảnh QR group tùy chỉnh
        if group_qr_file and group_qr_file.filename:
            ext = os.path.splitext(group_qr_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif"]:
                filename = f"group_qr_{int(time.time())}{ext}"
                upload_dir = "static/uploads"
                os.makedirs(upload_dir, exist_ok=True)
                file_path = os.path.join(upload_dir, filename)
                
                # Lưu file ảnh mới
                with open(file_path, "wb") as f:
                    content = await group_qr_file.read()
                    f.write(content)
                
                # Xóa file cũ của target_event (nếu có) hoặc config chung để giải phóng dung lượng
                if target_event and target_event.rules_group_qr:
                    old_path = target_event.rules_group_qr.lstrip("/")
                    if os.path.exists(old_path) and "static/uploads/" in old_path:
                        try:
                            os.remove(old_path)
                        except Exception as ex:
                            print(f"Error removing old event QR file: {ex}")
                else:
                    old_qr = db.query(Config).filter(Config.key == "rules_group_qr").first()
                    if old_qr and old_qr.value:
                        old_path = old_qr.value.lstrip("/")
                        if os.path.exists(old_path) and "static/uploads/" in old_path:
                            try:
                                os.remove(old_path)
                            except Exception as ex:
                                print(f"Error removing old QR file: {ex}")
                
                # Lưu đường dẫn vào database
                update_config(db, "rules_group_qr", f"/static/uploads/{filename}")
                if target_event:
                    target_event.rules_group_qr = f"/static/uploads/{filename}"
                    
        # Xử lý upload ảnh QR Group Zalo tùy chỉnh
        if zalo_group_qr_file and zalo_group_qr_file.filename:
            ext = os.path.splitext(zalo_group_qr_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif"]:
                filename = f"zalo_group_qr_{int(time.time())}{ext}"
                upload_dir = "static/uploads"
                os.makedirs(upload_dir, exist_ok=True)
                file_path = os.path.join(upload_dir, filename)
                
                with open(file_path, "wb") as f:
                    content = await zalo_group_qr_file.read()
                    f.write(content)
                
                # Xóa file Zalo QR cũ
                old_zalo_qr = db.query(Config).filter(Config.key == "zalo_group_qr").first()
                if old_zalo_qr and old_zalo_qr.value:
                    old_path = old_zalo_qr.value.lstrip("/")
                    if os.path.exists(old_path) and "static/uploads/" in old_path:
                        try:
                            os.remove(old_path)
                        except Exception as ex:
                            print(f"Error removing old Zalo QR file: {ex}")
                            
                update_config(db, "zalo_group_qr", f"/static/uploads/{filename}")
        
        # Cập nhật quy tắc gian lận
        update_config(db, "rule_run_pace_min", rule_run_pace_min)
        update_config(db, "rule_run_pace_max", rule_run_pace_max)
        update_config(db, "rule_run_elev_ratio", rule_run_elev_ratio)
        update_config(db, "rule_ride_pace_min", rule_ride_pace_min)
        update_config(db, "rule_ride_pace_max", rule_ride_pace_max)
        update_config(db, "rule_ride_elev_ratio", rule_ride_elev_ratio)
        update_config(db, "rule_walk_pace_min", rule_walk_pace_min)
        update_config(db, "rule_walk_pace_max", rule_walk_pace_max)
        update_config(db, "rule_walk_elev_ratio", rule_walk_elev_ratio)

        # Cập nhật cấu hình hiển thị cột của BXH Cá nhân
        form_data = await request.form()
        show_col_gender = "true" if form_data.get("show_col_gender") == "on" else "false"
        show_col_dept = "true" if form_data.get("show_col_dept") == "on" else "false"
        show_col_dist = "true" if form_data.get("show_col_dist") == "on" else "false"
        show_col_time = "true" if form_data.get("show_col_time") == "on" else "false"
        show_col_award = "true" if form_data.get("show_col_award") == "on" else "false"
        
        update_config(db, "show_col_gender", show_col_gender)
        update_config(db, "show_col_dept", show_col_dept)
        update_config(db, "show_col_dist", show_col_dist)
        update_config(db, "show_col_time", show_col_time)
        update_config(db, "show_col_award", show_col_award)

        if old_val != sync_interval_hours:
            start_scheduler()

        return RedirectResponse("/admin?success=Cap nhat cau hinh thanh cong#tab-config", status_code=303)
    except Exception as e:
        return RedirectResponse(f"/admin?error=Loi khi luu cau hinh: {str(e)}#tab-config", status_code=303)

@app.post("/admin/config/avatar-frame")
async def update_avatar_frame(
    request: Request,
    global_avatar_frame: UploadFile = File(...),
    frame_remove_bg: str = Form("false"),
    db: Session = Depends(get_db)
):
    """API upload khung viền avatar chung hệ thống (nằm trên Form độc lập)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    if not global_avatar_frame or not global_avatar_frame.filename:
        return RedirectResponse("/admin?error=Vui long chon file khung vien#tab-config", status_code=303)
        
    try:
        ext = os.path.splitext(global_avatar_frame.filename)[1].lower()
        if ext not in [".png", ".jpg", ".jpeg", ".webp"]:
            return RedirectResponse("/admin?error=Dinh dang anh khong hop le (ho tro PNG, JPG, WEBP)#tab-config", status_code=303)
            
        # Đọc nội dung file ảnh tải lên
        content = await global_avatar_frame.read()
        
        # Nếu được yêu cầu tự động tách nền bằng AI (rìa ngoài)
        if frame_remove_bg in ["on", "true"]:
            try:
                from rembg import remove
                content = remove(content)
                ext = ".png"
            except Exception as rembg_ex:
                print(f"Error removing bg for frame: {rembg_ex}")
                
        # 1. Lưu file ảnh gốc chưa đục lỗ lòng trong (Raw) trước để dùng cho đục lỗ động ở client
        timestamp = int(time.time())
        filename_raw = f"frame_raw_{timestamp}{ext}"
        upload_dir = "static/uploads"
        os.makedirs(upload_dir, exist_ok=True)
        file_path_raw = os.path.join(upload_dir, filename_raw)
        
        with open(file_path_raw, "wb") as f:
            f.write(content)
            
        # Xóa file raw cũ nếu có
        old_frame_raw = db.query(Config).filter(Config.key == "global_avatar_frame_raw").first()
        if old_frame_raw and old_frame_raw.value:
            old_path_raw = old_frame_raw.value.lstrip("/")
            if os.path.exists(old_path_raw) and "static/uploads/" in old_path_raw:
                try:
                    if old_path_raw != "static/uploads/frame_raw.png":
                        os.remove(old_path_raw)
                except Exception as ex:
                    print(f"Error removing old global raw frame file: {ex}")
                    
        new_frame_raw_url = f"/static/uploads/{filename_raw}"
        update_config(db, "global_avatar_frame_raw", new_frame_raw_url)
        
        # Đồng thời copy đè vào static/uploads/frame_raw.png làm mặc định
        try:
            import shutil
            shutil.copyfile(file_path_raw, "static/uploads/frame_raw.png")
        except Exception as ex:
            print(f"Error copying to default frame_raw.png: {ex}")

        # 2. Đục lỗ lòng trong tĩnh mặc định (scale=0.65) làm fallback tương thích ngược
        content_punched = content
        try:
            from io import BytesIO
            from PIL import Image
            img = Image.open(BytesIO(content))
            processed_img = duc_lo_frame_neu_duc(
                img, 
                scale=0.65, 
                offset_x=0.0, 
                offset_y=0.0
            )
            out_buf = BytesIO()
            processed_img.save(out_buf, format="PNG")
            content_punched = out_buf.getvalue()
            ext = ".png" # Định dạng PNG hỗ trợ kênh trong suốt
        except Exception as img_ex:
            print(f"Error checking/punching hole for fallback frame: {img_ex}")
            
        filename_punched = f"frame_{timestamp}{ext}"
        file_path_punched = os.path.join(upload_dir, filename_punched)
        
        with open(file_path_punched, "wb") as f:
            f.write(content_punched)
            
        # Xóa file đục lỗ cũ nếu có
        old_frame = db.query(Config).filter(Config.key == "global_avatar_frame").first()
        if old_frame and old_frame.value:
            old_path = old_frame.value.lstrip("/")
            if os.path.exists(old_path) and "static/uploads/" in old_path:
                try:
                    if old_path != "static/uploads/frame.png":
                        os.remove(old_path)
                except Exception as ex:
                    print(f"Error removing old global frame file: {ex}")
                    
        new_frame_url = f"/static/uploads/{filename_punched}"
        update_config(db, "global_avatar_frame", new_frame_url)
        
        # Đồng thời copy đè vào static/uploads/frame.png
        try:
            shutil.copyfile(file_path_punched, "static/uploads/frame.png")
        except Exception as ex:
            print(f"Error copying to default frame.png: {ex}")
            
        db.commit()
        return RedirectResponse("/admin?success=Cap nhat khung vien avatar thanh cong#tab-config", status_code=303)
    except Exception as e:
        db.rollback()
        print(f"Error updating avatar frame: {e}")
        return RedirectResponse(f"/admin?error=Loi khi luu khung vien: {str(e)}#tab-config", status_code=303)

@app.get("/admin/api/competition-rules/{event_id}")
def api_get_competition_rules(event_id: str, request: Request, db: Session = Depends(get_db)):
    """API lấy thông tin cấu hình quy chế & banner của một giải đấu cụ thể (hoặc mặc định)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    configs = get_config_dict(db)
    
    # Nếu là giải đấu mặc định (đang hoạt động) hoặc "active"
    if event_id == "active":
        # Ưu tiên lấy QR code từ giải đấu đang hoạt động
        active_event = db.query(CompetitionEvent).filter(
            CompetitionEvent.is_active == True,
            CompetitionEvent.id != 1
        ).order_by(CompetitionEvent.id.desc()).first()
        
        group_qr = configs.get("rules_group_qr", "")
        if active_event and active_event.rules_group_qr:
            group_qr = active_event.rules_group_qr
            
        return JSONResponse(content={
            "title": configs.get("rules_title", ""),
            "rules_description": configs.get("rules_description", ""),
            "rules_banner_text": configs.get("rules_banner_text", ""),
            "rules_general_text": configs.get("rules_general_text", ""),
            "banner_image": configs.get("rules_banner_image", ""),
            "rules_version": configs.get("rules_version", ""),
            "rules_banner_mode": configs.get("rules_banner_mode", "version"),
            "rules_banner_reset_days": configs.get("rules_banner_reset_days", "1"),
            "rules_group_qr": group_qr,
            "strava_club_id": (active_event.strava_club_id if active_event else "") or configs.get("strava_club_id", "")
        })
        
    try:
        eid = int(event_id)
        comp = db.query(CompetitionEvent).filter(CompetitionEvent.id == eid).first()
        if not comp:
            return JSONResponse(status_code=404, content={"error": "Không tìm thấy giải đấu"})
            
        return JSONResponse(content={
            "title": comp.title or "",
            "rules_description": comp.rules_description or "",
            "rules_banner_text": comp.rules_banner_text or "",
            "rules_general_text": comp.rules_general_text or "",
            "banner_image": comp.banner_image or "",
            "rules_version": configs.get("rules_version", ""),
            "rules_banner_mode": configs.get("rules_banner_mode", "version"),
            "rules_banner_reset_days": configs.get("rules_banner_reset_days", "1"),
            "rules_group_qr": comp.rules_group_qr or configs.get("rules_group_qr", ""),
            "strava_club_id": comp.strava_club_id or configs.get("strava_club_id", "")
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.post("/admin/security")
def update_admin_security(
    request: Request,
    new_username: str = Form(...),
    new_password: str = Form(...),
    db: Session = Depends(get_db)
):
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    new_username = new_username.strip()
    if not new_username or not new_password.strip():
        return RedirectResponse("/admin?error=Tên đăng nhập hoặc mật khẩu không hợp lệ", status_code=303)
        
    try:
        update_config(db, "admin_username", new_username)
        update_config(db, "admin_password_hash", hash_password(new_password))
        revoke_all_admin_sessions(db)
        
        # Buộc đăng xuất và vô hiệu hóa tất cả session phía server.
        response = RedirectResponse("/admin?success=Cập nhật tài khoản Admin thành công. Vui lòng đăng nhập lại.", status_code=303)
        response.delete_cookie(key=COOKIE_NAME)
        return response
    except Exception as e:
        return RedirectResponse(f"/admin?error=Lỗi cập nhật tài khoản: {str(e)}", status_code=303)

@app.get("/connect-existing", response_class=HTMLResponse)
def connect_existing_page(request: Request, error: Optional[str] = None, db: Session = Depends(get_db)):
    """Trang xác minh/liên kết Strava cho VĐV đã đăng ký từ trước."""
    configs = get_config_dict(db)
    # Hiển thị toàn bộ VĐV hoạt động để người dùng cũ có thể xác minh lại và nhận phiên sở hữu.
    athletes = db.query(Athlete).filter(Athlete.is_active == True).order_by(Athlete.full_name).all()
    return templates.TemplateResponse(
        request=request,
        name="connect_existing.html",
        context={"configs": configs, "athletes": athletes, "error": error},
    )


@app.post("/connect-existing")
def connect_existing_athlete(
    request: Request,
    athlete_id: int = Form(...),
    db: Session = Depends(get_db),
):
    """Bắt đầu quy trình OAuth an toàn cho VĐV đã có trong hệ thống."""
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id, Athlete.is_active == True).first()
    if not athlete:
        return RedirectResponse("/connect-existing?error=Không tìm thấy VĐV", status_code=303)
    return RedirectResponse(f"/connect-existing/start/{athlete_id}", status_code=303)


@app.get("/connect-existing/start/{athlete_id}")
def start_existing_athlete_oauth(
    athlete_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Sinh signed state + browser nonce rồi chuyển sang Strava OAuth."""
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id, Athlete.is_active == True).first()
    if not athlete:
        return RedirectResponse("/connect-existing?error=Không tìm thấy VĐV", status_code=303)

    client_id, client_secret, app_url = get_effective_strava_config(request, db)
    if not client_id:
        return RedirectResponse("/connect-existing?error=Hệ thống chưa cấu hình Strava Client ID", status_code=303)

    import urllib.parse
    redirect_uri = f"{app_url}/exchange_user_token"
    state, nonce = create_oauth_state(db, "athlete_strava", str(athlete.id))
    auth_url = "https://www.strava.com/oauth/authorize?" + urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": "activity:read_all,profile:read_all",
        "approval_prompt": "force",
        "state": state,
    })
    response = RedirectResponse(auth_url, status_code=303)
    return _set_oauth_nonce_cookie(response, request, nonce)


@app.get("/exchange_user_token")
def exchange_user_token(
    request: Request,
    code: str = None,
    state: str = None,
    scope: Optional[str] = None,
    error: str = None,
    db: Session = Depends(get_db),
):
    """Callback OAuth VĐV: xác minh state, browser nonce và Strava identity trước khi ghi token."""
    import urllib.parse

    if error:
        encoded = urllib.parse.quote(f"Lỗi ủy quyền từ Strava: {error}")
        return RedirectResponse(f"/connect-existing?error={encoded}", status_code=303)
    if not code or not state:
        return RedirectResponse("/connect-existing?error=Thông tin xác thực không hợp lệ", status_code=303)

    subject = verify_oauth_state(request, db, state, "athlete_strava")
    if not subject:
        return RedirectResponse("/connect-existing?error=Phiên xác thực OAuth không hợp lệ hoặc đã hết hạn. Vui lòng thử lại.", status_code=303)
    try:
        athlete_id = int(subject)
    except (TypeError, ValueError):
        return RedirectResponse("/connect-existing?error=ID vận động viên không hợp lệ", status_code=303)

    granted_scopes = [x.strip().lower() for x in (scope or "").split(",") if x.strip()]
    if "activity:read_all" not in granted_scopes and "activity:read" not in granted_scopes:
        msg = "Bạn chưa cấp quyền đọc hoạt động Strava. Vui lòng liên kết lại và chấp nhận quyền activity:read_all."
        return RedirectResponse(f"/connect-existing?error={urllib.parse.quote(msg)}", status_code=303)

    athlete = db.query(Athlete).filter(Athlete.id == athlete_id, Athlete.is_active == True).first()
    if not athlete:
        return RedirectResponse("/connect-existing?error=Vận động viên không tồn tại", status_code=303)

    client_id, client_secret, app_url = get_effective_strava_config(request, db)
    try:
        token_response = requests.post("https://www.strava.com/oauth/token", data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
        }, timeout=10)
        token_response.raise_for_status()
        token_data = token_response.json()
        strava_data = token_data.get("athlete") or {}
        incoming_id = str(strava_data.get("id") or "").strip()

        if not incoming_id:
            raise ValueError("Strava không trả về Athlete ID để xác minh tài khoản.")

        conflict = db.query(Athlete).filter(
            Athlete.strava_athlete_id == incoming_id,
            Athlete.id != athlete.id,
        ).first()
        if conflict:
            if not conflict.strava_refresh_token:
                # Tài khoản conflict này chưa từng xác minh OAuth cá nhân (ID chỉ do bot Scraper gán phỏng đoán).
                # Ta giải phóng ID này để ưu tiên cho VĐV vừa hoàn tất xác thực OAuth thật.
                print(f"OAuth Notice: Releasing unverified strava_athlete_id {incoming_id} from athlete {conflict.full_name} (ID {conflict.id}) to true owner {athlete.full_name} (ID {athlete.id})")
                conflict.strava_athlete_id = None
                db.commit()
            else:
                msg = "Tài khoản Strava này đã được liên kết với một VĐV khác. Vui lòng liên hệ Admin để xử lý."
                response = RedirectResponse(f"/connect-existing?error={urllib.parse.quote(msg)}", status_code=303)
                response.delete_cookie(OAUTH_NONCE_COOKIE)
                return response

        if not _strava_identity_matches(athlete, strava_data):
            msg = "Tài khoản Strava vừa xác thực không khớp với hồ sơ VĐV đã chọn. Hệ thống không thay đổi dữ liệu."
            response = RedirectResponse(f"/connect-existing?error={urllib.parse.quote(msg)}", status_code=303)
            response.delete_cookie(OAUTH_NONCE_COOKIE)
            return response

        # Chỉ ghi token sau khi toàn bộ bước xác minh thành công.
        access_token = (token_data.get("access_token") or "").strip()
        refresh_token = (token_data.get("refresh_token") or "").strip()
        if not refresh_token:
            raise ValueError("Strava không trả về refresh_token hợp lệ.")

        athlete.strava_access_token = access_token
        athlete.strava_refresh_token = refresh_token
        athlete.strava_expires_at = str(token_data.get("expires_at") or "")
        athlete.strava_athlete_id = incoming_id

        firstname = strava_data.get("firstname") or ""
        lastname = strava_data.get("lastname") or ""
        full_strava_name = f"{firstname} {lastname}".strip()
        if full_strava_name:
            existing_aliases = [x.strip() for x in (athlete.strava_name or "").split(",") if x.strip()]
            if full_strava_name not in existing_aliases:
                existing_aliases.append(full_strava_name)
            athlete.strava_name = ", ".join(existing_aliases) if existing_aliases else full_strava_name

        profile_url = strava_data.get("profile")
        if profile_url and "avatar/athlete" not in profile_url:
            athlete.avatar_url = profile_url
        db.commit()

        # Sau khi xác minh Strava thành công mới được phép nhận các activity cũ
        # chưa gán theo tên/ID, tránh việc chiếm activity chỉ bằng cách nhập tên.
        try:
            link_unlinked_activities(db, athlete)
        except Exception as link_err:
            db.rollback()
            print(f"Warning: could not link historical activities for athlete {athlete.id}: {link_err}")

        sync_res = None
        try:
            from backend.sync_engine import sync_single_athlete_all_events
            sync_res = sync_single_athlete_all_events(db, athlete)
        except Exception as sync_err:
            print(f"Error triggering instant sync for athlete {athlete.id}: {sync_err}")
            sync_res = {"status": "error", "error": str(sync_err)}

        try:
            db.refresh(athlete)
        except Exception:
            pass

        sync_err_msg = sync_res.get("error") if isinstance(sync_res, dict) else None
        if not athlete.strava_refresh_token:
            warn_txt = (
                f"Liên kết Strava đã bị hủy trong quá trình kiểm tra quyền: {sync_err_msg}"
                if sync_err_msg
                else "Liên kết Strava không duy trì được refresh_token. Vui lòng thử liên kết lại và tick đầy đủ quyền activity:read_all."
            )
            redirect_url = f"/profile/{athlete.id}?warning={urllib.parse.quote(warn_txt)}"
        elif sync_err_msg:
            redirect_url = (
                f"/profile/{athlete.id}?success={urllib.parse.quote('Đã xác minh và liên kết tài khoản Strava thành công!')}"
                f"&warning={urllib.parse.quote(f'Chưa đồng bộ được hoạt động tức thì: {sync_err_msg}')}"
            )
        else:
            redirect_url = f"/profile/{athlete.id}?success={urllib.parse.quote('Đã xác minh và liên kết tài khoản Strava thành công!')}"

        response = RedirectResponse(redirect_url, status_code=303)
        response.delete_cookie(OAUTH_NONCE_COOKIE)
        return _set_athlete_session_cookie(response, request, db, athlete.id)
    except Exception as e:
        db.rollback()
        msg = urllib.parse.quote(f"Lỗi khi kết nối tài khoản: {str(e)}")
        response = RedirectResponse(f"/connect-existing?error={msg}", status_code=303)
        response.delete_cookie(OAUTH_NONCE_COOKIE)
        return response


@app.get("/admin/strava/connect")
def start_admin_strava_oauth(request: Request, db: Session = Depends(get_db)):
    """Bắt đầu OAuth global Strava chỉ khi Admin đang đăng nhập."""
    if not get_admin_session(request, db):
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
    client_id, client_secret, app_url = get_effective_strava_config(request, db)
    if not client_id:
        return RedirectResponse("/admin?error=Chua cau hinh Strava Client ID", status_code=303)

    redirect_uri = f"{app_url}/exchange_token"
    state, nonce = create_oauth_state(db, "admin_strava", "admin")
    import urllib.parse
    auth_url = "https://www.strava.com/oauth/authorize?" + urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "approval_prompt": "force",
        "scope": "read,activity:read_all",
        "state": state,
    })
    response = RedirectResponse(auth_url, status_code=303)
    return _set_oauth_nonce_cookie(response, request, nonce)


@app.get("/exchange_token")
def exchange_token(
    request: Request,
    code: str = None,
    state: str = None,
    error: str = None,
    db: Session = Depends(get_db),
):
    """Callback OAuth global: yêu cầu phiên Admin + signed state hợp lệ."""
    if not get_admin_session(request, db):
        return RedirectResponse("/admin?error=Phien Admin khong hop le", status_code=303)
    if error:
        return RedirectResponse(f"/admin?error=Loi xac thuc Strava: {error}", status_code=303)
    if not code or not state:
        return RedirectResponse("/admin?error=Khong co Authorization Code/State tu Strava", status_code=303)
    if verify_oauth_state(request, db, state, "admin_strava") != "admin":
        return RedirectResponse("/admin?error=OAuth state khong hop le hoac da het han", status_code=303)

    client_id, client_secret, app_url = get_effective_strava_config(request, db)
    try:
        token_response = requests.post("https://www.strava.com/oauth/token", data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
        }, timeout=10)
        token_response.raise_for_status()
        token_data = token_response.json()
        update_config(db, "strava_access_token", token_data["access_token"])
        update_config(db, "strava_refresh_token", token_data["refresh_token"])
        update_config(db, "strava_expires_at", str(token_data["expires_at"]))
        response = RedirectResponse("/admin?success=Ket noi Strava thanh cong. San sang dong bo du lieu!", status_code=303)
        response.delete_cookie(OAUTH_NONCE_COOKIE)
        return response
    except Exception as e:
        response = RedirectResponse(f"/admin?error=Loi khi trao doi code lay Token: {str(e)}", status_code=303)
        response.delete_cookie(OAUTH_NONCE_COOKIE)
        return response


def run_sync_in_background():
    try:
        res = sync_club_activities()
        if res.get("status") in ("success", "partial"):
            _deduplicate_if_sync_idle()
    except Exception as e:
        print(f"Background Sync: Error during manual sync background processing: {e}")

@app.post("/admin/sync")
def trigger_sync(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """API kích hoạt đồng bộ thủ công từ trang admin (chạy dưới nền để tránh timeout proxy)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    background_tasks.add_task(run_sync_in_background)
    
    return JSONResponse(content={
        "status": "success",
        "message": "Yêu cầu đồng bộ thủ công đã được gửi! Hệ thống đang tải dữ liệu ngầm dưới nền để tránh quá tải/timeout proxy. Vui lòng đợi khoảng 1-2 phút rồi tải lại trang để xem kết quả cập nhật."
    })

@app.post("/admin/restore-backup-data")
def restore_backup_data_endpoint(request: Request, db: Session = Depends(get_db)):
    """Khôi phục dữ liệu của giải lịch sử (ID=1) theo chính start/end date của giải."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})

    historical_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == 1).first()
    if not historical_event:
        return JSONResponse(status_code=400, content={"error": "Không tìm thấy giải lịch sử ID=1 để xác định phạm vi khôi phục."})
    historical_start = historical_event.start_date or "0001-01-01"
    historical_end = historical_event.end_date or "9999-12-31"
        
    import sqlite3
    
    # 1. Tìm tất cả các file CSDL backup và chọn file có nhiều hoạt động nhất (chứa đầy đủ dữ liệu lịch sử)
    backend_dir = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(backend_dir)
    
    db_files = []
    # Quét thư mục gốc của dự án
    for f in os.listdir(root_dir):
        if f.endswith(".db") and f != "SSO_HC.db" and f != "test_sync_grace.db":
            db_files.append(os.path.join(root_dir, f))
            
    # Quét thư mục backup riêng tư (không nằm dưới /static)
    backups_dir = get_private_backup_dir()
    if os.path.exists(backups_dir):
        for f in os.listdir(backups_dir):
            if f.endswith(".db"):
                db_files.append(os.path.join(backups_dir, f))
                
    backup_db = None
    max_historical_activities = -1
    backup_candidates = []
    
    for db_path in db_files:
        try:
            conn_test = sqlite3.connect(db_path)
            cur_test = conn_test.cursor()
            cur_test.execute(
                "SELECT COUNT(*) FROM activities WHERE event_id = ? AND activity_date >= ? AND activity_date <= ?",
                (historical_event.id, historical_start, historical_end),
            )
            count = cur_test.fetchone()[0]
            conn_test.close()
            
            backup_candidates.append((db_path, count))
            if count > max_historical_activities:
                max_historical_activities = count
                backup_db = db_path
        except Exception:
            continue
            
    if not backup_db:
        return JSONResponse(content={
            "status": "error",
            "error": "Không tìm thấy bất kỳ file CSDL backup nào trong hệ thống!"
        })
    
    # Ghi nhận thông tin backup cho response
    backup_info = {
        "selected_file": os.path.basename(backup_db),
        "historical_activities_in_backup": max_historical_activities,
        "all_backups_scanned": [{"file": os.path.basename(p), "historical_activities": c} for p, c in backup_candidates]
    }
    print(f"Restore: Selected backup '{os.path.basename(backup_db)}' with {max_historical_activities} historical activities.")
    # 2. Đọc dữ liệu backup; phạm vi khôi phục được quyết định theo ngày của giải lịch sử.
    conn_b = sqlite3.connect(backup_db)
    cur_b = conn_b.cursor()
    try:
        cur_b.execute("SELECT id, full_name, strava_name FROM athletes")
        backup_athletes = cur_b.fetchall()
        
        # Đọc tất cả đăng ký giải đấu từ bản backup để làm cơ sở khôi phục đúng giải đấu VĐV tham gia
        cur_b.execute("SELECT athlete_id, event_id FROM competition_registrations")
        backup_regs = set(cur_b.fetchall())
        
        backup_data = {}
        for a_id, name, s_name in backup_athletes:
            cur_b.execute("SELECT * FROM activities WHERE athlete_id = ?", (a_id,))
            col_names = [desc[0] for desc in cur_b.description]
            rows = cur_b.fetchall()
            backup_data[a_id] = {
                "name": name,
                "strava_name": s_name,
                "activities": [dict(zip(col_names, r)) for r in rows]
            }
    except Exception as e:
        return JSONResponse(content={
            "status": "error",
            "error": f"Lỗi khi đọc CSDL backup: {str(e)}"
        })
    finally:
        conn_b.close()
        
    # 3. Thực hiện khôi phục
    try:
        import unicodedata
        live_athletes = db.query(Athlete).all()
        
        def normalize_name(name):
            if not name:
                return ""
            import re
            # Chuyển về dạng NFC và lowercase
            name_lower = unicodedata.normalize("NFC", name).lower()
            # Khử dấu tiếng Việt
            nfkd_form = unicodedata.normalize('NFKD', name_lower)
            only_ascii = nfkd_form.encode('ASCII', 'ignore').decode("utf-8")
            # Loại bỏ tất cả ký tự không phải chữ/số (bỏ toàn bộ khoảng trắng, dấu cách đặc biệt)
            return re.sub(r'[^a-z0-9]', '', only_ascii)
            
        live_name_map = {normalize_name(ath.full_name): ath.id for ath in live_athletes}
        
        total_restored = 0
        restored_historical = 0
        
        for old_id, info in backup_data.items():
            name = info["name"]
            acts = info["activities"]
            if not acts:
                continue
                
            norm_name = normalize_name(name)
            if norm_name not in live_name_map:
                continue
                
            new_id = live_name_map[norm_name]
            
            added_regs = set()
            for act in acts:
                # Chỉ khôi phục đúng giải lịch sử và đúng khoảng start/end date cấu hình của giải.
                if act.get("event_id") != historical_event.id:
                    continue
                act_date = act.get("activity_date")
                if act_date and not (historical_start <= act_date <= historical_end):
                    continue
                    
                # Đảm bảo VĐV có đăng ký giải đấu tương ứng ở CSDL hiện tại (tạo lại nếu bị thiếu)
                reg_key = (new_id, act["event_id"])
                if reg_key not in added_regs:
                    reg_exists = db.query(CompetitionRegistration).filter(
                        CompetitionRegistration.athlete_id == new_id,
                        CompetitionRegistration.event_id == act["event_id"]
                    ).first()
                    if not reg_exists:
                        new_reg = CompetitionRegistration(
                            athlete_id=new_id,
                            event_id=act["event_id"]
                        )
                        db.add(new_reg)
                    added_regs.add(reg_key)
                    
                # Kiểm tra xem hoạt động đã tồn tại trong DB chưa
                existing = db.query(Activity).filter(Activity.id == act["id"]).first()
                if existing:
                    continue
                    
                new_act = Activity(
                    id=act["id"],
                    athlete_id=new_id,
                    event_id=act["event_id"],
                    athlete_name_raw=act["athlete_name_raw"],
                    name=act["name"],
                    type=act["type"],
                    sport_type=act["sport_type"],
                    distance_km=act["distance_km"],
                    moving_time_min=act["moving_time_min"],
                    elapsed_time_min=act["elapsed_time_min"],
                    pace_min_km=act["pace_min_km"],
                    elevation_gain_m=act["elevation_gain_m"],
                    activity_date=act["activity_date"],
                    activity_time=act["activity_time"],
                    kcal_burned=act["kcal_burned"],
                    mets_value=act["mets_value"],
                    is_suspicious=act["is_suspicious"],
                    suspicion_reason=act["suspicion_reason"],
                    distance_km_raw=act["distance_km_raw"],
                    kcal_burned_raw=act["kcal_burned_raw"],
                    multiplier=act["multiplier"]
                )
                db.add(new_act)
                total_restored += 1
                restored_historical += 1
                
        db.commit()
        
        return JSONResponse(content={
            "status": "success",
            "message": f"Khôi phục thành công {total_restored} hoạt động của giải '{historical_event.title}' trong giai đoạn {historical_start} đến {historical_end} từ backup '{os.path.basename(backup_db)}'.",
            "total_restored": total_restored,
            "restored_historical": restored_historical,
            "backup_info": backup_info
        })
    except Exception as e:
        db.rollback()
        return JSONResponse(content={
            "status": "error",
            "error": f"Lỗi trong quá trình khôi phục: {str(e)}"
        })

@app.post("/admin/upload-restore-backup")
def upload_restore_backup_endpoint(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """API tải lên file SQLite DB backup cá nhân và tiến hành khôi phục hoạt động."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})

    historical_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == 1).first()
    if not historical_event:
        return JSONResponse(status_code=400, content={"error": "Không tìm thấy giải lịch sử ID=1 để xác định phạm vi khôi phục."})
    historical_start = historical_event.start_date or "0001-01-01"
    historical_end = historical_event.end_date or "9999-12-31"
        
    if not file.filename.endswith(".db"):
        return JSONResponse(status_code=400, content={"error": "Định dạng file phải là .db"})
        
    # File restore là dữ liệu nhạy cảm: luôn lưu tạm ngoài /static, giới hạn dung lượng
    # và kiểm tra SQLite header trước khi mở.
    import secrets
    temp_dir = get_private_storage_dir("restore_temp")
    temp_path = os.path.join(temp_dir, f"restore_{secrets.token_hex(12)}.db")
    max_upload_bytes = 512 * 1024 * 1024  # 512 MiB
    
    try:
        total_bytes = 0
        header = b""
        with open(temp_path, "wb") as f:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                if not header:
                    header = chunk[:16]
                total_bytes += len(chunk)
                if total_bytes > max_upload_bytes:
                    raise ValueError("File backup vượt quá giới hạn 512 MiB.")
                f.write(chunk)
        safe_restrict_permissions(temp_path, 0o600)
        if header != b"SQLite format 3\x00":
            raise ValueError("File tải lên không có định dạng SQLite hợp lệ.")
            
        import sqlite3
        conn_b = sqlite3.connect(f"file:{temp_path}?mode=ro", uri=True, timeout=10)
        conn_b.execute("PRAGMA query_only=ON")
        cur_b = conn_b.cursor()
        
        # Đọc dữ liệu từ file tạm
        try:
            cur_b.execute("SELECT id, full_name, strava_name FROM athletes")
            backup_athletes = cur_b.fetchall()
            
            backup_data = {}
            for a_id, name, s_name in backup_athletes:
                cur_b.execute("SELECT * FROM activities WHERE athlete_id = ?", (a_id,))
                col_names = [desc[0] for desc in cur_b.description]
                rows = cur_b.fetchall()
                backup_data[a_id] = {
                    "name": name,
                    "strava_name": s_name,
                    "activities": [dict(zip(col_names, r)) for r in rows]
                }
        except Exception as e:
            return JSONResponse(content={
                "status": "error",
                "error": f"Tệp tải lên không hợp lệ hoặc thiếu cấu trúc CSDL giải chạy: {str(e)}"
            })
        finally:
            conn_b.close()
            
        # Thực hiện khôi phục vào CSDL live
        import unicodedata
        live_athletes = db.query(Athlete).all()
        
        def normalize_name(name):
            if not name:
                return ""
            import re
            # Chuyển về dạng NFC và lowercase
            name_lower = unicodedata.normalize("NFC", name).lower()
            # Khử dấu tiếng Việt
            nfkd_form = unicodedata.normalize('NFKD', name_lower)
            only_ascii = nfkd_form.encode('ASCII', 'ignore').decode("utf-8")
            # Loại bỏ tất cả ký tự không phải chữ/số (bỏ toàn bộ khoảng trắng, dấu cách đặc biệt)
            return re.sub(r'[^a-z0-9]', '', only_ascii)
            
        live_name_map = {normalize_name(ath.full_name): ath.id for ath in live_athletes}
        
        total_restored = 0
        restored_historical = 0
        
        for old_id, info in backup_data.items():
            name = info["name"]
            acts = info["activities"]
            if not acts:
                continue
                
            norm_name = normalize_name(name)
            if norm_name not in live_name_map:
                continue
                
            new_id = live_name_map[norm_name]
            
            added_regs = set()
            for act in acts:
                if act.get("event_id") != historical_event.id:
                    continue
                act_date = act.get("activity_date")
                if act_date and not (historical_start <= act_date <= historical_end):
                    continue
                    
                reg_key = (new_id, act["event_id"])
                if reg_key not in added_regs:
                    reg_exists = db.query(CompetitionRegistration).filter(
                        CompetitionRegistration.athlete_id == new_id,
                        CompetitionRegistration.event_id == act["event_id"]
                    ).first()
                    if not reg_exists:
                        new_reg = CompetitionRegistration(
                            athlete_id=new_id,
                            event_id=act["event_id"]
                        )
                        db.add(new_reg)
                    added_regs.add(reg_key)
                    
                # Kiểm tra hoạt động tồn tại
                existing = db.query(Activity).filter(Activity.id == act["id"]).first()
                if existing:
                    continue
                    
                new_act = Activity(
                    id=act["id"],
                    athlete_id=new_id,
                    event_id=act["event_id"],
                    athlete_name_raw=act["athlete_name_raw"],
                    name=act["name"],
                    type=act["type"],
                    sport_type=act["sport_type"],
                    distance_km=act["distance_km"],
                    moving_time_min=act["moving_time_min"],
                    elapsed_time_min=act["elapsed_time_min"],
                    pace_min_km=act["pace_min_km"],
                    elevation_gain_m=act["elevation_gain_m"],
                    activity_date=act["activity_date"],
                    activity_time=act["activity_time"],
                    kcal_burned=act["kcal_burned"],
                    mets_value=act["mets_value"],
                    is_suspicious=act["is_suspicious"],
                    suspicion_reason=act["suspicion_reason"],
                    distance_km_raw=act["distance_km_raw"],
                    kcal_burned_raw=act["kcal_burned_raw"],
                    multiplier=act["multiplier"]
                )
                db.add(new_act)
                total_restored += 1
                restored_historical += 1
                    
        db.commit()
        
        return JSONResponse(content={
            "status": "success",
            "message": f"Khôi phục thành công {total_restored} hoạt động của giải '{historical_event.title}' trong giai đoạn {historical_start} đến {historical_end} từ tệp '{file.filename}'.",
            "total_restored": total_restored,
            "restored_historical": restored_historical
        })
    except Exception as e:
        db.rollback()
        return JSONResponse(content={
            "status": "error",
            "error": f"Lỗi trong quá trình khôi phục: {str(e)}"
        })
    finally:
        # Xóa file tạm
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass

_force_sync_lock = __import__("threading").Lock()
_force_sync_state = {
    "running": False,
    "status": "idle",
    "started_at": None,
    "finished_at": None,
    "total": 0,
    "processed": 0,
    "success_count": 0,
    "failed_count": 0,
    "message": "",
    "error": None,
}


def _snapshot_force_sync_state() -> dict:
    with _force_sync_lock:
        return dict(_force_sync_state)


def _run_force_sync_all_athletes_job() -> None:
    from backend.sync_engine import sync_single_athlete_all_events

    def _work():
        job_db = SessionLocal()
        try:
            athletes = job_db.query(Athlete).filter(Athlete.strava_refresh_token != None).all()
            total = len(athletes)
            with _force_sync_lock:
                _force_sync_state["total"] = total

            success_count = 0
            failed_count = 0
            for idx, athlete in enumerate(athletes, 1):
                try:
                    sync_single_athlete_all_events(job_db, athlete)
                    success_count += 1
                except Exception as athlete_err:
                    job_db.rollback()
                    failed_count += 1
                    print(f"Force Sync Admin: Error syncing {athlete.full_name}: {athlete_err}")
                with _force_sync_lock:
                    _force_sync_state["processed"] = idx
                    _force_sync_state["success_count"] = success_count
                    _force_sync_state["failed_count"] = failed_count
                if idx < total:
                    time.sleep(0.5)
            return {
                "total": total,
                "success_count": success_count,
                "failed_count": failed_count,
            }
        finally:
            job_db.close()

    try:
        acquired, result = run_serialized_maintenance(_work)
        with _force_sync_lock:
            _force_sync_state["running"] = False
            _force_sync_state["finished_at"] = int(time.time())
            if not acquired:
                _force_sync_state["status"] = "busy"
                _force_sync_state["error"] = "Đang có tiến trình đồng bộ khác đang chạy. Vui lòng thử lại sau."
                _force_sync_state["message"] = ""
            else:
                res = result or {}
                total = res.get("total", 0)
                ok = res.get("success_count", 0)
                _force_sync_state["status"] = "success"
                _force_sync_state["error"] = None
                _force_sync_state["message"] = (
                    f"Đã quét và đồng bộ lại thành công cho {ok}/{total} VĐV đã liên kết. "
                    "Các hoạt động bị gán nhầm đã được chuyển về đúng chủ sở hữu."
                )
    except Exception as exc:
        with _force_sync_lock:
            _force_sync_state["running"] = False
            _force_sync_state["finished_at"] = int(time.time())
            _force_sync_state["status"] = "error"
            _force_sync_state["error"] = f"Lỗi hệ thống: {exc}"
            _force_sync_state["message"] = ""


@app.get("/admin/force-sync-all-athletes/status")
def force_sync_all_athletes_status(request: Request, db: Session = Depends(get_db)):
    """Trả về trạng thái tiến trình quét đồng bộ toàn bộ VĐV chạy nền."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
    return JSONResponse(content=_snapshot_force_sync_state())


@app.post("/admin/force-sync-all-athletes")
def force_sync_all_athletes_endpoint(request: Request, db: Session = Depends(get_db)):
    """Khởi chạy quét đồng bộ lại toàn bộ VĐV ở chế độ nền có khóa tuần tự."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})

    with _force_sync_lock:
        if _force_sync_state["running"]:
            return JSONResponse(
                status_code=409,
                content={"status": "busy", "error": "Tiến trình quét đồng bộ VĐV đang chạy.", **_force_sync_state},
            )
        _force_sync_state.update({
            "running": True,
            "status": "running",
            "started_at": int(time.time()),
            "finished_at": None,
            "total": db.query(Athlete).filter(Athlete.strava_refresh_token != None).count(),
            "processed": 0,
            "success_count": 0,
            "failed_count": 0,
            "message": "Đang bắt đầu quét và đồng bộ lại toàn bộ VĐV...",
            "error": None,
        })

    import threading
    threading.Thread(target=_run_force_sync_all_athletes_job, daemon=True).start()
    return JSONResponse(
        status_code=202,
        content={
            **_snapshot_force_sync_state(),
            "status": "started",
            "message": "Đã bắt đầu quét và đồng bộ lại toàn bộ VĐV ở chế độ nền.",
        },
    )

@app.post("/admin/fix-timezone")
def fix_timezone_endpoint(request: Request, db: Session = Depends(get_db)):
    """API sửa đổi múi giờ UTC -> GMT+7 cho các hoạt động bị lệch."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    import datetime
    from backend.calculations import get_mets_value, calculate_kcal, get_multiplier_for_date
    from backend.sync_engine import convert_utc_to_gmt7
    
    # 1. Tìm các hoạt động cần sửa
    acts = db.query(Activity).filter(
        Activity.activity_date >= "2026-06-15",
        ~Activity.athlete_name_raw.in_(["David Schultz", "Rhiannon Bailey", "Jason Reckelhoff"])
    ).all()
    
    fixed_count = 0
    for a in acts:
        # Chỉ sửa các hoạt động do Scraper cào về (ID dạng băm SHA256 dài 64 ký tự)
        # Loại bỏ hoàn toàn các hoạt động đồng bộ bằng API Club cũ (ID số nguyên Strava ngắn)
        if len(str(a.id)) != 64:
            continue
            
        name_lower = (a.name or "").lower()
        time_str = a.activity_time
        if not time_str:
            continue
            
        try:
            h, m = map(int, time_str.split(":"))
        except ValueError:
            continue
            
        is_mismatch = False
        if ("sáng" in name_lower or "morning" in name_lower or "trưa" in name_lower or "lunch" in name_lower or "bơi" in name_lower or "walk" in name_lower or "run" in name_lower or "workout" in name_lower):
            if (17 <= h <= 23) or (0 <= h <= 4):
                is_mismatch = True
                
        if a.athlete_name_raw == "TRINH BUI VAN" and time_str == "02:58":
            is_mismatch = True
            
        if is_mismatch:
            # Cộng 7 tiếng
            old_dt_str = f"{a.activity_date} {time_str}:00"
            try:
                dt = datetime.datetime.strptime(old_dt_str, "%Y-%m-%d %H:%M:%S")
                dt_gmt7 = dt + datetime.timedelta(hours=7)
                new_date_str = dt_gmt7.strftime("%Y-%m-%d")
                new_time_str = dt_gmt7.strftime("%H:%M")
                
                a.activity_date = new_date_str
                a.activity_time = new_time_str
                
                athlete = db.query(Athlete).filter(Athlete.id == a.athlete_id).first()
                weight = athlete.weight if athlete else 60.0
                speed_kmh = 0.0
                if a.moving_time_min > 0:
                    speed_kmh = a.distance_km / (a.moving_time_min / 60.0)
                    
                mets_value = get_mets_value(a.sport_type, speed_kmh, db, a.distance_km, a.elevation_gain_m, event_id=a.event_id)
                a.mets_value = mets_value
                
                mult = get_multiplier_for_date(new_date_str, a.event_id, db)
                a.multiplier = mult
                
                if a.athlete_id is not None:
                    a.kcal_burned = calculate_kcal(mets_value, weight, a.moving_time_min, a.elevation_gain_m, a.sport_type, multiplier=mult)
                
                fixed_count += 1
            except Exception as e:
                print(f"Fix Timezone: Error fixing activity {a.id}: {e}")
                
    if fixed_count > 0:
        try:
            db.commit()
            return JSONResponse(content={"status": "success", "message": f"Sửa lệch múi giờ thành công cho {fixed_count} hoạt động."})
        except Exception as commit_err:
            db.rollback()
            return JSONResponse(status_code=500, content={"error": f"Lỗi lưu CSDL: {str(commit_err)}"})
            
    return JSONResponse(content={"status": "success", "message": "Không phát hiện hoạt động nào bị lệch múi giờ."})

@app.post("/admin/unlink-mismatched-athletes")
def unlink_mismatched_athletes(request: Request, db: Session = Depends(get_db)):
    """API quét và hủy liên kết Strava cho những VĐV có token không trùng khớp/không hợp lệ với ID/Secret hiện tại."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập quyền Admin"})
        
    configs = get_config_dict(db)
    client_id = configs.get("strava_client_id")
    client_secret = configs.get("strava_client_secret")
    
    if not client_id or not client_secret:
        return JSONResponse(status_code=400, content={"error": "Chưa cấu hình Client ID hoặc Client Secret trong hệ thống."})
        
    athletes = db.query(Athlete).filter(
        Athlete.strava_refresh_token != None,
        Athlete.strava_refresh_token != ""
    ).all()
    
    checked = 0
    unlinked = 0
    kept = 0
    
    for ath in athletes:
        checked += 1
        try:
            res = requests.post("https://www.strava.com/oauth/token", data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": ath.strava_refresh_token
            }, timeout=8)
            
            # Nếu trả về 400 Bad Request hoặc 401 Unauthorized, nghĩa là Client ID/Secret không khớp hoặc bị hết hiệu lực
            if res.status_code in [400, 401]:
                ath.strava_access_token = None
                ath.strava_refresh_token = None
                ath.strava_expires_at = None
                ath.strava_athlete_id = None
                unlinked += 1
            elif res.status_code == 200:
                # Cập nhật luôn token mới nếu thành công
                token_data = res.json()
                ath.strava_access_token = token_data.get("access_token")
                ath.strava_refresh_token = token_data.get("refresh_token")
                ath.strava_expires_at = str(token_data.get("expires_at"))
                kept += 1
            else:
                # Các lỗi khác (ví dụ: 429 rate limit, 500,...) giữ nguyên để tránh hủy nhầm khi Strava lỗi mạng
                kept += 1
        except Exception as e:
            print(f"Verify token error for {ath.full_name}: {e}")
            kept += 1
            
    try:
        db.commit()
        return JSONResponse(content={
            "status": "success",
            "message": f"Đã quét xong {checked} VĐV. Giữ lại {kept} VĐV hợp lệ. Đã hủy liên kết {unlinked} VĐV có token không trùng khớp với API hiện tại."
        })
    except Exception as commit_err:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi lưu CSDL: {str(commit_err)}"})

@app.post("/admin/cleanup-old-numeric-ids")
def cleanup_old_numeric_ids_endpoint(request: Request, db: Session = Depends(get_db)):
    """API dọn dẹp các hoạt động có ID số thuần túy cũ (chỉ dành cho Admin)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    try:
        to_delete = []
        
        # 1. Tìm các hoạt động dùng ID số cũ (từ đợt quét lỗi trước)
        all_acts = db.query(Activity).all()
        for act in all_acts:
            if act.id.isdigit() and len(act.id) < 25:
                to_delete.append(act.id)
                
        # 2. Tìm các hoạt động nằm ngoài khoảng thời gian diễn ra của giải đấu đang hoạt động
        out_of_bounds_acts = db.query(Activity).join(
            CompetitionEvent,
            Activity.event_id == CompetitionEvent.id
        ).filter(
            CompetitionEvent.is_active == True,
            (Activity.activity_date < CompetitionEvent.start_date) |
            ((CompetitionEvent.end_date != None) & (Activity.activity_date > CompetitionEvent.end_date))
        ).all()
        
        for act in out_of_bounds_acts:
            if act.id not in to_delete:
                to_delete.append(act.id)
                
        if to_delete:
            import json
            import os
            backup_file = get_private_audit_log_path()
            os.makedirs(os.path.dirname(backup_file), exist_ok=True)
            
            # Ghi log backup trước khi xóa
            with open(backup_file, "a", encoding="utf-8") as f:
                for act_id in to_delete:
                    act_item = db.query(Activity).filter(Activity.id == act_id).first()
                    if act_item:
                        act_dict = {
                            "id": act_item.id,
                            "athlete_id": act_item.athlete_id,
                            "event_id": act_item.event_id,
                            "athlete_name_raw": act_item.athlete_name_raw,
                            "name": act_item.name,
                            "type": act_item.type,
                            "sport_type": act_item.sport_type,
                            "distance_km": act_item.distance_km,
                            "moving_time_min": act_item.moving_time_min,
                            "elapsed_time_min": act_item.elapsed_time_min,
                            "pace_min_km": act_item.pace_min_km,
                            "elevation_gain_m": act_item.elevation_gain_m,
                            "activity_date": act_item.activity_date,
                            "activity_time": act_item.activity_time,
                            "kcal_burned": act_item.kcal_burned,
                            "mets_value": act_item.mets_value,
                            "is_suspicious": act_item.is_suspicious,
                            "suspicion_reason": act_item.suspicion_reason,
                            "distance_km_raw": act_item.distance_km_raw,
                            "kcal_burned_raw": act_item.kcal_burned_raw,
                            "multiplier": act_item.multiplier,
                            "backup_time": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                            "reason": "Dọn dẹp ID số cũ hoặc ngoài khoảng thời gian giải đấu"
                        }
                        f.write(json.dumps(act_dict, ensure_ascii=False) + "\n")
            
            # Xóa các hoạt động khỏi DB
            db.query(Activity).filter(Activity.id.in_(to_delete)).delete(synchronize_session=False)
            db.commit()
            return JSONResponse(content={"status": "success", "message": f"Đã dọn dẹp và sao lưu thành công {len(to_delete)} hoạt động (ID số cũ hoặc ngoài khoảng thời gian giải)."})
        else:
            return JSONResponse(content={"status": "success", "message": "Không phát hiện hoạt động rác hoặc sai ngày nào cần dọn dẹp."})
            
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi dọn dẹp ID cũ: {str(e)}"})

@app.get("/admin/db/backup/download")
def download_db_backup(request: Request, db: Session = Depends(get_db)):
    """API tải bản sao lưu CSDL hiện tại dành cho Admin."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    db_path = get_sqlite_db_path()
    if not db_path or not os.path.exists(db_path):
        raise HTTPException(status_code=404, detail=f"File co so du lieu khong ton tai tai {db_path}")
        
    backup_dir = get_private_backup_dir()
    
    # Lưu bản backup cố định trên VPS để restore có thể quét được sau này
    backup_filename = f"SSO_HC_download_{APP_VERSION}_{int(time.time())}.db"
    persistent_path = os.path.join(backup_dir, backup_filename)
    try:
        backup_sqlite_database(persistent_path)
        print(f"Download Backup: Saved consistent persistent copy at {persistent_path}")
        
        # Xoay vòng: Chỉ giữ tối đa 3 bản download backup gần nhất
        download_backups = [
            os.path.join(backup_dir, f) for f in os.listdir(backup_dir)
            if f.startswith("SSO_HC_download_") and f.endswith(".db")
        ]
        download_backups.sort(key=os.path.getmtime)
        while len(download_backups) > 3:
            oldest = download_backups.pop(0)
            try:
                os.remove(oldest)
                print(f"Download Backup: Removed oldest download backup: {oldest}")
            except Exception:
                pass
        
        from fastapi.responses import FileResponse
        return FileResponse(
            path=persistent_path,
            filename=f"SSO_HC_backup_{APP_VERSION}_{int(time.time())}.db",
            media_type="application/octet-stream"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Loi khi tao ban sao luu: {str(e)}")

# --- QUẢN LÝ VẬN ĐỘNG VIÊN TRÊN ADMIN ---

@app.post("/admin/athlete/add")
def admin_add_athlete(
    request: Request,
    full_name: str = Form(...),
    gender: str = Form(...),
    department: str = Form(...),
    weight: float = Form(...),
    strava_name: str = Form(...),
    event_id: Optional[int] = Form(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    full_name = full_name.strip()
    strava_name = strava_name.strip()
    
    # Kiểm tra xem tên Strava đã được đăng ký chưa (hỗ trợ nhiều tên cách nhau bằng dấu phẩy)
    new_names = [n.strip().lower() for n in strava_name.split(",") if n.strip()]
    exists = None
    athletes = db.query(Athlete).all()
    for a in athletes:
        if a.strava_name:
            existing_names = [n.strip().lower() for n in a.strava_name.split(",") if n.strip()]
            if set(new_names) & set(existing_names):
                exists = a
                break
    if exists:
        return RedirectResponse(f"/admin?error=Ten Strava {strava_name} da ton tai", status_code=303)
        
    athlete = Athlete(
        full_name=full_name.strip(),
        gender=gender.strip(),
        department=department.strip(),
        weight=weight,
        strava_name=strava_name.strip(),
        is_active=True
    )
    db.add(athlete)
    db.commit()
    db.refresh(athlete)
    
    if event_id:
        reg = CompetitionRegistration(athlete_id=athlete.id, event_id=event_id)
        db.add(reg)
        db.commit()
        
    link_unlinked_activities(db, athlete)
    
    return RedirectResponse(f"/admin?success=Them thanh vien moi thanh cong&event_id={event_id or ''}#tab-athletes", status_code=303)

@app.post("/admin/athlete/edit/{athlete_id}")
def admin_edit_athlete(
    athlete_id: int,
    request: Request,
    full_name: str = Form(...),
    gender: str = Form(...),
    department: str = Form(...),
    weight: float = Form(...),
    strava_name: str = Form(...),
    is_active: bool = Form(True),
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id).first()
    if not athlete:
        return RedirectResponse("/admin?error=Khong tim thay thanh vien", status_code=303)
        
    full_name = full_name.strip()
    strava_name = strava_name.strip()
    
    # Kiểm tra trùng strava_name với người khác (hỗ trợ nhiều tên cách nhau bằng dấu phẩy)
    new_names = [n.strip().lower() for n in strava_name.split(",") if n.strip()]
    exists = None
    athletes = db.query(Athlete).filter(Athlete.id != athlete_id).all()
    for a in athletes:
        if a.strava_name:
            existing_names = [n.strip().lower() for n in a.strava_name.split(",") if n.strip()]
            if set(new_names) & set(existing_names):
                exists = a
                break
    if exists:
        return RedirectResponse(f"/admin?error=Ten Strava {strava_name} da bi trung&event_id={event_id or ''}#tab-athletes", status_code=303)
        
    try:
        # Nếu thay đổi strava_name hoặc cân nặng, cần tính toán lại hoạt động cũ
        recalculate = (athlete.strava_name != strava_name or athlete.weight != weight)
        
        athlete.full_name = full_name.strip()
        athlete.gender = gender.strip()
        athlete.department = department.strip()
        athlete.weight = weight
        athlete.strava_name = strava_name.strip()
        athlete.is_active = is_active
        db.commit()
        
        if recalculate:
            # Liên kết lại và tính toán lại KCAL
            link_unlinked_activities(db, athlete)
            # Quét lại toàn bộ hoạt động hiện tại của VĐV để cập nhật lại KCAL theo cân nặng mới
            acts = db.query(Activity).filter(Activity.athlete_id == athlete.id).all()
            for act in acts:
                dist_raw = act.distance_km_raw if act.distance_km_raw is not None else act.distance_km
                speed_kmh = 0.0
                if act.moving_time_min > 0:
                    speed_kmh = dist_raw / (act.moving_time_min / 60.0)
                actual_time_min = act.elapsed_time_min if act.moving_time_min < 1.0 else act.moving_time_min
                
                from backend.calculations import get_mets_value, calculate_kcal
                mets_val = get_mets_value(act.sport_type, speed_kmh, db, dist_raw, act.elevation_gain_m, event_id=act.event_id)
                act.mets_value = mets_val
                mult = get_multiplier_for_date(act.activity_date, act.event_id, db)
                kcal_raw = calculate_kcal(mets_val, weight, actual_time_min, act.elevation_gain_m, act.sport_type)
                act.kcal_burned_raw = kcal_raw
                act.kcal_burned = round(kcal_raw * mult)
                act.multiplier = mult
                act.distance_km_raw = dist_raw
                act.distance_km = round(dist_raw * mult, 2)
            db.commit()
            
        return RedirectResponse(f"/admin?success=Cap nhat thanh vien thanh cong&event_id={event_id or ''}#tab-athletes", status_code=303)
    except Exception as e:
        return RedirectResponse(f"/admin?error=Loi khi cap nhat thanh vien: {str(e)}&event_id={event_id or ''}#tab-athletes", status_code=303)

@app.post("/admin/athlete/delete/{athlete_id}")
def admin_delete_athlete(
    athlete_id: int,
    request: Request,
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id).first()
    if not athlete:
        return RedirectResponse("/admin?error=Khong tim thay thanh vien", status_code=303)
        
    try:
        parsed_event_id = None
        if event_id and event_id.strip():
            try:
                parsed_event_id = int(event_id)
            except ValueError:
                pass
                
        if parsed_event_id:
            # 1. Hủy liên kết hoạt động của VĐV trong GIẢI ĐẤU NÀY
            db.query(Activity).filter(
                Activity.athlete_id == athlete_id,
                Activity.event_id == parsed_event_id
            ).update({Activity.athlete_id: None})
            
            # 2. Xóa bản ghi đăng ký của VĐV trong giải đấu này
            db.query(CompetitionRegistration).filter(
                CompetitionRegistration.athlete_id == athlete_id,
                CompetitionRegistration.event_id == parsed_event_id
            ).delete()
            
            # 3. Kiểm tra xem VĐV có còn đăng ký giải đấu nào khác không
            remaining_regs = db.query(CompetitionRegistration).filter(
                CompetitionRegistration.athlete_id == athlete_id
            ).count()
            
            # Nếu không còn đăng ký giải đấu nào khác, xóa hoàn toàn tài khoản VĐV
            if remaining_regs == 0:
                db.delete(athlete)
        else:
            # Xóa toàn bộ (toàn cục) khi không có giải đấu cụ thể được chọn
            db.query(Activity).filter(Activity.athlete_id == athlete_id).update({Activity.athlete_id: None})
            # Xóa sạch các đăng ký của VĐV này trong các giải đấu trước khi xóa tài khoản VĐV
            db.query(CompetitionRegistration).filter(CompetitionRegistration.athlete_id == athlete_id).delete()
            db.delete(athlete)
            
        db.commit()
        return RedirectResponse(f"/admin?success=Da xoa thanh vien khoi giai chay&event_id={event_id or ''}#tab-athletes", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Loi khi xoa: {str(e)}&event_id={event_id or ''}#tab-athletes", status_code=303)

@app.post("/admin/athlete/unlink/{athlete_id}")
def admin_unlink_athlete(
    athlete_id: int,
    request: Request,
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id).first()
    if not athlete:
        return RedirectResponse("/admin?error=Khong tim thay thanh vien", status_code=303)
        
    try:
        # Xóa các thông tin liên quan đến liên kết Strava OAuth
        athlete.strava_access_token = None
        athlete.strava_refresh_token = None
        athlete.strava_expires_at = None
        athlete.strava_athlete_id = None
        
        db.commit()
        return RedirectResponse(f"/admin?success=Da huy lien ket Strava cua VDV {athlete.full_name} thanh cong&event_id={event_id or ''}#tab-athletes", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Loi khi huy lien ket: {str(e)}&event_id={event_id or ''}#tab-athletes", status_code=303)

@app.post("/admin/athlete/bulk-update-department")
def bulk_update_department(
    request: Request,
    old_department: str = Form(...),
    new_department: str = Form(...),
    event_id: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    old_dept = old_department.strip()
    new_dept = new_department.strip()
    
    if not old_dept or not new_dept:
        return RedirectResponse(f"/admin?error=Phòng ban cũ và mới không được trống&event_id={event_id or ''}#tab-athletes", status_code=303)
        
    try:
        query = db.query(Athlete)
        
        target_event_id = None
        if event_id and event_id.strip():
            try:
                target_event_id = int(event_id.strip())
            except ValueError:
                pass
                
        if not target_event_id:
            return RedirectResponse(f"/admin?error=Vui lòng chọn một giải đấu cụ thể để thực hiện chuyển phòng ban hàng loạt nhằm tránh ảnh hưởng đến các giải đấu khác&event_id={event_id or ''}#tab-athletes", status_code=303)
            
        # Lọc chính xác VĐV thuộc giải đấu và phòng ban được chọn
        athletes = query.join(
            CompetitionRegistration,
            Athlete.id == CompetitionRegistration.athlete_id
        ).filter(
            CompetitionRegistration.event_id == target_event_id,
            Athlete.department == old_dept
        ).all()
            
        count = 0
        for ath in athletes:
            ath.department = new_dept
            count += 1
            
        db.commit()
        
        event_info = f"trong giải đấu hiện tại" if target_event_id else "trên toàn hệ thống"
        return RedirectResponse(f"/admin?success=Đã chuyển thành công {count} thành viên {event_info} từ phòng ban '{old_dept}' sang '{new_dept}'&event_id={event_id or ''}#tab-athletes", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Lỗi chuyển phòng ban hàng loạt: {str(e)}&event_id={event_id or ''}#tab-athletes", status_code=303)

# --- QUẢN LÝ METS & GIẢI THƯỞNG TRÊN ADMIN ---

from typing import Optional

@app.get("/admin/api/rules")
def get_rules_api(
    request: Request,
    event_id: str = None,
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        raise HTTPException(status_code=401, detail="Chưa đăng nhập")

    ev_id = None
    if event_id and event_id.strip():
        try:
            ev_id = int(event_id)
        except ValueError:
            pass

    # Lấy thông tin event
    reward_type = "milestone"
    reward_linear_kcal = 100.0
    reward_linear_amount = 5000.0
    if ev_id:
        event_obj = db.query(CompetitionEvent).filter(CompetitionEvent.id == ev_id).first()
        if event_obj:
            reward_type = event_obj.reward_type or "milestone"
            reward_linear_kcal = event_obj.reward_linear_kcal or 100.0
            reward_linear_amount = event_obj.reward_linear_amount or 5000.0

    # METs Rules
    mets_rules = []
    if ev_id:
        mets_rules = db.query(MetsRule).filter(MetsRule.event_id == ev_id).order_by(MetsRule.sport_type, MetsRule.min_speed).all()
    if not mets_rules:
        mets_rules = db.query(MetsRule).filter(MetsRule.event_id == None).order_by(MetsRule.sport_type, MetsRule.min_speed).all()

    # Reward Rules
    reward_rules = []
    if ev_id:
        reward_rules = db.query(RewardRule).filter(RewardRule.event_id == ev_id).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()
        # Chỉ fallback về mốc mặc định nếu giải đấu là milestone và chưa cấu hình mốc nào
        if not reward_rules and reward_type == "milestone":
            reward_rules = db.query(RewardRule).filter(RewardRule.event_id == None).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()
    else:
        reward_rules = db.query(RewardRule).filter(RewardRule.event_id == None).order_by(RewardRule.gender, RewardRule.kcal_threshold).all()

    # Badge Rules
    from backend.database import BadgeRule
    badge_rules = []
    if ev_id:
        badge_rules = db.query(BadgeRule).filter(BadgeRule.event_id == ev_id).order_by(BadgeRule.id).all()
    if not badge_rules:
        badge_rules = db.query(BadgeRule).filter(BadgeRule.event_id == None).order_by(BadgeRule.id).all()

    return {
        "reward_type": reward_type,
        "reward_linear_kcal": reward_linear_kcal,
        "reward_linear_amount": reward_linear_amount,
        "mets": [
            {
                "sport_type": m.sport_type,
                "min_speed": m.min_speed,
                "max_speed": m.max_speed,
                "met_value": m.met_value
            } for m in mets_rules
        ],
        "rewards": [
            {
                "gender": r.gender,
                "kcal_threshold": r.kcal_threshold,
                "reward_amount": r.reward_amount
            } for r in reward_rules
        ],
        "badges": [
            {
                "id": b.badge_key or b.id,
                "name": b.name,
                "description": b.description,
                "icon": b.icon,
                "color": b.color,
                "threshold": b.threshold,
                "unit": b.unit
            } for b in badge_rules
        ]
    }
@app.post("/admin/mets/edit")
def edit_mets_rules(
    request: Request,
    id: list[int] = Form(None),
    sport_type: list[str] = Form(...),
    min_speed: list[float] = Form(...),
    max_speed: list[float] = Form(...),
    met_value: list[float] = Form(...),
    event_id: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        ev_id = int(event_id) if event_id and str(event_id).strip() else None
        
        # Xóa các quy tắc METs cũ thuộc giải đấu được chọn (hoặc mặc định)
        db.query(MetsRule).filter(MetsRule.event_id == ev_id).delete()
        
        for i in range(len(sport_type)):
            if not sport_type[i].strip():
                continue
            rule = MetsRule(
                event_id=ev_id,
                sport_type=sport_type[i].strip(),
                min_speed=min_speed[i],
                max_speed=max_speed[i],
                met_value=met_value[i]
            )
            db.add(rule)
        db.commit()
        return RedirectResponse(f"/admin?success=Cap nhat he so METs thanh cong&event_id={event_id or ''}#tab-mets", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Loi cap nhat METs: {str(e)}&event_id={event_id or ''}#tab-mets", status_code=303)

@app.post("/admin/rewards/edit")
def edit_rewards_rules(
    request: Request,
    gender: Optional[list[str]] = Form(default=[]),
    kcal_threshold: Optional[list[float]] = Form(default=[]),
    reward_amount: Optional[list[float]] = Form(default=[]),
    reward_linear_kcal: Optional[float] = Form(None),
    reward_linear_amount: Optional[float] = Form(None),
    event_id: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        ev_id = int(event_id) if event_id and str(event_id).strip() else None
        
        # Nếu giải đấu chọn có kiểu tính thưởng là quy đổi tuyến tính (linear)
        is_linear = False
        if ev_id:
            comp = db.query(CompetitionEvent).filter(CompetitionEvent.id == ev_id).first()
            if comp and comp.reward_type == "linear":
                is_linear = True
                if reward_linear_kcal is not None:
                    comp.reward_linear_kcal = reward_linear_kcal
                if reward_linear_amount is not None:
                    comp.reward_linear_amount = reward_linear_amount
                db.commit()

        # Luôn xoá các quy tắc Rewards mốc cũ thuộc giải đấu được chọn (hoặc mặc định)
        db.query(RewardRule).filter(RewardRule.event_id == ev_id).delete()
        
        # Chỉ thêm quy tắc mốc nếu không phải là giải đấu dạng tuyến tính
        if not is_linear and gender:
            for i in range(len(gender)):
                if not gender[i].strip():
                    continue
                rule = RewardRule(
                    event_id=ev_id,
                    gender=gender[i].strip(),
                    kcal_threshold=kcal_threshold[i],
                    reward_amount=reward_amount[i]
                )
                db.add(rule)
        
        db.commit()
        return RedirectResponse(f"/admin?success=Cap nhat cau hinh giai thuong thanh cong&event_id={event_id or ''}#tab-rewards", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Loi cap nhat giai thuong: {str(e)}&event_id={event_id or ''}#tab-rewards", status_code=303)

@app.post("/admin/rewards/hidden-departments")
def save_hidden_departments(
    request: Request,
    event_id: int = Form(...),
    hidden_depts: list[str] = Form(default=[]),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == event_id).delete()
        for dept in hidden_depts:
            if dept.strip():
                config = HiddenRewardConfig(event_id=event_id, department=dept.strip())
                db.add(config)
        db.commit()
        return RedirectResponse(f"/admin?success=Cap nhat cau hinh an giai thuong thanh cong&event_id={event_id}#tab-rewards", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Loi khi luu cau hinh an giai thuong: {str(e)}&event_id={event_id}#tab-rewards", status_code=303)

@app.post("/admin/badges/edit")
def edit_badges_rules(
    request: Request,
    id: list[str] = Form(...), # badge_key
    name: list[str] = Form(...),
    description: list[str] = Form(...),
    icon: list[str] = Form(...),
    color: list[str] = Form(...),
    threshold: list[float] = Form(...),
    unit: list[str] = Form(...),
    event_id: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        from backend.database import BadgeRule
        ev_id = int(event_id) if event_id and str(event_id).strip() else None
        
        # Xóa các quy tắc Badges cũ thuộc giải đấu được chọn (hoặc mặc định)
        db.query(BadgeRule).filter(BadgeRule.event_id == ev_id).delete()
        
        for i in range(len(id)):
            badge_key = id[i].strip()
            if not badge_key:
                continue
            new_id = f"{badge_key}_{ev_id}" if ev_id else badge_key
            rule = BadgeRule(
                id=new_id,
                badge_key=badge_key,
                event_id=ev_id,
                name=name[i].strip(),
                description=description[i].strip(),
                icon=icon[i].strip(),
                color=color[i].strip(),
                threshold=threshold[i],
                unit=unit[i].strip()
            )
            db.add(rule)
        db.commit()
        return RedirectResponse(f"/admin?success=Cap nhat cau hinh huy hieu thanh cong&event_id={event_id or ''}#tab-badges", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Loi cap nhat huy hieu: {str(e)}&event_id={event_id or ''}#tab-badges", status_code=303)

# ============== API QUẢN LÝ HỆ SỐ NHÂN THÀNH TÍCH (EventMultiplier) ==============

@app.get("/admin/api/multipliers")
def get_multipliers_api(request: Request, event_id: str = None, db: Session = Depends(get_db)):
    """Lấy danh sách hệ số nhân của giải đấu."""
    admin = get_admin_session(request, db)
    if not admin:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
    
    ev_id = int(event_id) if event_id and event_id.strip() else None
    if not ev_id:
        return JSONResponse(content={"status": "success", "day_of_week": [], "special_dates": []})
    
    multipliers = db.query(EventMultiplier).filter(EventMultiplier.event_id == ev_id).all()
    
    dow_list = []
    special_list = []
    for m in multipliers:
        item = {
            "id": m.id,
            "multiplier": m.multiplier,
            "description": m.description or ""
        }
        if m.special_date:
            item["special_date"] = m.special_date
            special_list.append(item)
        elif m.day_of_week is not None:
            item["day_of_week"] = m.day_of_week
            dow_list.append(item)
    
    return JSONResponse(content={"status": "success", "day_of_week": dow_list, "special_dates": special_list})

@app.post("/admin/multipliers/edit")
async def edit_multipliers(request: Request, db: Session = Depends(get_db)):
    """Lưu cấu hình hệ số nhân cho giải đấu."""
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
    
    form = await request.form()
    event_id_str = form.get("event_id", "")
    ev_id = int(event_id_str) if event_id_str and event_id_str.strip() else None
    
    if not ev_id:
        return RedirectResponse("/admin?error=Vui long chon giai dau", status_code=303)
    
    try:
        # Xóa tất cả multiplier cũ của giải đấu này
        db.query(EventMultiplier).filter(EventMultiplier.event_id == ev_id).delete()
        db.flush()
        
        # Lưu hệ số theo ngày trong tuần (0-6)
        for dow in range(7):
            mult_val = form.get(f"dow_mult_{dow}", "1.0")
            desc_val = form.get(f"dow_desc_{dow}", "")
            mult_float = float(mult_val) if mult_val else 1.0
            
            if mult_float != 1.0:  # Chỉ lưu nếu khác 1.0 (tiết kiệm DB)
                rule = EventMultiplier(
                    event_id=ev_id,
                    day_of_week=dow,
                    special_date=None,
                    multiplier=mult_float,
                    description=desc_val.strip() if desc_val else None
                )
                db.add(rule)
        
        # Lưu hệ số ngày đặc biệt
        special_dates = form.getlist("special_date")
        special_mults = form.getlist("special_mult")
        special_descs = form.getlist("special_desc")
        
        for i in range(len(special_dates)):
            sd = special_dates[i].strip() if special_dates[i] else ""
            sm = float(special_mults[i]) if i < len(special_mults) and special_mults[i] else 1.0
            sdesc = special_descs[i].strip() if i < len(special_descs) and special_descs[i] else ""
            
            if sd and sm != 1.0:
                rule = EventMultiplier(
                    event_id=ev_id,
                    day_of_week=None,
                    special_date=sd,
                    multiplier=sm,
                    description=sdesc or None
                )
                db.add(rule)
        
        db.commit()
        return RedirectResponse(f"/admin?success=Luu he so nhan thanh cong&event_id={ev_id}#tab-multipliers", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Loi luu he so nhan: {str(e)}&event_id={ev_id}#tab-multipliers", status_code=303)

@app.post("/admin/multipliers/recalculate")
def recalculate_multipliers(request: Request, event_id: int = Form(...), db: Session = Depends(get_db)):
    """Tính lại KCAL cho tất cả hoạt động của giải đấu dựa trên multiplier mới."""
    admin = get_admin_session(request, db)
    if not admin:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
    
    try:
        from backend.calculations import get_mets_value, calculate_kcal
        
        activities = db.query(Activity).filter(Activity.event_id == event_id).all()
        updated = 0
        
        for act in activities:
            # Tìm athlete để lấy cân nặng
            athlete = db.query(Athlete).filter(Athlete.id == act.athlete_id).first() if act.athlete_id else None
            weight = athlete.weight if athlete else 60.0
            
            dist_raw = act.distance_km_raw if act.distance_km_raw is not None else act.distance_km
            speed_kmh = 0.0
            if act.moving_time_min and act.moving_time_min > 0:
                speed_kmh = dist_raw / (act.moving_time_min / 60.0)
            actual_time_min = act.elapsed_time_min if (act.moving_time_min or 0) < 1.0 else act.moving_time_min
            
            mets_val = get_mets_value(act.sport_type, speed_kmh, db, dist_raw, act.elevation_gain_m, event_id=event_id)
            kcal_raw = calculate_kcal(mets_val, weight, actual_time_min, act.elevation_gain_m or 0, act.sport_type)
            mult = get_multiplier_for_date(act.activity_date, event_id, db)
            
            act.mets_value = mets_val
            act.kcal_burned_raw = kcal_raw
            act.kcal_burned = round(kcal_raw * mult)
            act.multiplier = mult
            act.distance_km_raw = dist_raw
            act.distance_km = round(dist_raw * mult, 2)
            updated += 1
        
        db.commit()
        return JSONResponse(content={"status": "success", "updated": updated})
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": str(e)})

@app.post("/admin/import-historical")
async def trigger_historical_import(
    request: Request,
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db)
):
    """API kích hoạt import danh sách file Excel tải lên từ trình duyệt."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
    
    # Lấy event_id từ form data nếu có
    form = await request.form()
    event_id_str = form.get("event_id", None)
    event_id = int(event_id_str) if event_id_str and event_id_str.strip() else None
        
    res = await import_excel_files(files, db, event_id=event_id)
    
    # Tự động liên kết các hoạt động lịch sử vừa import với các vận động viên tương ứng trong DB
    try:
        athletes = db.query(Athlete).all()
        for athlete in athletes:
            link_unlinked_activities(db, athlete)
    except Exception as e:
        print(f"Error linking historical activities: {e}")
        
    return JSONResponse(content=res)

@app.post("/admin/api/migrate-registrations")
def admin_migrate_registrations(
    request: Request,
    target_event_id: int = Form(...),
    hours_threshold: float = Form(...),
    apply: str = Form("false"),
    db: Session = Depends(get_db)
):
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    is_apply = (apply.lower() == "true")
    
    try:
        # Check target event
        target_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == target_event_id).first()
        if not target_event:
            return JSONResponse(status_code=404, content={"error": f"Không tìm thấy giải chạy đích ID {target_event_id}"})
            
        time_limit = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours_threshold)
        
        # Query registrations in event 1 created recently
        regs_to_migrate = db.query(CompetitionRegistration).filter(
            CompetitionRegistration.event_id == 1,
            CompetitionRegistration.registered_at >= time_limit
        ).all()
        
        details = []
        for r in regs_to_migrate:
            ath = db.query(Athlete).filter(Athlete.id == r.athlete_id).first()
            details.append({
                "athlete_id": r.athlete_id,
                "name": ath.full_name if ath else "Không rõ",
                "registered_at": r.registered_at.strftime("%Y-%m-%d %H:%M:%S")
            })
            
        if not is_apply:
            return JSONResponse(content={
                "dry_run": True,
                "message": f"Tìm thấy {len(regs_to_migrate)} đăng ký mới ở giải cũ. Chưa thực hiện thay đổi nào.",
                "details": details
            })
            
        moved_count = 0
        deleted_dup_count = 0
        
        for r in regs_to_migrate:
            exists_in_target = db.query(CompetitionRegistration).filter(
                CompetitionRegistration.athlete_id == r.athlete_id,
                CompetitionRegistration.event_id == target_event_id
            ).first()
            
            if exists_in_target:
                db.delete(r)
                deleted_dup_count += 1
            else:
                r.event_id = target_event_id
                moved_count += 1
                
        db.commit()
        
        # Link unlinked activities for these migrated athletes
        for r in regs_to_migrate:
            ath = db.query(Athlete).filter(Athlete.id == r.athlete_id).first()
            if ath:
                link_unlinked_activities(db, ath)
                
        return JSONResponse(content={
            "dry_run": False,
            "message": f"Di chuyển thành công {moved_count} VĐV sang giải '{target_event.title}'. Đã xóa {deleted_dup_count} đăng ký trùng lặp.",
            "details": details
        })
        
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi xử lý: {str(e)}"})

@app.post("/admin/api/merge-duplicate-athletes")
def admin_merge_duplicate_athletes(
    request: Request,
    new_event_id: int = Form(...),
    apply: str = Form("false"),
    db: Session = Depends(get_db)
):
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    is_apply = (apply.lower() == "true")
    
    try:
        # Lấy tất cả VĐV đã đăng ký giải mới (new_event_id)
        regs_new_event = db.query(CompetitionRegistration).filter(
            CompetitionRegistration.event_id == new_event_id
        ).all()
        
        details = []
        merged_count = 0
        
        for reg in regs_new_event:
            athlete_new = db.query(Athlete).filter(Athlete.id == reg.athlete_id).first()
            if not athlete_new:
                continue
            
            # Chuẩn hóa tên để đối chiếu
            name_normalized = athlete_new.full_name.strip().lower()
            
            # Tìm VĐV khác ở giải cũ (ID = 1) có cùng Họ Tên nhưng khác ID
            other_athlete = db.query(Athlete).join(
                CompetitionRegistration,
                Athlete.id == CompetitionRegistration.athlete_id
            ).filter(
                Athlete.id != athlete_new.id,
                func.lower(func.trim(Athlete.full_name)) == name_normalized,
                CompetitionRegistration.event_id == 1
            ).first()
            
            if other_athlete:
                details.append({
                    "full_name": athlete_new.full_name,
                    "new_athlete_id": athlete_new.id,
                    "new_strava_name": athlete_new.strava_name,
                    "old_athlete_id": other_athlete.id,
                    "old_strava_name": other_athlete.strava_name
                })
                
                if is_apply:
                    # THỰC HIỆN HỢP NHẤT (Merge)
                    # 1. Đăng ký tài khoản cũ (other_athlete) vào giải mới (new_event_id) nếu chưa có
                    exists_reg = db.query(CompetitionRegistration).filter(
                        CompetitionRegistration.athlete_id == other_athlete.id,
                        CompetitionRegistration.event_id == new_event_id
                    ).first()
                    
                    if not exists_reg:
                        new_reg = CompetitionRegistration(
                            athlete_id=other_athlete.id,
                            event_id=new_event_id
                        )
                        db.add(new_reg)
                    
                    # 2. Chuyển toàn bộ hoạt động (Activities) từ tài khoản mới (athlete_new) sang tài khoản cũ (other_athlete)
                    db.query(Activity).filter(
                        Activity.athlete_id == athlete_new.id
                    ).update({Activity.athlete_id: other_athlete.id})
                    
                    # 3. Xóa tài khoản mới (athlete_new) khỏi bảng athletes
                    # Cascade delete sẽ tự động xóa bản ghi đăng ký của tài khoản mới này ở bảng competition_registrations
                    db.delete(athlete_new)
                    
                    merged_count += 1
        
        if is_apply and merged_count > 0:
            db.commit()
            
            # Chạy lại liên kết hoạt động cho các tài khoản cũ vừa được hợp nhất
            for d in details:
                ath = db.query(Athlete).filter(Athlete.id == d["old_athlete_id"]).first()
                if ath:
                    link_unlinked_activities(db, ath)
                    
        message = ""
        if is_apply:
            message = f"Hợp nhất thành công {merged_count} VĐV trùng họ tên. Tên Strava đã được đồng bộ về tên cũ chính xác."
        else:
            message = f"Tìm thấy {len(details)} VĐV trùng họ tên ở giải mới và giải cũ nhưng khác tên Strava. Chưa thực hiện thay đổi nào."
            
        return JSONResponse(content={
            "dry_run": not is_apply,
            "message": message,
            "details": details
        })
        
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi xử lý: {str(e)}"})


@app.post("/admin/activity/approve/{activity_id}")
def approve_suspicious_activity(activity_id: str, request: Request, db: Session = Depends(get_db)):
    """Admin xác nhận một activity bị anti-cheat gắn cờ là hợp lệ."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})

    activity = db.query(Activity).filter(Activity.id == activity_id).first()
    if not activity:
        return JSONResponse(status_code=404, content={"error": "Không tìm thấy hoạt động"})

    try:
        old_reason = (activity.suspicion_reason or "").strip()
        activity.is_suspicious = False
        if old_reason and not old_reason.startswith("[ADMIN APPROVED]"):
            activity.suspicion_reason = f"[ADMIN APPROVED] {old_reason}"
        db.commit()
        return JSONResponse(content={"status": "success", "message": "Đã xác nhận hoạt động hợp lệ và đưa lại vào thống kê."})
    except Exception as exc:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi cập nhật hoạt động: {str(exc)}"})


@app.post("/admin/activity/delete/{activity_id}")
def delete_activity(activity_id: str, request: Request, db: Session = Depends(get_db)):
    """API xóa hoạt động, chỉ dành cho Admin."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    activity = db.query(Activity).filter(Activity.id == activity_id).first()
    if not activity:
        return JSONResponse(status_code=404, content={"error": "Không tìm thấy hoạt động"})
        
    try:
        db.delete(activity)
        db.commit()
        return JSONResponse(content={"status": "success", "message": "Xóa hoạt động thành công"})
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi xóa hoạt động: {str(e)}"})

@app.get("/admin/api/logs")
def get_admin_logs(request: Request, db: Session = Depends(get_db)):
    """API lấy nhật ký sao lưu và thay thế dữ liệu từ file jsonl (chỉ dành cho Admin)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    import os
    import json
    
    backup_file = get_private_audit_log_path()
    logs = []
    if os.path.exists(backup_file):
        try:
            with open(backup_file, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        try:
                            data = json.loads(line.strip())
                            logs.append(data)
                        except Exception:
                            pass
        except Exception as e:
            return JSONResponse(status_code=500, content={"error": f"Lỗi đọc nhật ký: {str(e)}"})
            
    # Sắp xếp nhật ký theo thời gian backup mới nhất lên trước
    logs = sorted(logs, key=lambda x: x.get("backup_time", ""), reverse=True)
    return JSONResponse(content={"logs": logs})

@app.get("/admin/api/activities")
def get_activities_api(
    request: Request,
    page: int = 1,
    limit: int = 50,
    search: str = "",
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """API lấy danh sách hoạt động có phân trang và tìm kiếm (chỉ dành cho Admin)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    ev_id = None
    if event_id and event_id.strip():
        try:
            ev_id = int(event_id)
        except ValueError:
            pass

    query = db.query(Activity)
    if ev_id:
        query = query.filter(Activity.event_id == ev_id)
        
    if search:
        search_filter = f"%{search.strip()}%"
        query = query.filter(
            (Activity.athlete_name_raw.ilike(search_filter)) |
            (Activity.name.ilike(search_filter)) |
            (Activity.sport_type.ilike(search_filter))
        )
        
    total = query.count()
    activities = query.order_by(Activity.activity_date.desc(), Activity.id.desc())\
        .offset((page - 1) * limit)\
        .limit(limit)\
        .all()
        
    res = []
    for act in activities:
        res.append({
            "id": act.id,
            "athlete_id": act.athlete_id,
            "athlete_name_raw": act.athlete_name_raw,
            "name": act.name,
            "type": act.type,
            "sport_type": act.sport_type,
            "distance_km": act.distance_km,
            "moving_time_min": act.moving_time_min,
            "elapsed_time_min": act.elapsed_time_min,
            "pace_min_km": act.pace_min_km,
            "elevation_gain_m": act.elevation_gain_m,
            "activity_date": act.activity_date,
            "activity_time": act.activity_time,
            "kcal_burned": act.kcal_burned,
            "kcal_burned_raw": act.kcal_burned_raw,
            "multiplier": act.multiplier,
            "mets_value": act.mets_value,
            "is_suspicious": act.is_suspicious,
            "suspicion_reason": act.suspicion_reason
        })
        
    return {
        "status": "success",
        "total": total,
        "page": page,
        "limit": limit,
        "activities": res
    }

@app.post("/admin/activity/edit/{activity_id}")
def edit_activity(
    activity_id: str,
    request: Request,
    name: str = Form(...),
    sport_type: str = Form(...),
    distance_km: float = Form(...),
    moving_time_min: float = Form(...),
    elapsed_time_min: float = Form(...),
    elevation_gain_m: float = Form(...),
    activity_date: str = Form(...),
    activity_time: str = Form(None),
    kcal_burned: float = Form(None),
    db: Session = Depends(get_db)
):
    """API sửa hoạt động, chỉ dành cho Admin."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    activity = db.query(Activity).filter(Activity.id == activity_id).first()
    if not activity:
        return JSONResponse(status_code=404, content={"error": "Không tìm thấy hoạt động"})
        
    try:
        old_distance_display = activity.distance_km
        old_kcal_display = activity.kcal_burned
        activity.name = name.strip()
        activity.sport_type = sport_type.strip()
        activity.moving_time_min = moving_time_min
        activity.elapsed_time_min = elapsed_time_min
        activity.elevation_gain_m = elevation_gain_m
        activity.activity_date = activity_date.strip()
        activity.activity_time = activity_time.strip() if activity_time else None
        
        # Xác định cự ly gốc (distance_km_raw) trước khi tính toán lại hệ số nhân
        # Nếu cự ly gửi lên khác cự ly hiển thị hiện tại trong DB, nghĩa là Admin đã sửa cự ly.
        # Ta cần tính toán lại cự ly gốc bằng cách chia cho multiplier hiện tại.
        old_multiplier = activity.multiplier if (activity.multiplier and activity.multiplier > 0) else 1.0
        
        if old_distance_display is None or abs(float(distance_km) - float(old_distance_display)) > 1e-9:
            distance_km_raw = distance_km / old_multiplier
        else:
            distance_km_raw = activity.distance_km_raw if activity.distance_km_raw is not None else (distance_km / old_multiplier)

        # Tính toán lại hệ số nhân của ngày mới
        from backend.calculations import get_mets_value, calculate_kcal, get_multiplier_for_date
        new_mult = get_multiplier_for_date(activity_date.strip(), activity.event_id, db)

        # Tính lại METs dựa trên cự ly gốc để tốc độ (speed_kmh) chính xác
        athlete = db.query(Athlete).filter(Athlete.id == activity.athlete_id).first()
        weight = athlete.weight if athlete else 60.0
        
        speed_kmh = distance_km_raw / (moving_time_min / 60.0) if moving_time_min > 0 else 0.0
        actual_time_min = elapsed_time_min if moving_time_min < 1.0 else moving_time_min
        
        mets_val = get_mets_value(sport_type.strip(), speed_kmh, db, distance_km_raw, elevation_gain_m, event_id=activity.event_id)
        activity.mets_value = mets_val
        
        # Nếu Admin sửa trực tiếp Calo trên form (calo gửi lên khác calo hiển thị hiện tại trong DB)
        if kcal_burned is not None and (old_kcal_display is None or abs(float(kcal_burned) - float(old_kcal_display)) > 1e-9):
            # Ép hệ số nhân về 1.0 và lưu trực tiếp giá trị Admin sửa
            activity.multiplier = 1.0
            activity.distance_km = distance_km
            activity.distance_km_raw = distance_km
            activity.kcal_burned = kcal_burned
            activity.kcal_burned_raw = kcal_burned
        else:
            # Tự động tính toán lại quãng đường và calo theo hệ số nhân mới của ngày mới
            kcal_raw = calculate_kcal(mets_val, weight, actual_time_min, elevation_gain_m, sport_type.strip())
            activity.kcal_burned_raw = kcal_raw
            activity.kcal_burned = round(kcal_raw * new_mult)
            activity.multiplier = new_mult
            activity.distance_km = round(distance_km_raw * new_mult, 2)
            activity.distance_km_raw = distance_km_raw
            
        # Tính lại pace dựa trên cự ly gốc để thông tin chính xác
        if distance_km_raw > 0:
            activity.pace_min_km = round(moving_time_min / distance_km_raw, 2)
        else:
            activity.pace_min_km = 0.0

        # Admin sửa dữ liệu vật lý thì phải chạy lại anti-cheat; hoạt động đã sửa hợp lệ
        # sẽ tự được gỡ cờ và quay lại BXH, còn hoạt động vẫn bất thường tiếp tục bị loại.
        event_obj = None
        if activity.event_id:
            event_obj = db.query(CompetitionEvent).filter(CompetitionEvent.id == activity.event_id).first()
        configs = get_config_dict(db)
        activity.is_suspicious, activity.suspicion_reason = check_suspicious_activity(
            sport_type=activity.sport_type,
            distance_km=distance_km_raw,
            pace_min_km=activity.pace_min_km,
            elevation_gain_m=activity.elevation_gain_m or 0.0,
            configs=configs,
            is_manual=bool(activity.is_manual),
            has_heartrate=bool(activity.has_heartrate),
            average_heartrate=activity.average_heartrate,
            moving_time_min=activity.moving_time_min or 0.0,
            elapsed_time_min=activity.elapsed_time_min or 0.0,
            event_obj=event_obj,
        )
            
        db.commit()
        return JSONResponse(content={"status": "success", "message": "Cập nhật hoạt động thành công"})
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi cập nhật hoạt động: {str(e)}"})

@app.post("/admin/activity/deduplicate")
def api_deduplicate_activities(request: Request, mode: str = "all", dry_run: bool = False, db: Session = Depends(get_db)):
    """API dọn dẹp dữ liệu trùng lặp trong DB, hỗ trợ sai số (dung sai) nhỏ và lệch ngày."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    try:
        res = deduplicate_activities_logic(db, mode=mode, dry_run=dry_run)
        return JSONResponse(content={
            "status": "success",
            "deleted_count": res["deleted_count"],
            "updated_count": res["updated_count"],
            "deleted_details": res["deleted_details"],
            "dry_run": dry_run,
            "message": res["message"]
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": f"Lỗi dọn dẹp trùng lặp: {str(e)}"})

@app.get("/admin/export-excel")
def export_excel(
    request: Request,
    start_date: str = None,
    end_date: str = None,
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """
    API Xuất báo cáo kết quả giải chạy ra Excel đa sheet.
    """
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)

    import io
    import pandas as pd
    from fastapi.responses import StreamingResponse
    from backend.calculations import get_award_info

    # Parse event_id safely to avoid 422 errors for empty queries like event_id=
    parsed_event_id = None
    if event_id is not None and str(event_id).strip():
        try:
            parsed_event_id = int(str(event_id).strip())
        except ValueError:
            pass

    event_id = parsed_event_id

    # 0. Xử lý khung thời gian mặc định (giống trang chủ)
    selected_event = None
    if event_id:
        selected_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == event_id).first()

    if not start_date or not end_date:
        if selected_event and selected_event.start_date and selected_event.end_date:
            if not start_date:
                start_date = selected_event.start_date
            if not end_date:
                end_date = selected_event.end_date
        else:
            base_query = db.query(func.max(Activity.activity_date)).filter(_valid_activity_clause())
            if event_id:
                base_query = base_query.filter(Activity.event_id == event_id)
            max_date_str = base_query.scalar()
            if max_date_str:
                try:
                    end_dt = datetime.strptime(max_date_str, "%Y-%m-%d")
                except ValueError:
                    end_dt = datetime.now()
            else:
                end_dt = datetime.now()
            
            start_dt = end_dt - timedelta(days=6)
            
            if not start_date:
                start_date = start_dt.strftime("%Y-%m-%d")
            if not end_date:
                end_date = end_dt.strftime("%Y-%m-%d")

    # Xây dựng bộ lọc cơ bản cho giải đấu + khoảng thời gian
    base_filters = [Activity.activity_date >= start_date, Activity.activity_date <= end_date, _valid_activity_clause()]
    if event_id:
        base_filters.append(Activity.event_id == event_id)
        if selected_event:
            allowed_sports = [s.strip() for s in (selected_event.ranking_sports or "All").split(",") if s.strip()]
            if "All" not in allowed_sports:
                base_filters.append(Activity.sport_type.in_(allowed_sports))

    is_distance = selected_event and getattr(selected_event, "ranking_metric", "kcal") == "distance"

    # 1. Lấy dữ liệu BXH Cá nhân (chỉ các VĐV đã đăng ký giải đấu này)
    query_stats = db.query(
        Athlete.id,
        Athlete.full_name,
        Athlete.gender,
        Athlete.department,
        func.sum(Activity.distance_km).label("total_dist"),
        func.sum(Activity.moving_time_min).label("total_time"),
        func.sum(Activity.kcal_burned).label("total_kcal")
    ).join(Activity, Athlete.id == Activity.athlete_id)
    
    if event_id:
        query_stats = query_stats.join(
            CompetitionRegistration,
            (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id)
        )
        
    athlete_stats_query = query_stats.filter(Athlete.is_active == True, *base_filters)\
     .group_by(Athlete.id)
     
    if is_distance:
        athlete_stats = athlete_stats_query.order_by(func.sum(Activity.distance_km).desc()).all()
    else:
        athlete_stats = athlete_stats_query.order_by(func.sum(Activity.kcal_burned).desc()).all()

    hidden_depts = set()
    if event_id:
        hidden_depts = {r.department for r in db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == event_id).all()}

    ranked_athletes = []
    for rank, item in enumerate(athlete_stats, 1):
        metric_value = item.total_dist if is_distance else item.total_kcal
        award_info = get_award_info(item.gender, metric_value or 0, db, event_id=event_id)
        is_sso = (item.department or "").strip().upper().startswith("SSO")
        is_hidden = (not is_sso) or (item.department in hidden_depts)
        reward_amount = 0.0 if is_hidden else award_info.get("reward_amount", 0.0)
        has_award = False if is_hidden else award_info.get("has_award", False)
        
        ranked_athletes.append({
            "Hạng": rank,
            "Họ và Tên": item.full_name,
            "Giới tính": item.gender,
            "Phòng ban": item.department,
            "Quãng đường (km)": round(item.total_dist or 0, 1),
            "Thời gian (giờ)": round((item.total_time or 0) / 60.0, 1),
            "Năng lượng (KCAL)": int(item.total_kcal or 0),
            "Mức thưởng đạt được": f"{int(reward_amount):,} VND".replace(",", ".") if has_award else ("Ẩn giải thưởng" if is_hidden and award_info.get("has_award", False) else "Chưa đạt mốc")
        })
    df_personal = pd.DataFrame(ranked_athletes)
    if df_personal.empty:
        df_personal = pd.DataFrame(columns=["Hạng", "Họ và Tên", "Giới tính", "Phòng ban", "Quãng đường (km)", "Thời gian (giờ)", "Năng lượng (KCAL)", "Mức thưởng đạt được"])

    # 2. Lấy dữ liệu BXH Phòng ban
    dept_members = get_department_members(db, start_date, end_date, event_id=event_id)
    
    dept_query = db.query(
        Athlete.department,
        func.sum(Activity.kcal_burned).label("total_kcal"),
        func.sum(Activity.distance_km).label("total_dist")
    ).join(Activity, Athlete.id == Activity.athlete_id)
    
    if event_id:
        dept_query = dept_query.join(
            CompetitionRegistration,
            (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id)
        )
        
    dept_stats_raw = dept_query.filter(Athlete.is_active == True, *base_filters)\
     .group_by(Athlete.department).all()
     
    dept_stats = []
    for item in dept_stats_raw:
        dept_name = item.department
        members = dept_members.get(dept_name, 1)
        total_k = item.total_kcal or 0
        total_d = item.total_dist or 0
        avg_k = total_k / members
        avg_d = total_d / members
        
        if is_distance:
            dept_stats.append({
                "Tên Phòng ban": dept_name,
                "Sĩ số": members,
                "Tổng KM": round(total_d, 1),
                "KM Trung bình / Người": round(avg_d, 2)
            })
        else:
            dept_stats.append({
                "Tên Phòng ban": dept_name,
                "Sĩ số": members,
                "Tổng KCAL": int(total_k),
                "KCAL Trung bình / Người": round(avg_k, 0)
            })
            
    if is_distance:
        dept_stats = sorted(dept_stats, key=lambda x: x["KM Trung bình / Người"], reverse=True)
        columns_to_keep = ["Hạng", "Tên Phòng ban", "Sĩ số", "Tổng KM", "KM Trung bình / Người"]
    else:
        dept_stats = sorted(dept_stats, key=lambda x: x["KCAL Trung bình / Người"], reverse=True)
        columns_to_keep = ["Hạng", "Tên Phòng ban", "Sĩ số", "Tổng KCAL", "KCAL Trung bình / Người"]

    for idx, d in enumerate(dept_stats, 1):
        d["Hạng"] = idx
        
    df_dept = pd.DataFrame(dept_stats)
    if not df_dept.empty:
        df_dept = df_dept[columns_to_keep]
    else:
        df_dept = pd.DataFrame(columns=columns_to_keep)

    # 3. Lấy dữ liệu BXH Theo bộ môn (Nam / Nữ)
    def get_sport_data(gender: str):
        stats_query = db.query(
            Athlete.full_name,
            Athlete.department,
            Activity.sport_type,
            func.sum(Activity.kcal_burned).label("total_kcal"),
            func.sum(Activity.distance_km).label("total_dist")
        ).join(Activity, Athlete.id == Activity.athlete_id)
        
        if event_id:
            stats_query = stats_query.join(
                CompetitionRegistration,
                (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id)
            )
            
        if is_distance:
            stats = stats_query.filter(Athlete.is_active == True, Athlete.gender == gender, *base_filters)\
             .group_by(Athlete.id, Activity.sport_type)\
             .order_by(Activity.sport_type, func.sum(Activity.distance_km).desc()).all()
        else:
            stats = stats_query.filter(Athlete.is_active == True, Athlete.gender == gender, *base_filters)\
             .group_by(Athlete.id, Activity.sport_type)\
             .order_by(Activity.sport_type, func.sum(Activity.kcal_burned).desc()).all()
        return stats

    sport_male = get_sport_data("Nam")
    sport_female = get_sport_data("Nữ")
    
    sport_records = []
    # Xử lý nam
    current_sport = None
    rank = 1
    for item in sport_male:
        if item.sport_type != current_sport:
            current_sport = item.sport_type
            rank = 1
        sport_records.append({
            "Bộ môn": item.sport_type,
            "Giới tính": "Nam",
            "Hạng": rank,
            "Họ và Tên": item.full_name,
            "Phòng ban": item.department,
            "Quãng đường (km)": round(item.total_dist or 0, 1),
            "Tổng KCAL": int(item.total_kcal or 0)
        })
        rank += 1
        
    # Xử lý nữ
    current_sport = None
    rank = 1
    for item in sport_female:
        if item.sport_type != current_sport:
            current_sport = item.sport_type
            rank = 1
        sport_records.append({
            "Bộ môn": item.sport_type,
            "Giới tính": "Nữ",
            "Hạng": rank,
            "Họ và Tên": item.full_name,
            "Phòng ban": item.department,
            "Quãng đường (km)": round(item.total_dist or 0, 1),
            "Tổng KCAL": int(item.total_kcal or 0)
        })
        rank += 1

    df_sport = pd.DataFrame(sport_records)
    if df_sport.empty:
        df_sport = pd.DataFrame(columns=["Bộ môn", "Giới tính", "Hạng", "Họ và Tên", "Phòng ban", "Quãng đường (km)", "Tổng KCAL"])
    else:
        df_sport = df_sport[["Bộ môn", "Giới tính", "Hạng", "Họ và Tên", "Phòng ban", "Quãng đường (km)", "Tổng KCAL"]]

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df_personal.to_excel(writer, sheet_name='BXH Cá Nhân', index=False)
        df_dept.to_excel(writer, sheet_name='Hiệu Suất Phòng Ban', index=False)
        df_sport.to_excel(writer, sheet_name='BXH Theo Bộ Môn', index=False)
        
        # Căn chỉnh độ rộng cột tự động
        for sheet_name in writer.sheets:
            worksheet = writer.sheets[sheet_name]
            for col in worksheet.columns:
                max_len = max(len(str(cell.value or '')) for cell in col)
                col_letter = col[0].column_letter
                worksheet.column_dimensions[col_letter].width = max(max_len + 3, 12)

    output.seek(0)
    filename = f"Bao_cao_SSO_HC_{start_date}_to_{end_date}.xlsx"
    
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )

@app.get("/admin/export-rewards-excel")
def export_rewards_excel(
    request: Request,
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """
    API xuất báo cáo chi tiết giải thưởng của VĐV phục vụ kế toán chi trả.
    """
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)

    import io
    import time
    import pandas as pd
    from fastapi.responses import StreamingResponse
    from backend.calculations import get_award_info

    parsed_event_id = None
    if event_id is not None and str(event_id).strip():
        try:
            parsed_event_id = int(str(event_id).strip())
        except ValueError:
            pass
    event_id = parsed_event_id

    # 1. Lấy thông tin giải đấu
    selected_event = None
    if event_id:
        selected_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == event_id).first()

    # Lấy các bộ môn được cấu hình cho giải đấu
    allowed_sports = None
    if selected_event:
        allowed_sports = [s.strip() for s in (selected_event.ranking_sports or "All").split(",") if s.strip()]

    is_distance = selected_event and getattr(selected_event, "ranking_metric", "kcal") == "distance"
    metric_unit = "KM" if is_distance else "KCAL"
    event_title = selected_event.title if selected_event else "Tat_Ca_Giai_Dau"

    # 2. Lấy danh sách VĐV
    if event_id:
        athletes = db.query(Athlete).join(
            CompetitionRegistration,
            Athlete.id == CompetitionRegistration.athlete_id
        ).filter(CompetitionRegistration.event_id == event_id, Athlete.is_active == True).all()
    else:
        athletes = db.query(Athlete).filter(Athlete.is_active == True).all()

    # Lấy danh sách phòng ban ẩn giải thưởng của giải đấu này
    hidden_depts = set()
    if event_id:
        hidden_depts = {r.department for r in db.query(HiddenRewardConfig).filter(HiddenRewardConfig.event_id == event_id).all()}

    # 3. Tính toán thành tích và giải thưởng
    data = []
    for ath in athletes:
        act_query = db.query(Activity).filter(Activity.athlete_id == ath.id, _valid_activity_clause())
        if event_id:
            act_query = act_query.filter(Activity.event_id == event_id)
            if allowed_sports and "All" not in allowed_sports:
                act_query = act_query.filter(Activity.sport_type.in_(allowed_sports))
                
        activities = act_query.all()
        
        total_kcal = sum(a.kcal_burned for a in activities) or 0.0
        total_dist = sum(a.distance_km for a in activities) or 0.0
        
        metric_value = total_dist if is_distance else total_kcal
        
        award_info = get_award_info(ath.gender, metric_value, db, event_id=event_id)
        is_sso = (ath.department or "").strip().upper().startswith("SSO")
        is_hidden = (not is_sso) or ((ath.department or "") in hidden_depts)
        reward_amount = 0.0 if is_hidden else award_info.get("reward_amount", 0.0)
        
        data.append({
            "Mã VĐV": ath.id,
            "Họ và Tên": ath.full_name,
            "Tên Strava": ath.strava_name or "Chưa liên kết",
            "Phòng ban": ath.department or "Chưa phân phòng",
            "Giới tính": ath.gender or "Khác",
            f"Tổng thành tích ({metric_unit})": round(metric_value, 2),
            "Số tiền thưởng (VND)": int(reward_amount),
            "Trạng thái": "Ẩn giải thưởng (Không nhận giải)" if is_hidden and award_info.get("reward_amount", 0.0) > 0 else ("Có giải thưởng" if reward_amount > 0 else "Chưa đạt mốc")
        })

    # Sắp xếp danh sách nhận thưởng giảm dần theo Số tiền thưởng và Thành tích
    data = sorted(data, key=lambda x: (x["Số tiền thưởng (VND)"], x[f"Tổng thành tích ({metric_unit})"]), reverse=True)

    # Thêm cột Hạng
    for rank, item in enumerate(data, 1):
        item["Hạng"] = rank

    # Sắp xếp lại cột cho đẹp
    columns = ["Hạng", "Mã VĐV", "Họ và Tên", "Tên Strava", "Phòng ban", "Giới tính", f"Tổng thành tích ({metric_unit})", "Số tiền thưởng (VND)", "Trạng thái"]
    df_rewards = pd.DataFrame(data)
    if not df_rewards.empty:
        df_rewards = df_rewards[columns]
    else:
        df_rewards = pd.DataFrame(columns=columns)

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        if event_id and selected_event:
            # === 1. SHEET 1: Tổng quan & Bộ môn ===
            # Tính KPIs tổng quan
            total_active_athletes = len(athletes)
            
            event_start = getattr(selected_event, "start_date", None) or "2020-01-01"
            event_end = getattr(selected_event, "end_date", None) or "2030-12-31"
            base_act_filters = [
                Activity.event_id == event_id,
                Activity.activity_date >= str(event_start),
                Activity.activity_date <= str(event_end),
                _valid_activity_clause(),
            ]
            
            total_valid_activities = db.query(Activity).filter(*base_act_filters).count()
            total_kcal_burned = db.query(func.sum(Activity.kcal_burned)).filter(*base_act_filters).scalar() or 0.0
            total_distance = db.query(func.sum(Activity.distance_km)).filter(*base_act_filters).scalar() or 0.0
            total_moving_time_min = db.query(func.sum(Activity.moving_time_min)).filter(*base_act_filters).scalar() or 0.0
            total_hours = total_moving_time_min / 60.0
            
            # Tính tổng tiền thưởng cho riêng giải đấu này
            from backend.calculations import get_award_info
            total_reward_val = 0.0
            for ath in athletes:
                act_ath_q = db.query(Activity).filter(Activity.athlete_id == ath.id, Activity.event_id == event_id, _valid_activity_clause())
                if allowed_sports and "All" not in allowed_sports:
                    act_ath_q = act_ath_q.filter(Activity.sport_type.in_(allowed_sports))
                ath_acts = act_ath_q.all()
                ath_kcal = sum(a.kcal_burned for a in ath_acts) or 0.0
                ath_dist = sum(a.distance_km for a in ath_acts) or 0.0
                mv = ath_dist if is_distance else ath_kcal
                aw_info = get_award_info(ath.gender, mv, db, event_id=event_id)
                is_sso = (ath.department or "").strip().upper().startswith("SSO")
                is_hidden = (not is_sso) or ((ath.department or "") in hidden_depts)
                total_reward_val += 0.0 if is_hidden else aw_info.get("reward_amount", 0.0)

            df_kpis = pd.DataFrame([
                {"Thông số": "Tên giải đấu", "Giá trị": selected_event.title},
                {"Thông số": "Thời gian diễn ra", "Giá trị": f"{event_start} -> {event_end}"},
                {"Thông số": "Chỉ số xếp hạng", "Giá trị": "Quãng đường (KM)" if is_distance else "Năng lượng (KCAL)"},
                {"Thông số": "Số VĐV đăng ký tham gia", "Giá trị": total_active_athletes},
                {"Thông số": "Tổng số hoạt động ghi nhận", "Giá trị": total_valid_activities},
                {"Thông số": "Tổng quãng đường", "Giá trị": f"{round(total_distance, 1)} km"},
                {"Thông số": "Tổng năng lượng tiêu hao", "Giá trị": f"{int(total_kcal_burned)} KCAL"},
                {"Thông số": "Tổng thời gian vận động", "Giá trị": f"{round(total_hours, 1)} giờ"},
                {"Thông số": "Tổng chi phí giải thưởng", "Giá trị": f"{int(total_reward_val):,} VNĐ"}
            ])
            df_kpis.to_excel(writer, index=False, sheet_name="Tổng quan & Bộ môn", startrow=0, startcol=0)

            # Query sport stats
            sport_table_query = db.query(
                Activity.sport_type.label("Bộ môn"),
                func.count(Activity.id).label("Số hoạt động"),
                func.sum(Activity.distance_km).label("Tổng KM"),
                func.sum(Activity.kcal_burned).label("Tổng KCAL")
            ).filter(*base_act_filters).group_by(Activity.sport_type).order_by(func.count(Activity.id).desc()).all()
            
            sport_rows = []
            for s in sport_table_query:
                sport_rows.append({
                    "Bộ môn": s[0],
                    "Số hoạt động": s[1] or 0,
                    "Tổng KM": round(s[2] or 0, 1),
                    "Tổng KCAL": int(s[3] or 0)
                })
            df_sports = pd.DataFrame(sport_rows)
            df_sports.to_excel(writer, index=False, sheet_name="Tổng quan & Bộ môn", startrow=12, startcol=0)

            # === 2. SHEET 2: BXH Phòng ban ===
            dept_member_q = db.query(
                Athlete.department,
                func.count(Athlete.id).label("cnt")
            ).join(CompetitionRegistration, (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id))\
             .filter(Athlete.is_active == True)\
             .group_by(Athlete.department).all()
            dept_member_map = {dm.department: dm.cnt for dm in dept_member_q}

            dept_stats_q = db.query(
                Athlete.department,
                func.sum(Activity.kcal_burned).label("total_kcal"),
                func.sum(Activity.distance_km).label("total_dist"),
                func.sum(Activity.moving_time_min).label("total_time"),
                func.count(func.distinct(Athlete.id)).label("active_members")
            ).join(Activity, Athlete.id == Activity.athlete_id)\
             .join(CompetitionRegistration, (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id))\
             .filter(Athlete.is_active == True, *base_act_filters)\
             .group_by(Athlete.department).all()

            dept_ranking = []
            for d in dept_stats_q:
                members = dept_member_map.get(d.department, d.active_members or 1) or 1
                tk = d.total_kcal or 0
                td = d.total_dist or 0
                tt = d.total_time or 0
                dept_ranking.append({
                    "Phòng ban": d.department or "Chưa rõ",
                    "Thành viên": members,
                    "Tham gia thực tế": d.active_members or 0,
                    "Tổng KM": round(td, 1),
                    "Tổng KCAL": int(tk),
                    "Tổng thời gian (giờ)": round(tt / 60.0, 1),
                    "TB KCAL/người": round(tk / members, 0),
                    "TB KM/người": round(td / members, 2)
                })
            if is_distance:
                dept_ranking.sort(key=lambda x: x["TB KM/người"], reverse=True)
            else:
                dept_ranking.sort(key=lambda x: x["TB KCAL/người"], reverse=True)
            for idx, d in enumerate(dept_ranking, 1):
                d["Hạng"] = idx
            
            df_dept = pd.DataFrame(dept_ranking)
            if not df_dept.empty:
                df_dept = df_dept[["Hạng", "Phòng ban", "Thành viên", "Tham gia thực tế", "Tổng KM", "Tổng KCAL", "TB KCAL/người", "TB KM/người"]]
            df_dept.to_excel(writer, index=False, sheet_name="BXH Phòng ban")

            # === 3. SHEET 3: BXH Cá nhân Run-Walk ===
            run_walk_rows = []
            for gender in ["Nam", "Nữ"]:
                rw_query = db.query(
                    Athlete.full_name, Athlete.department,
                    func.sum(Activity.distance_km).label("total_dist"),
                    func.sum(Activity.kcal_burned).label("total_kcal"),
                    func.count(Activity.id).label("act_count")
                ).join(Activity, Athlete.id == Activity.athlete_id)\
                 .join(CompetitionRegistration, (Athlete.id == CompetitionRegistration.athlete_id) & (CompetitionRegistration.event_id == event_id))\
                 .filter(
                     Athlete.is_active == True,
                     Athlete.gender == gender,
                     Activity.sport_type.in_(["Run", "Walk"]),
                     *base_act_filters
                 ).group_by(Athlete.id)\
                 .order_by(func.sum(Activity.distance_km).desc())\
                 .all()
                
                for rank, item in enumerate(rw_query, 1):
                    run_walk_rows.append({
                        "Giới tính": gender,
                        "Hạng": rank,
                        "Họ và Tên": item.full_name,
                        "Phòng ban": item.department or "Chưa rõ",
                        "Tổng quãng đường (KM)": round(item.total_dist or 0, 1),
                        "Tổng năng lượng (KCAL)": int(item.total_kcal or 0),
                        "Số buổi": item.act_count or 0
                    })
            df_runwalk = pd.DataFrame(run_walk_rows)
            df_runwalk.to_excel(writer, index=False, sheet_name="BXH Run-Walk")

            # === 4. SHEET 4: Tỷ lệ Tham gia ===
            participation_rows = []
            for dm in dept_member_q:
                dept_name = dm.department or "Chưa rõ"
                registered = dm.cnt
                active_cnt = db.query(func.count(func.distinct(Activity.athlete_id))).join(
                    Athlete, Athlete.id == Activity.athlete_id
                ).filter(
                    Athlete.department == dm.department,
                    *base_act_filters
                ).scalar() or 0
                rate = round(active_cnt / registered * 100, 1) if registered > 0 else 0.0
                participation_rows.append({
                    "Đơn vị": dept_name,
                    "Số VĐV đăng ký": registered,
                    "Có hoạt động thực tế": active_cnt,
                    "Tỷ lệ tham gia (%)": rate
                })
            participation_rows.sort(key=lambda x: x["Có hoạt động thực tế"], reverse=True)
            df_part = pd.DataFrame(participation_rows)
            df_part.to_excel(writer, index=False, sheet_name="Tỷ lệ tham gia các đơn vị")

            # === 5. SHEET 5: Chi tiết Nhận thưởng ===
            df_rewards.to_excel(writer, index=False, sheet_name="Chi tiết nhận thưởng")
        else:
            # Nếu không lọc giải đấu, xuất sheet mặc định
            df_rewards.to_excel(writer, index=False, sheet_name="Báo cáo giải thưởng")
            
        # Tự động căn chỉnh độ rộng cột trên tất cả các sheet
        for sheet_name in writer.sheets:
            worksheet = writer.sheets[sheet_name]
            for col in worksheet.columns:
                max_len = max(len(str(cell.value or '')) for cell in col)
                col_letter = col[0].column_letter
                worksheet.column_dimensions[col_letter].width = max(max_len + 3, 12)
            
    output.seek(0)

    filename_safe = "".join(c for c in event_title if c.isalnum() or c in (' ', '_', '-')).rstrip()
    filename_safe = filename_safe.replace(' ', '_')
    
    import urllib.parse
    filename = f"Bao_cao_chi_phi_giai_thuong_{filename_safe}_{int(time.time())}.xlsx"
    encoded_filename = urllib.parse.quote(filename)

    headers = {
        'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
    }

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers
    )

@app.get("/admin/export-analytics-word")
def export_analytics_word(
    request: Request,
    event_id: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """
    API Xuất Báo Cáo Sơ Kết Phong Trào Thể Thao ra file Microsoft Word (.docx) chuẩn văn bản hành chính.
    """
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)

    import io
    import docx
    from docx.shared import Inches, Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import qn, nsdecls
    from fastapi.responses import StreamingResponse

    parsed_event_id = None
    if event_id is not None and str(event_id).strip():
        try:
            parsed_event_id = int(str(event_id).strip())
        except ValueError:
            pass
    event_id = parsed_event_id

    selected_event = None
    if event_id:
        selected_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == event_id).first()
    if not selected_event:
        selected_event = db.query(CompetitionEvent).order_by(CompetitionEvent.id.desc()).first()

    if not selected_event:
        raise HTTPException(status_code=404, detail="Không tìm thấy giải đấu để xuất báo cáo Word.")

    doc = docx.Document()
    
    sections = doc.sections
    for s in sections:
        s.top_margin = Inches(0.8)
        s.bottom_margin = Inches(0.8)
        s.left_margin = Inches(0.9)
        s.right_margin = Inches(0.9)

    # Document Header
    p_header = doc.add_paragraph()
    p_header.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r1 = p_header.add_run("CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM\nĐộc lập - Tự do - Hạnh phúc\n")
    r1.font.bold = True
    r1.font.size = Pt(11)
    r1.font.name = "Arial"
    
    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_title = p_title.add_run(f"\nBÁO CÁO SƠ KẾT PHONG TRÀO THỂ THAO\nGIẢI ĐẤU: {selected_event.title.upper()}\n")
    r_title.font.bold = True
    r_title.font.size = Pt(15)
    r_title.font.color.rgb = RGBColor(31, 78, 120)
    r_title.font.name = "Arial"

    p_sub = doc.add_paragraph()
    p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_sub.paragraph_format.space_after = Pt(14)
    r_sub = p_sub.add_run(f"Thời gian sơ kết: {datetime.now().strftime('%d/%m/%Y %H:%M')} | Khung thời gian: {selected_event.start_date or ''} đến {selected_event.end_date or ''}")
    r_sub.font.italic = True
    r_sub.font.size = Pt(10)
    r_sub.font.color.rgb = RGBColor(100, 100, 100)

    summary_text = generate_event_analytics_summary(db, selected_event)
    lines = summary_text.split('\n')

    for line in lines:
        l = line.strip()
        if not l or l.startswith("====") or l.startswith("----"):
            continue
        
        if any(l.startswith(prefix) for prefix in ["🏆", "📊", "🚴", "🏃", "🔥", "🏢", "💰", "📈"]):
            h = doc.add_paragraph()
            h.paragraph_format.space_before = Pt(14)
            h.paragraph_format.space_after = Pt(6)
            r_h = h.add_run(l)
            r_h.font.bold = True
            r_h.font.size = Pt(12.5)
            r_h.font.color.rgb = RGBColor(31, 78, 120)
            r_h.font.name = "Arial"
        elif l.startswith("[NAM]") or l.startswith("[NỮ]") or l.startswith("[NAM - SSO]") or l.startswith("[NỮ - SSO]"):
            p_g = doc.add_paragraph()
            p_g.paragraph_format.space_before = Pt(8)
            p_g.paragraph_format.space_after = Pt(4)
            r_g = p_g.add_run(l)
            r_g.font.bold = True
            r_g.font.size = Pt(11)
            r_g.font.color.rgb = RGBColor(46, 117, 182)
            r_g.font.name = "Arial"
        else:
            p_text = doc.add_paragraph()
            p_text.paragraph_format.space_before = Pt(2)
            p_text.paragraph_format.space_after = Pt(2)
            r_t = p_text.add_run(l)
            r_t.font.size = Pt(10)
            r_t.font.name = "Arial"

    output = io.BytesIO()
    doc.save(output)
    output.seek(0)

    safe_title = "".join(c for c in selected_event.title if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
    filename = f"Bao_Cao_Soket_{safe_title}_{selected_event.id}.docx"
    import urllib.parse
    encoded_filename = urllib.parse.quote(filename)
    headers = {
        'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
    }

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers=headers
    )

@app.get("/strava/webhook")
def strava_webhook_verification(request: Request):
    """
    Xác thực Webhook Subscription từ Strava (Hub Challenge).
    """
    params = request.query_params
    hub_mode = params.get("hub.mode")
    hub_challenge = params.get("hub.challenge")
    hub_verify_token = params.get("hub.verify_token")
    
    EXPECTED_VERIFY_TOKEN = os.getenv("STRAVA_WEBHOOK_VERIFY_TOKEN", "").strip()
    if not EXPECTED_VERIFY_TOKEN:
        raise HTTPException(status_code=503, detail="STRAVA_WEBHOOK_VERIFY_TOKEN is not configured")
    
    if hub_mode == "subscribe" and hub_challenge:
        if hub_verify_token == EXPECTED_VERIFY_TOKEN:
            print("Strava Webhook: Verification successful.")
            return JSONResponse(content={"hub.challenge": hub_challenge})
        else:
            print("Strava Webhook: Verification failed. Invalid verify token.")
            raise HTTPException(status_code=403, detail="Invalid verify token")
            
    raise HTTPException(status_code=400, detail="Bad request")

@app.post("/strava/webhook")
async def strava_webhook_event(request: Request):
    """
    Tiếp nhận sự kiện webhook từ Strava khi có hoạt động mới, cập nhật hoặc xóa.
    """
    if not _rate_limit(request, "strava_webhook", limit=60, window_seconds=60):
        return HTMLResponse(content="RATE_LIMITED", status_code=429)
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return HTMLResponse(content="BAD_PAYLOAD", status_code=400)

        expected_subscription = os.getenv("STRAVA_WEBHOOK_SUBSCRIPTION_ID", "").strip()
        incoming_subscription = str(payload.get("subscription_id") or "").strip()
        if expected_subscription and incoming_subscription != expected_subscription:
            return HTMLResponse(content="INVALID_SUBSCRIPTION", status_code=403)

        object_type = payload.get("object_type")
        aspect_type = payload.get("aspect_type")
        object_id = payload.get("object_id")
        owner_id = payload.get("owner_id")
        if object_type != "activity" or aspect_type not in ("create", "update", "delete") or not object_id or not owner_id:
            return HTMLResponse(content="IGNORED", status_code=200)

        print(f"Strava Webhook: Received {aspect_type} activity event {object_id} for owner {owner_id}.")
        if aspect_type in ("create", "update"):
            print("Strava Webhook: Triggering serialized sync thread...")
            import threading
            threading.Thread(target=run_background_sync, daemon=True).start()
                
        return HTMLResponse(content="EVENT_RECEIVED", status_code=200)
    except Exception as e:
        print(f"Strava Webhook: Error processing webhook event: {e}")
        return HTMLResponse(content="ERROR", status_code=500)

_ALLOWED_EVENT_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".jfif", ".svg", ".bmp"}


async def _save_event_media_uploads(
    banner_file: Optional[UploadFile],
    gallery_files: Optional[list[UploadFile]],
) -> tuple[str, str]:
    import random

    upload_dir = "static/uploads"
    os.makedirs(upload_dir, exist_ok=True)

    banner_path = ""
    if banner_file and banner_file.filename:
        ext = os.path.splitext(banner_file.filename)[1].lower()
        if ext in _ALLOWED_EVENT_IMAGE_EXTS:
            filename = f"event_banner_{int(time.time())}_{random.randint(100, 999)}{ext}"
            file_path = os.path.join(upload_dir, filename)
            content = await banner_file.read()
            save_optimized_image(content, file_path)
            banner_path = f"/static/uploads/{filename}"

    gallery_paths = []
    if gallery_files:
        files_list = gallery_files if isinstance(gallery_files, list) else [gallery_files]
        for idx, g_file in enumerate(files_list):
            if g_file and g_file.filename:
                ext = os.path.splitext(g_file.filename)[1].lower()
                if ext in _ALLOWED_EVENT_IMAGE_EXTS:
                    filename = f"event_gal_{int(time.time())}_{random.randint(100, 999)}_{idx}{ext}"
                    file_path = os.path.join(upload_dir, filename)
                    content = await g_file.read()
                    save_optimized_image(content, file_path)
                    gallery_paths.append(f"/static/uploads/{filename}")

    return banner_path, ",".join(gallery_paths)


@app.post("/admin/events/generate-periodic")
async def admin_generate_periodic_event(
    request: Request,
    source_event_id: int = Form(...),
    period_type: str = Form("quarter"),
    year: Optional[int] = Form(None),
    month: Optional[int] = Form(None),
    quarter: Optional[int] = Form(None),
    start_date: Optional[str] = Form(None),
    end_date: Optional[str] = Form(None),
    title: Optional[str] = Form(None),
    video_url: Optional[str] = Form(None),
    open_slides: Optional[str] = Form("0"),
    banner_file: Optional[UploadFile] = File(None),
    gallery_files: Optional[list[UploadFile]] = File(None),
    db: Session = Depends(get_db),
):
    """Tạo một Sự kiện Lịch sử tổng kết theo Tháng / Quý / Năm / Khoảng ngày từ giải chạy mà không đóng giải nguồn."""
    import urllib.parse

    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)

    source_event = db.query(CompetitionEvent).filter(CompetitionEvent.id == source_event_id).first()
    if not source_event:
        msg = urllib.parse.quote("Không tìm thấy giải đấu nguồn.")
        return RedirectResponse(f"/admin?error={msg}#tab-events", status_code=303)

    try:
        p_start, p_end, p_label = compute_period_bounds(
            period_type=period_type,
            year=year,
            month=month,
            quarter=quarter,
            start_date=start_date,
            end_date=end_date,
            event=source_event,
        )
    except ValueError as val_err:
        msg = urllib.parse.quote(str(val_err))
        return RedirectResponse(f"/admin?error={msg}#tab-events", status_code=303)

    try:
        eff_title = (title or "").strip() or f"Tổng Kết {p_label} - {source_event.title}"
        summary_data = build_event_summary_data(
            db,
            source_event,
            start_date=p_start,
            end_date=p_end,
            period_type=(period_type or "quarter").strip().lower(),
            period_label=p_label,
            custom_title=eff_title,
        )
        summary_text = render_summary_text(summary_data)

        uploaded_banner, gallery_str = await _save_event_media_uploads(banner_file, gallery_files)
        final_banner = uploaded_banner or source_event.banner_image or "/branding/default_banner.jpg"

        archived = ArchivedEvent(
            title=eff_title,
            banner_image=final_banner,
            video_url=(video_url or "").strip() or None,
            summary_text=summary_text,
            gallery_images=gallery_str,
            source_event_id=source_event.id,
            period_type=(period_type or "quarter").strip().lower(),
            period_label=p_label,
            period_start=p_start,
            period_end=p_end,
            snapshot_json=json.dumps(summary_data, ensure_ascii=False),
        )
        db.add(archived)
        db.commit()
        db.refresh(archived)

        if str(open_slides).strip() == "1":
            return RedirectResponse(f"/event/{archived.id}/slides", status_code=303)
        msg = urllib.parse.quote(f"Đã tạo tổng kết {p_label} thành công!")
        return RedirectResponse(f"/admin?success={msg}#tab-events", status_code=303)
    except Exception as exc:
        db.rollback()
        msg = urllib.parse.quote(f"Lỗi khi tạo tổng kết định kỳ: {exc}")
        return RedirectResponse(f"/admin?error={msg}#tab-events", status_code=303)


@app.post("/admin/events/add")
async def admin_add_event(
    request: Request,
    title: str = Form(...),
    video_url: str = Form(None),
    summary_text: str = Form(...),
    banner_file: UploadFile = File(...),
    gallery_files: list[UploadFile] = File(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        from backend.database import ArchivedEvent
        import time
        
        # 1. Lưu ảnh banner đại diện
        banner_path = ""
        if banner_file and banner_file.filename:
            ext = os.path.splitext(banner_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".jfif", ".svg", ".bmp"]:
                filename = f"event_banner_{int(time.time())}{ext}"
                upload_dir = "static/uploads"
                os.makedirs(upload_dir, exist_ok=True)
                file_path = os.path.join(upload_dir, filename)
                with open(file_path, "wb") as f:
                    content = await banner_file.read()
                    f.write(content)
                banner_path = f"/static/uploads/{filename}"
                
        # 2. Lưu album ảnh gallery
        gallery_paths = []
        if gallery_files:
            if not isinstance(gallery_files, list):
                gallery_files = [gallery_files]
            import random
            idx = 0
            for g_file in gallery_files:
                if g_file.filename:
                    ext = os.path.splitext(g_file.filename)[1].lower()
                    if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".jfif", ".svg", ".bmp"]:
                        filename = f"event_gal_{int(time.time())}_{random.randint(100, 999)}_{idx}{ext}"
                        upload_dir = "static/uploads"
                        os.makedirs(upload_dir, exist_ok=True)
                        file_path = os.path.join(upload_dir, filename)
                        content = await g_file.read()
                        with open(file_path, "wb") as f:
                            f.write(content)
                        gallery_paths.append(f"/static/uploads/{filename}")
                        idx += 1
                        
        gallery_str = ",".join(gallery_paths) if gallery_paths else ""
        
        new_event = ArchivedEvent(
            title=title.strip(),
            banner_image=banner_path,
            video_url=video_url.strip() if video_url else None,
            summary_text=summary_text.strip(),
            gallery_images=gallery_str
        )
        db.add(new_event)
        db.commit()
        return RedirectResponse("/admin?success=Thêm sự kiện cũ thành công", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Lỗi khi thêm sự kiện: {str(e)}", status_code=303)

def _is_upload_path_referenced_elsewhere(
    db: Session,
    web_path: Optional[str],
    exclude_archived_id: Optional[int] = None,
) -> bool:
    """Return True if web_path is still referenced by another event, competition, or global config."""
    norm = (web_path or "").strip()
    if not norm:
        return False

    comp_hit = db.query(CompetitionEvent.id).filter(
        (CompetitionEvent.banner_image == norm)
        | (CompetitionEvent.rules_group_qr == norm)
        | (CompetitionEvent.avatar_frame == norm)
    ).first()
    if comp_hit:
        return True

    cfg_hit = db.query(Config.key).filter(
        Config.key.in_(("rules_banner_image", "rules_group_qr")),
        Config.value == norm,
    ).first()
    if cfg_hit:
        return True

    arch_q = db.query(ArchivedEvent.id, ArchivedEvent.banner_image, ArchivedEvent.gallery_images)
    if exclude_archived_id is not None:
        arch_q = arch_q.filter(ArchivedEvent.id != exclude_archived_id)
    for _, b_img, gal in arch_q.all():
        if (b_img or "").strip() == norm:
            return True
        if gal:
            for item in gal.split(","):
                if item.strip() == norm:
                    return True

    return False


@app.post("/admin/events/delete/{event_id}")
def admin_delete_event(event_id: int, request: Request, db: Session = Depends(get_db)):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        from backend.database import ArchivedEvent
        event = db.query(ArchivedEvent).filter(ArchivedEvent.id == event_id).first()
        if not event:
            return RedirectResponse("/admin?error=Không tìm thấy sự kiện", status_code=303)
            
        # Chỉ xóa file ảnh trên đĩa nếu không còn bản ghi nào khác dùng chung
        if event.banner_image and not _is_upload_path_referenced_elsewhere(
            db, event.banner_image, exclude_archived_id=event.id
        ):
            safe_remove_upload(event.banner_image)

        if event.gallery_images:
            for p in event.gallery_images.split(","):
                cleaned = p.strip()
                if cleaned and not _is_upload_path_referenced_elsewhere(
                    db, cleaned, exclude_archived_id=event.id
                ):
                    safe_remove_upload(cleaned)
                    
        db.delete(event)
        db.commit()
        return RedirectResponse("/admin?success=Đã xóa sự kiện cũ thành công", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Lỗi khi xóa: {str(e)}", status_code=303)


@app.post("/admin/events/edit/{event_id}")
async def admin_edit_event(
    event_id: int,
    request: Request,
    title: str = Form(...),
    video_url: str = Form(None),
    summary_text: str = Form(...),
    keep_existing_gallery: bool = Form(False),
    deleted_images: str = Form(""),
    banner_file: UploadFile = File(None),
    gallery_files: list[UploadFile] = File(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        # Chuẩn hóa deleted_images nếu nhận đối tượng Form (do gọi trực tiếp từ test script)
        if not isinstance(deleted_images, str):
            deleted_images = ""
        from backend.database import ArchivedEvent
        import time
        
        event = db.query(ArchivedEvent).filter(ArchivedEvent.id == event_id).first()
        if not event:
            return RedirectResponse("/admin?error=Không tìm thấy sự kiện", status_code=303)
            
        event.title = title.strip()
        event.video_url = video_url.strip() if video_url else None
        event.summary_text = summary_text.strip()

        # Giữ nguyên snapshot số liệu Slide nếu có, chỉ đồng bộ lại tiêu đề
        if getattr(event, "snapshot_json", None):
            try:
                snap = json.loads(event.snapshot_json)
                if isinstance(snap, dict):
                    snap["event_title"] = event.title
                    event.snapshot_json = json.dumps(snap, ensure_ascii=False)
            except (ValueError, TypeError):
                pass
        
        # Xử lý xóa các ảnh được yêu cầu xóa khỏi album
        if deleted_images and event.gallery_images:
            to_delete = [p.strip() for p in deleted_images.split(",") if p.strip()]
            current_images = event.gallery_images.split(",")
            updated_images = []
            for img in current_images:
                if img in to_delete:
                    safe_remove_upload(img)
                else:
                    updated_images.append(img)
            event.gallery_images = ",".join(updated_images)
        
        # 1. Cập nhật banner nếu có upload mới
        if banner_file and banner_file.filename:
            ext = os.path.splitext(banner_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".jfif", ".svg", ".bmp"]:
                import random
                filename = f"event_banner_{int(time.time())}_{random.randint(100, 999)}{ext}"
                upload_dir = "static/uploads"
                os.makedirs(upload_dir, exist_ok=True)
                file_path = os.path.join(upload_dir, filename)
                content = await banner_file.read()
                save_optimized_image(content, file_path)

                # Xóa banner cũ
                if event.banner_image:
                    safe_remove_upload(event.banner_image)
                event.banner_image = f"/static/uploads/{filename}"

        # 2. Xử lý album ảnh gallery
        # Nếu chọn KHÔNG giữ ảnh cũ, xóa tất cả các ảnh cũ khỏi đĩa trước khi lưu ảnh mới
        if not keep_existing_gallery and event.gallery_images:
            for p in event.gallery_images.split(","):
                safe_remove_upload(p)
            event.gallery_images = ""

        # Upload các ảnh gallery mới
        new_gallery_paths = []
        if gallery_files:
            if not isinstance(gallery_files, list):
                gallery_files = [gallery_files]
            import random
            idx = 0
            for g_file in gallery_files:
                if g_file.filename:
                    ext = os.path.splitext(g_file.filename)[1].lower()
                    if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".jfif", ".svg", ".bmp"]:
                        filename = f"event_gal_{int(time.time())}_{random.randint(100, 999)}_{idx}{ext}"
                        upload_dir = "static/uploads"
                        os.makedirs(upload_dir, exist_ok=True)
                        file_path = os.path.join(upload_dir, filename)
                        content = await g_file.read()
                        save_optimized_image(content, file_path)
                        new_gallery_paths.append(f"/static/uploads/{filename}")
                        idx += 1
                        
        if new_gallery_paths:
            if keep_existing_gallery:
                # Giữ lại các ảnh cũ và nối thêm các ảnh mới
                old_paths = event.gallery_images.split(",") if event.gallery_images else []
                old_paths = [p for p in old_paths if p]
                all_paths = old_paths + new_gallery_paths
            else:
                # Thay thế hoàn toàn (ảnh cũ đã được xóa ở trên)
                all_paths = new_gallery_paths
            
            event.gallery_images = ",".join(all_paths) if all_paths else ""
            
        db.commit()
        return RedirectResponse("/admin?success=Cập nhật sự kiện lịch sử thành công#tab-events", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Lỗi khi cập nhật sự kiện: {str(e)}#tab-events", status_code=303)


# --- QUẢN LÝ GIẢI ĐẤU (COMPETITIONS) ---

@app.post("/admin/competitions/add")
async def admin_add_competition(
    request: Request,
    title: str = Form(...),
    strava_club_id: str = Form(""),
    start_date: str = Form(...),
    end_date: str = Form(...),
    description: str = Form(""),
    rules_description: str = Form(""),
    rules_banner_text: str = Form(""),
    rules_general_text: str = Form(""),
    is_active: bool = Form(True),
    reward_type: str = Form("milestone"),
    reward_linear_kcal: float = Form(100.0),
    reward_linear_amount: float = Form(5000.0),
    show_rewards_in_rules: bool = Form(True),
    department_members: str = Form(""),
    ranking_metric: str = Form("kcal"),
    flag_manual_activities: bool = Form(False),
    heartrate_check: bool = Form(False),
    max_rest_ratio: float = Form(1.0),
    banner_file: UploadFile = File(None),
    avatar_frame_file: UploadFile = File(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
        
    try:
        # Xác thực JSON cấu hình sĩ số phòng ban nếu có
        dept_json = department_members.strip()
        if dept_json:
            try:
                import json
                parsed = json.loads(dept_json)
                if not isinstance(parsed, dict):
                    raise ValueError("Cấu hình sĩ số phải là một JSON Object (dạng key-value)")
            except Exception as e:
                return RedirectResponse(f"/admin?error=Lỗi cấu hình sĩ số phòng ban JSON: {str(e)}#tab-competitions", status_code=303)

        import time as time_mod
        # Lưu ảnh banner nếu có
        banner_path = ""
        if banner_file and banner_file.filename:
            ext = os.path.splitext(banner_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif"]:
                filename = f"comp_banner_{int(time_mod.time())}{ext}"
                upload_dir = "static/uploads"
                os.makedirs(upload_dir, exist_ok=True)
                file_path = os.path.join(upload_dir, filename)
                with open(file_path, "wb") as f:
                    content = await banner_file.read()
                    f.write(content)
                banner_path = f"/static/uploads/{filename}"
        
        ranking_sports_str = "All"

        new_comp = CompetitionEvent(
            title=title.strip(),
            strava_club_id=extract_strava_club_id(strava_club_id),
            start_date=start_date.strip(),
            end_date=end_date.strip(),
            is_active=is_active,
            description=description.strip(),
            banner_image=banner_path,
            rules_description=rules_description.strip(),
            rules_banner_text=rules_banner_text.strip(),
            rules_general_text=rules_general_text.strip(),
            reward_type=reward_type.strip(),
            reward_linear_kcal=reward_linear_kcal,
            reward_linear_amount=reward_linear_amount,
            show_rewards_in_rules=show_rewards_in_rules,
            department_members=dept_json if dept_json else None,
            ranking_metric=ranking_metric.strip(),
            ranking_sports=ranking_sports_str,
            flag_manual_activities=flag_manual_activities,
            heartrate_check=heartrate_check,
            max_rest_ratio=max_rest_ratio
        )
        db.add(new_comp)
        db.flush() # Sinh ID cho new_comp trước khi lưu ảnh

        # Xử lý khung viền avatar riêng nếu có tải lên
        if avatar_frame_file and avatar_frame_file.filename:
            ext = os.path.splitext(avatar_frame_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp"]:
                from io import BytesIO
                from PIL import Image
                
                os.makedirs("static/uploads/frames", exist_ok=True)
                frame_filename = f"event_{new_comp.id}_frame.png"
                frame_filepath = os.path.join("static/uploads/frames", frame_filename)
                
                content = await avatar_frame_file.read()
                img = Image.open(BytesIO(content))
                
                # Gọi helper đục lỗ nếu là ảnh đặc
                processed_img = duc_lo_frame_neu_duc(img, scale=0.72)
                processed_img.save(frame_filepath, "PNG")
                
                new_comp.avatar_frame = f"/static/uploads/frames/{frame_filename}"

        db.commit()
        return RedirectResponse("/admin?success=Thêm giải đấu mới thành công#tab-competitions", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Lỗi khi thêm giải đấu: {str(e)}#tab-competitions", status_code=303)


@app.post("/admin/competitions/edit/{comp_id}")
async def admin_edit_competition(
    comp_id: int,
    request: Request,
    title: str = Form(...),
    strava_club_id: str = Form(""),
    start_date: str = Form(...),
    end_date: str = Form(...),
    description: str = Form(""),
    rules_description: str = Form(""),
    rules_banner_text: str = Form(""),
    rules_general_text: str = Form(""),
    is_active: bool = Form(True),
    reward_type: str = Form("milestone"),
    reward_linear_kcal: float = Form(100.0),
    reward_linear_amount: float = Form(5000.0),
    show_rewards_in_rules: bool = Form(True),
    department_members: str = Form(""),
    ranking_metric: str = Form("kcal"),
    flag_manual_activities: bool = Form(False),
    heartrate_check: bool = Form(False),
    max_rest_ratio: float = Form(1.0),
    banner_file: UploadFile = File(None),
    avatar_frame_file: UploadFile = File(None),
    db: Session = Depends(get_db)
):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
    
    comp = db.query(CompetitionEvent).filter(CompetitionEvent.id == comp_id).first()
    if not comp:
        return RedirectResponse("/admin?error=Không tìm thấy giải đấu", status_code=303)
    
    try:
        # Xác thực JSON cấu hình sĩ số phòng ban nếu có
        dept_json = department_members.strip()
        if dept_json:
            try:
                parsed = json.loads(dept_json)
                if not isinstance(parsed, dict):
                    raise ValueError("Cấu hình sĩ số phải là một JSON Object (dạng key-value)")
            except Exception as e:
                return RedirectResponse(f"/admin?error=Lỗi cấu hình sĩ số phòng ban JSON: {str(e)}#tab-competitions", status_code=303)

        import time as time_mod
        ranking_sports_str = "All"
        was_active = bool(comp.is_active)

        comp.title = title.strip()
        comp.strava_club_id = extract_strava_club_id(strava_club_id)
        comp.start_date = start_date.strip()
        comp.end_date = end_date.strip()
        comp.is_active = is_active
        comp.description = description.strip()
        comp.rules_description = rules_description.strip()
        comp.rules_banner_text = rules_banner_text.strip()
        comp.rules_general_text = rules_general_text.strip()
        comp.reward_type = reward_type.strip()
        comp.reward_linear_kcal = reward_linear_kcal
        comp.reward_linear_amount = reward_linear_amount
        comp.show_rewards_in_rules = show_rewards_in_rules
        comp.department_members = dept_json if dept_json else None
        comp.ranking_metric = ranking_metric.strip()
        comp.ranking_sports = ranking_sports_str
        comp.flag_manual_activities = flag_manual_activities
        comp.heartrate_check = heartrate_check
        comp.max_rest_ratio = max_rest_ratio
        
        # Cập nhật banner nếu có upload mới
        if banner_file and banner_file.filename:
            ext = os.path.splitext(banner_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp", ".gif"]:
                filename = f"comp_banner_{int(time_mod.time())}{ext}"
                upload_dir = "static/uploads"
                os.makedirs(upload_dir, exist_ok=True)
                file_path = os.path.join(upload_dir, filename)
                content = await banner_file.read()
                save_optimized_image(content, file_path)
                # Xóa banner cũ nếu có
                if comp.banner_image:
                    safe_remove_upload(comp.banner_image)
                comp.banner_image = f"/static/uploads/{filename}"
        
        # Cập nhật khung viền avatar riêng nếu có tải lên mới
        if avatar_frame_file and avatar_frame_file.filename:
            ext = os.path.splitext(avatar_frame_file.filename)[1].lower()
            if ext in [".png", ".jpg", ".jpeg", ".webp"]:
                from io import BytesIO
                from PIL import Image
                
                os.makedirs("static/uploads/frames", exist_ok=True)
                frame_filename = f"event_{comp.id}_frame.png"
                frame_filepath = os.path.join("static/uploads/frames", frame_filename)
                
                content = await avatar_frame_file.read()
                img = Image.open(BytesIO(content))
                
                # Gọi helper đục lỗ
                processed_img = duc_lo_frame_neu_duc(img, scale=0.72)
                processed_img.save(frame_filepath, "PNG")
                
                comp.avatar_frame = f"/static/uploads/frames/{frame_filename}"
        
        db.commit()

        auto_archived = False
        if was_active and not comp.is_active:
            archive_competition_event(db, comp)
            auto_archived = True
        elif not comp.is_active and comp.end_date:
            today_vn = (datetime.now(timezone.utc) + timedelta(hours=7)).strftime("%Y-%m-%d")
            existing_full = db.query(ArchivedEvent).filter(
                ArchivedEvent.source_event_id == comp.id,
                ArchivedEvent.period_type == "full_event",
            ).first()
            if not existing_full and len(comp.end_date.strip()) == 10 and comp.end_date.strip() < today_vn:
                archive_competition_event(db, comp)
                auto_archived = True

        if auto_archived:
            return RedirectResponse("/admin?success=Cập nhật giải đấu và tự động tạo Slide tổng kết thành công#tab-competitions", status_code=303)
        return RedirectResponse("/admin?success=Cập nhật giải đấu thành công#tab-competitions", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Lỗi cập nhật giải đấu: {str(e)}#tab-competitions", status_code=303)


@app.post("/admin/competitions/delete/{comp_id}")
def admin_delete_competition(comp_id: int, request: Request, db: Session = Depends(get_db)):
    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)
    
    comp = db.query(CompetitionEvent).filter(CompetitionEvent.id == comp_id).first()
    if not comp:
        return RedirectResponse("/admin?error=Không tìm thấy giải đấu", status_code=303)
    
    try:
        # Xóa banner trên đĩa
        if comp.banner_image:
            safe_remove_upload(comp.banner_image)
        
        # 1. Hủy liên kết hoạt động thuộc giải chạy này bằng cách đặt event_id = None
        db.query(Activity).filter(Activity.event_id == comp_id).update({Activity.event_id: None}, synchronize_session=False)
        
        # 2. Xóa sạch các đăng ký của giải đấu này
        db.query(CompetitionRegistration).filter(CompetitionRegistration.event_id == comp_id).delete()
        
        # 3. Xóa sạch các cấu hình riêng liên quan đến giải đấu này
        db.query(MetsRule).filter(MetsRule.event_id == comp_id).delete()
        db.query(RewardRule).filter(RewardRule.event_id == comp_id).delete()
        
        from backend.database import BadgeRule
        db.query(BadgeRule).filter(BadgeRule.event_id == comp_id).delete()
        db.query(EventMultiplier).filter(EventMultiplier.event_id == comp_id).delete()
        
        # 4. Xóa giải đấu ra khỏi bảng competition_events
        db.delete(comp)
        db.commit()
        return RedirectResponse("/admin?success=Đã xóa giải đấu và tất cả hoạt động liên quan#tab-competitions", status_code=303)
    except Exception as e:
        db.rollback()
        return RedirectResponse(f"/admin?error=Lỗi khi xóa giải đấu: {str(e)}#tab-competitions", status_code=303)


def generate_event_analytics_summary(
    db: Session,
    event: CompetitionEvent,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    period_type: str = "full_event",
    period_label: Optional[str] = None,
    custom_title: Optional[str] = None,
) -> str:
    """Tự động tổng hợp đầy đủ dữ liệu thống kê phân tích của giải đấu thành văn bản vinh danh chi tiết."""
    data = build_event_summary_data(
        db,
        event,
        start_date=start_date,
        end_date=end_date,
        period_type=period_type,
        period_label=period_label,
        custom_title=custom_title,
    )
    return render_summary_text(data)


def archive_competition_event(
    db: Session,
    event: CompetitionEvent,
    video_url: Optional[str] = None,
    banner_image: Optional[str] = None,
    gallery_images: Optional[str] = None,
) -> ArchivedEvent:
    """Chuyển giải đấu thành Sự kiện Lịch sử và lưu kết quả thống kê phân tích kèm snapshot slide."""
    from backend.database import ArchivedEvent
    p_start, p_end, p_label = compute_period_bounds("full_event", event=event)
    summary_data = build_event_summary_data(
        db,
        event,
        start_date=p_start,
        end_date=p_end,
        period_type="full_event",
        period_label=p_label,
    )
    summary_text = render_summary_text(summary_data)
    snapshot_str = json.dumps(summary_data, ensure_ascii=False)

    # Ưu tiên khớp theo source_event_id + period_type='full_event', tránh ghi đè tổng kết định kỳ tháng/quý/năm
    archived = db.query(ArchivedEvent).filter(
        ArchivedEvent.source_event_id == event.id,
        ArchivedEvent.period_type == "full_event",
    ).first()
    if not archived:
        archived = db.query(ArchivedEvent).filter(
            ArchivedEvent.title == event.title.strip(),
            (ArchivedEvent.period_type == None) | (ArchivedEvent.period_type == "") | (ArchivedEvent.period_type == "full_event"),
        ).first()

    clean_video = (video_url or "").strip() or None
    clean_banner = (banner_image or "").strip()
    clean_gallery = ",".join([p.strip() for p in (gallery_images or "").split(",") if p.strip()])

    if archived:
        archived.summary_text = summary_text
        archived.source_event_id = event.id
        archived.period_type = "full_event"
        archived.period_label = p_label
        archived.period_start = p_start
        archived.period_end = p_end
        archived.snapshot_json = snapshot_str
        if clean_banner:
            archived.banner_image = clean_banner
        elif event.banner_image and not archived.banner_image:
            archived.banner_image = event.banner_image
        if clean_video:
            archived.video_url = clean_video
        if clean_gallery:
            existing_imgs = [p.strip() for p in (archived.gallery_images or "").split(",") if p.strip()]
            merged = existing_imgs + [p for p in clean_gallery.split(",") if p not in existing_imgs]
            archived.gallery_images = ",".join(merged)
    else:
        archived = ArchivedEvent(
            title=event.title.strip(),
            banner_image=clean_banner or event.banner_image or "/branding/LOGO_A2.png",
            summary_text=summary_text,
            video_url=clean_video,
            gallery_images=clean_gallery,
            source_event_id=event.id,
            period_type="full_event",
            period_label=p_label,
            period_start=p_start,
            period_end=p_end,
            snapshot_json=snapshot_str,
        )
        db.add(archived)

    event.is_active = False
    db.commit()
    db.refresh(archived)
    return archived


def auto_archive_ended_competitions(db: Session, today_iso: Optional[str] = None) -> list[ArchivedEvent]:
    """Tự động đóng và tạo Sự kiện Lịch sử + Slide tổng kết cho các giải đấu đã qua ngày kết thúc."""
    import re as _re

    if not today_iso:
        today_iso = (datetime.now(timezone.utc) + timedelta(hours=7)).strftime("%Y-%m-%d")

    active_comps = db.query(CompetitionEvent).filter(CompetitionEvent.is_active == True).all()
    created: list[ArchivedEvent] = []
    for comp in active_comps:
        end_str = (comp.end_date or "").strip()
        if not _re.match(r"^\d{4}-\d{2}-\d{2}$", end_str):
            continue
        if end_str < today_iso:
            try:
                archived = archive_competition_event(db, comp)
                created.append(archived)
                print(f"Auto Archive: Ended competition '{comp.title}' (end_date={end_str}) -> ArchivedEvent #{archived.id}")
            except Exception as exc:
                db.rollback()
                print(f"Auto Archive: Error archiving competition #{comp.id} '{comp.title}': {exc}")
    return created


def run_auto_archive_ended_competitions() -> int:
    """Wrapper mở session DB riêng cho background sync / scheduler khi tự động tổng kết giải hết hạn."""
    db = SessionLocal()
    try:
        archived_list = auto_archive_ended_competitions(db)
        return len(archived_list)
    except Exception as exc:
        print(f"Auto Archive Runner Error: {exc}")
        return 0
    finally:
        db.close()


@app.post("/admin/competitions/archive/{comp_id}")
async def admin_archive_competition(
    comp_id: int,
    request: Request,
    video_url: Optional[str] = Form(None),
    open_slides: Optional[str] = Form("0"),
    banner_file: Optional[UploadFile] = File(None),
    gallery_files: Optional[list[UploadFile]] = File(None),
    db: Session = Depends(get_db),
):
    """API kết thúc giải đấu, lưu vào Sự kiện Lịch sử kèm video/hình ảnh tùy chọn và tạo Slide tổng kết."""
    import urllib.parse

    admin = get_admin_session(request, db)
    if not admin:
        return RedirectResponse("/admin?error=Chua dang nhap", status_code=303)

    comp = db.query(CompetitionEvent).filter(CompetitionEvent.id == comp_id).first()
    if not comp:
        return RedirectResponse("/admin?error=Không tìm thấy giải đấu#tab-competitions", status_code=303)

    try:
        uploaded_banner, gallery_str = await _save_event_media_uploads(banner_file, gallery_files)
        archived = archive_competition_event(
            db,
            comp,
            video_url=video_url,
            banner_image=uploaded_banner or None,
            gallery_images=gallery_str or None,
        )
        if str(open_slides or "0").strip() == "1":
            return RedirectResponse(f"/event/{archived.id}/slides", status_code=303)
        msg = urllib.parse.quote("Đã kết thúc giải đấu và tạo Sự kiện Lịch sử + Slide tổng kết thành công!")
        return RedirectResponse(f"/admin?success={msg}#tab-events", status_code=303)
    except Exception as e:
        db.rollback()
        msg = urllib.parse.quote(f"Lỗi khi chuyển giải đấu: {e}")
        return RedirectResponse(f"/admin?error={msg}#tab-competitions", status_code=303)



def run_sync_single_in_background(comp_id: int):
    try:
        res = sync_club_activities(event_id=comp_id)
        if res.get("status") in ("success", "partial"):
            _deduplicate_if_sync_idle()
    except Exception as e:
        print(f"Background Sync Single: Error: {e}")


@app.post("/admin/competitions/sync/{comp_id}")
def admin_sync_competition(comp_id: int, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """API đồng bộ thủ công cho một giải đấu cụ thể (chạy dưới nền)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
    
    background_tasks.add_task(run_sync_single_in_background, comp_id)
    
    return JSONResponse(content={
        "status": "success",
        "message": "Yêu cầu đồng bộ giải đấu đã được gửi! Hệ thống đang tải dữ liệu ngầm dưới nền. Vui lòng đợi khoảng 1 phút rồi tải lại trang để xem kết quả cập nhật."
    })


# --- SUPPORT TICKETS API ---
@app.post("/api/support")
async def api_submit_support(request: Request, db: Session = Depends(get_db)):
    """API gửi phản hồi hoặc báo lỗi từ giao diện người dùng (có rate limit chống spam)."""
    if not _rate_limit(request, "support", limit=5, window_seconds=600):
        return JSONResponse(status_code=429, content={"status": "error", "message": "Bạn gửi phản hồi quá nhanh. Vui lòng thử lại sau."})
    try:
        data = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Dữ liệu JSON không hợp lệ."})

    if not isinstance(data, dict):
        return JSONResponse(status_code=400, content={"status": "error", "message": "Định dạng dữ liệu phản hồi không hợp lệ."})

    raw_athlete = data.get("athlete_name")
    raw_contact = data.get("contact_info")
    raw_content = data.get("content")
    for field_val in (raw_athlete, raw_contact, raw_content):
        if field_val is not None and not isinstance(field_val, str):
            return JSONResponse(status_code=400, content={"status": "error", "message": "Trường dữ liệu phải là chuỗi ký tự."})

    athlete_name = (raw_athlete or "").strip()
    contact_info = (raw_contact or "").strip()
    content = (raw_content or "").strip()

    if not content:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Nội dung phản hồi không được để trống."})
    if len(content) > 5000 or len(athlete_name) > 200 or len(contact_info) > 300:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Nội dung phản hồi vượt quá giới hạn cho phép."})

    try:
        ticket = SupportTicket(
            athlete_name=athlete_name,
            contact_info=contact_info,
            content=content,
            status="pending"
        )
        db.add(ticket)
        db.commit()
        db.refresh(ticket)
        return {"status": "success", "message": "Gửi phản hồi thành công! Cảm ơn bạn đã đóng góp ý kiến."}
    except Exception as exc:
        db.rollback()
        print(f"Support ticket save error: {exc}")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Lỗi hệ thống khi lưu phản hồi. Vui lòng thử lại sau."})

# --- ATHLETE CONNECTION STATUS API ---
@app.get("/api/athlete/status/{athlete_id}")
def get_athlete_connection_status(athlete_id: int, db: Session = Depends(get_db)):
    """API kiểm tra xem VĐV đã liên kết Strava cá nhân chưa."""
    athlete = db.query(Athlete).filter(Athlete.id == athlete_id).first()
    if not athlete:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Không tìm thấy vận động viên."})
    
    is_linked = bool(athlete.strava_refresh_token)
    return {
        "status": "success",
        "id": athlete.id,
        "full_name": athlete.full_name,
        "is_linked": is_linked
    }

@app.get("/api/athlete/search-connection")
def search_athlete_connection(q: str, request: Request, db: Session = Depends(get_db)):
    """API tìm kiếm VĐV theo tên để kiểm tra trạng thái liên kết Strava."""
    q = (q or "").strip()
    if not q:
        return {"status": "success", "results": []}
        
    # Tìm kiếm theo tên (không phân biệt hoa thường và tìm kiếm tương đối)
    athletes = db.query(Athlete).filter(
        Athlete.full_name.like(f"%{q}%")
    ).limit(10).all()
    
    configs = get_config_dict(db)
    client_id = configs.get("strava_client_id")
    
    # Lấy app_url để sinh redirect_uri
    app_url = APP_URL
    if not app_url:
        host = request.headers.get("host", "localhost:8080")
        scheme = "https" if request.headers.get("x-forwarded-proto") == "https" else "http"
        app_url = f"{scheme}://{host}"
    
    results = []
    for ath in athletes:
        is_linked = bool(ath.strava_refresh_token)
        auth_url = f"/connect-existing/start/{ath.id}" if client_id else ""
            
        results.append({
            "id": ath.id,
            "full_name": ath.full_name,
            "department": ath.department or "Chưa rõ",
            "is_linked": is_linked,
            "auth_url": auth_url
        })
        
    return {"status": "success", "results": results}

@app.get("/admin/api/support")
def admin_list_support(request: Request, db: Session = Depends(get_db)):
    """API lấy danh sách các phản hồi hỗ trợ (yêu cầu admin)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
    
    tickets = db.query(SupportTicket).order_by(SupportTicket.created_at.desc()).all()
    
    # Định dạng kết quả trả về
    res = []
    for t in tickets:
        res.append({
            "id": t.id,
            "athlete_name": t.athlete_name or "Ẩn danh",
            "contact_info": t.contact_info or "",
            "content": t.content,
            "created_at": t.created_at.strftime("%Y-%m-%d %H:%M:%S") if t.created_at else "",
            "status": t.status,
            "admin_notes": t.admin_notes or "",
            "resolved_at": t.resolved_at.strftime("%Y-%m-%d %H:%M:%S") if t.resolved_at else ""
        })
    return JSONResponse(content=res)

@app.post("/admin/api/support/{ticket_id}/resolve")
async def admin_resolve_support(ticket_id: int, request: Request, db: Session = Depends(get_db)):
    """API cập nhật trạng thái phản hồi hỗ trợ (yêu cầu admin)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
    
    ticket = db.query(SupportTicket).filter(SupportTicket.id == ticket_id).first()
    if not ticket:
        return JSONResponse(status_code=404, content={"error": "Không tìm thấy phản hồi"})
        
    try:
        data = await request.json()
        status = data.get("status", "resolved")
        admin_notes = data.get("admin_notes", "").strip()
        
        ticket.status = status
        ticket.admin_notes = admin_notes
        if status in ("resolved", "processed"):
            ticket.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
        else:
            ticket.resolved_at = None
            
        db.commit()
        return {"status": "success", "message": "Cập nhật phản hồi thành công."}
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi cập nhật: {str(e)}"})

@app.delete("/admin/api/support/{ticket_id}")
def admin_delete_support(ticket_id: int, request: Request, db: Session = Depends(get_db)):
    """API xóa phản hồi hỗ trợ (yêu cầu admin)."""
    admin_session = get_admin_session(request, db)
    if not admin_session:
        return JSONResponse(status_code=401, content={"error": "Chưa đăng nhập admin"})
        
    ticket = db.query(SupportTicket).filter(SupportTicket.id == ticket_id).first()
    if not ticket:
        return JSONResponse(status_code=404, content={"error": "Không tìm thấy phản hồi"})
        
    try:
        db.delete(ticket)
        db.commit()
        return {"status": "success", "message": "Xóa phản hồi thành công."}
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": f"Lỗi khi xóa: {str(e)}"})

def _check_database_ready():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, None
    except Exception as exc:
        print(f"Readiness DB check failed: {exc}")
        return False, "database_unavailable"


# SSO-PLATFORM-STANDARDIZER-START
# Managed by SSO Platform. Keep business logic outside this block.
_SSO_PLATFORM_DEPENDENCIES = []

def _sso_platform_dependency_rows():
    import os as _os
    db_ok, db_err = _check_database_ready()
    rows = [{
        "name": "database",
        "required": True,
        "configured": True,
        "healthy": db_ok,
        **({"error": db_err} if db_err else {}),
    }]
    for d in _SSO_PLATFORM_DEPENDENCIES:
        configured = bool(d.get("base_url_env") and _os.getenv(d["base_url_env"]))
        rows.append({**d, "configured": configured, "healthy": configured})
    return rows

@app.get("/healthz")
def _sso_platform_healthz():
    return {"status": "ok", "service": "sso-hc"}

@app.get("/readyz")
def _sso_platform_readyz():
    rows = _sso_platform_dependency_rows()
    unready = [
        d for d in rows
        if d.get("required") and (not d.get("configured") or not d.get("healthy", True))
    ]
    if unready:
        return JSONResponse(status_code=503, content={"status": "not_ready", "service": "sso-hc", "dependencies": rows})
    return {"status": "ready", "service": "sso-hc", "dependencies": rows}

@app.get("/api/platform/v1/dependencies")
def _sso_platform_dependencies():
    rows = _sso_platform_dependency_rows()
    ok = all(
        (not d.get("required")) or (d.get("configured") and d.get("healthy", True))
        for d in rows
    )
    return {"status": "ok" if ok else "degraded", "dependencies": rows}
# SSO-PLATFORM-STANDARDIZER-END

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8008"))
    uvicorn.run("backend.main:app", host="127.0.0.1", port=port, reload=True)
