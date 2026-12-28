import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend import auth as auth_mod
from backend import main as main_mod
from backend.database import (
    Activity,
    ArchivedEvent,
    Athlete,
    Base,
    CompetitionEvent,
    CompetitionRegistration,
    RewardRule,
)
from backend.summary_analytics import (
    build_event_summary_data,
    compute_period_bounds,
    enrich_legacy_slide_data_from_db,
    parse_legacy_summary_text,
    render_summary_text,
)


class PeriodicSummarySlidesTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "periodic_summary_test.db")
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(self.engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmpdir.cleanup()

    def _override_get_db(self):
        session = self.Session()
        try:
            yield session
        finally:
            session.close()

    def _seed_ongoing_competition_with_q3_and_q4_data(self):
        comp = CompetitionEvent(
            title="SSO's HC 2026",
            strava_club_id="12345",
            start_date="2026-01-01",
            end_date="2026-12-31",
            is_active=True,
            ranking_metric="kcal",
            ranking_sports="All",
        )
        self.db.add(comp)
        self.db.commit()
        self.db.refresh(comp)

        a1 = Athlete(
            full_name="Nguyễn Văn Minh",
            department="SSO - Điều độ",
            gender="Nam",
            weight=68.0,
            strava_name="Minh NV",
            is_active=True,
        )
        a2 = Athlete(
            full_name="Trần Thị Hoa <script>alert(1)</script>",
            department="Khách mời A1",
            gender="Nữ",
            weight=54.0,
            strava_name="Hoa TT",
            is_active=True,
        )
        self.db.add_all([a1, a2])
        self.db.commit()
        self.db.refresh(a1)
        self.db.refresh(a2)

        self.db.add_all([
            CompetitionRegistration(athlete_id=a1.id, event_id=comp.id),
            CompetitionRegistration(athlete_id=a2.id, event_id=comp.id),
            RewardRule(event_id=comp.id, gender="Nam", kcal_threshold=500.0, reward_amount=200000.0),
        ])

        # Hoạt động Quý 3/2026 (không được lọt vào tổng kết Quý 4/2026)
        self.db.add(Activity(
            id="act_q3_1",
            athlete_id=a1.id,
            event_id=comp.id,
            athlete_name_raw="Minh NV",
            name="Chạy tháng 8",
            type="Run",
            sport_type="Run",
            distance_km=20.0,
            moving_time_min=120.0,
            elapsed_time_min=125.0,
            pace_min_km=6.0,
            elevation_gain_m=50.0,
            activity_date="2026-08-15",
            activity_time="06:00",
            kcal_burned=1200.0,
            mets_value=9.0,
            is_suspicious=False,
        ))

        # Hoạt động Quý 4/2026 (hợp lệ)
        self.db.add_all([
            Activity(
                id="act_q4_1",
                athlete_id=a1.id,
                event_id=comp.id,
                athlete_name_raw="Minh NV",
                name="Long Run Tháng 10",
                type="Run",
                sport_type="Run",
                distance_km=12.5,
                moving_time_min=75.0,
                elapsed_time_min=78.0,
                pace_min_km=6.0,
                elevation_gain_m=30.0,
                activity_date="2026-10-18",
                activity_time="05:45",
                kcal_burned=750.0,
                mets_value=9.0,
                is_suspicious=False,
            ),
            Activity(
                id="act_q4_2",
                athlete_id=a2.id,
                event_id=comp.id,
                athlete_name_raw="Hoa TT",
                name="Đạp xe Tháng 11",
                type="Ride",
                sport_type="Ride",
                distance_km=30.0,
                moving_time_min=90.0,
                elapsed_time_min=95.0,
                pace_min_km=3.0,
                elevation_gain_m=80.0,
                activity_date="2026-11-12",
                activity_time="06:30",
                kcal_burned=600.0,
                mets_value=7.0,
                is_suspicious=False,
            ),
            # Hoạt động nghi vấn gian lận (phải bị loại trừ)
            Activity(
                id="act_q4_bad",
                athlete_id=a1.id,
                event_id=comp.id,
                athlete_name_raw="Minh NV",
                name="Gian lận tốc độ",
                type="Run",
                sport_type="Run",
                distance_km=50.0,
                moving_time_min=60.0,
                elapsed_time_min=60.0,
                pace_min_km=1.2,
                elevation_gain_m=0.0,
                activity_date="2026-12-01",
                activity_time="07:00",
                kcal_burned=3000.0,
                mets_value=15.0,
                is_suspicious=True,
            ),
        ])
        self.db.commit()
        return comp

    def test_compute_period_bounds_variants(self):
        self.assertEqual(
            compute_period_bounds("month", year=2024, month=2),
            ("2024-02-01", "2024-02-29", "Tháng 02/2024"),
        )
        self.assertEqual(
            compute_period_bounds("month", year=2026, month=2),
            ("2026-02-01", "2026-02-28", "Tháng 02/2026"),
        )
        self.assertEqual(
            compute_period_bounds("quarter", year=2026, quarter=4),
            ("2026-10-01", "2026-12-31", "Quý 4/2026"),
        )
        self.assertEqual(
            compute_period_bounds("year", year=2026),
            ("2026-01-01", "2026-12-31", "Năm 2026"),
        )
        self.assertEqual(
            compute_period_bounds("custom", start_date="2026-10-05", end_date="2026-11-20"),
            ("2026-10-05", "2026-11-20", "Giai đoạn 05/10/2026 – 20/11/2026"),
        )
        with self.assertRaises(ValueError):
            compute_period_bounds("custom", start_date="2026-12-01", end_date="2026-10-01")

    def test_build_event_summary_data_filters_q4_only_and_handles_empty(self):
        comp = self._seed_ongoing_competition_with_q3_and_q4_data()
        q4_start, q4_end, q4_label = compute_period_bounds("quarter", year=2026, quarter=4, event=comp)
        data = build_event_summary_data(
            self.db,
            comp,
            start_date=q4_start,
            end_date=q4_end,
            period_type="quarter",
            period_label=q4_label,
            custom_title="Tổng Kết Quý 4/2026 - SSO's HC 2026",
        )
        self.assertTrue(data["has_data"])
        self.assertEqual(data["period_label"], "Quý 4/2026")
        self.assertEqual(data["kpis"]["total_activities"], 2)
        self.assertEqual(data["kpis"]["total_distance_km"], 42.5)
        self.assertEqual(data["kpis"]["total_kcal"], 1350)
        self.assertEqual(data["kpis"]["sso_kcal"], 750)
        self.assertEqual(data["kpis"]["non_sso_kcal"], 600)
        self.assertEqual(data["kpis"]["total_reward_amount"], 200000)
        self.assertEqual([m["month"] for m in data["monthly_trend"]], ["2026-10", "2026-11"])

        text = render_summary_text(data)
        self.assertIn("📊 1. TỔNG QUAN GIẢI ĐẤU:", text)
        self.assertIn("2026-10-01 đến 2026-12-31", text)

        # Kỳ không có dữ liệu (Quý 1/2026): không được bịa số
        q1_start, q1_end, q1_label = compute_period_bounds("quarter", year=2026, quarter=1, event=comp)
        empty_data = build_event_summary_data(
            self.db, comp, start_date=q1_start, end_date=q1_end, period_type="quarter", period_label=q1_label
        )
        self.assertFalse(empty_data["has_data"])
        self.assertEqual(empty_data["kpis"]["total_activities"], 0)
        self.assertEqual(empty_data["kpis"]["total_kcal"], 0)

    def test_generate_periodic_endpoint_keeps_source_active_and_renders_slides(self):
        comp = self._seed_ongoing_competition_with_q3_and_q4_data()
        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        try:
            client = TestClient(main_mod.app)

            # Chưa đăng nhập admin -> bị từ chối
            unauth = client.post(
                "/admin/events/generate-periodic",
                data={"source_event_id": comp.id, "period_type": "quarter", "year": 2026, "quarter": 4},
                follow_redirects=False,
            )
            self.assertEqual(unauth.status_code, 303)
            self.assertIn("/admin?error=", unauth.headers["location"])

            # Đăng nhập admin
            token = auth_mod.create_admin_session(self.db, "admin_test")
            client.cookies.set(auth_mod.COOKIE_NAME, token)

            res = client.post(
                "/admin/events/generate-periodic",
                data={
                    "source_event_id": comp.id,
                    "period_type": "quarter",
                    "year": 2026,
                    "quarter": 4,
                    "open_slides": "1",
                },
                follow_redirects=False,
            )
            self.assertEqual(res.status_code, 303)
            loc = res.headers["location"]
            self.assertRegex(loc, r"^/event/\d+/slides$")

            created_id = int(loc.split("/")[2])
            self.db.expire_all()
            comp_after = self.db.query(CompetitionEvent).filter(CompetitionEvent.id == comp.id).first()
            archived = self.db.query(ArchivedEvent).filter(ArchivedEvent.id == created_id).first()

            # Giải nguồn vẫn đang chạy bình thường
            self.assertTrue(comp_after.is_active)
            self.assertIsNotNone(archived)
            self.assertEqual(archived.period_label, "Quý 4/2026")
            self.assertEqual(archived.period_start, "2026-10-01")
            self.assertEqual(archived.period_end, "2026-12-31")
            self.assertIsNotNone(archived.snapshot_json)

            # Trang slide trình chiếu render đầy đủ deck & escape XSS
            slides_res = client.get(f"/event/{created_id}/slides")
            self.assertEqual(slides_res.status_code, 200)
            html = slides_res.text
            self.assertIn("guide-deck", html)
            self.assertIn("fitSlide", html)
            self.assertIn("toggleAutoPlay", html)
            self.assertIn("Quý 4/2026", html)
            self.assertNotIn("<script>alert(1)</script>", html)

            # API JSON slide data
            api_res = client.get(f"/api/event/{created_id}/slides-data")
            self.assertEqual(api_res.status_code, 200)
            payload = api_res.json()
            self.assertEqual(payload["status"], "success")
            self.assertEqual(payload["slide_data"]["kpis"]["total_activities"], 2)

            # Sự kiện lịch sử cũ không có snapshot_json vẫn trình chiếu được
            legacy = ArchivedEvent(
                title="Giải Chạy Mùa Thu 2025",
                banner_image="/branding/default_banner.jpg",
                summary_text="Tổng kết thành công rực rỡ với 150 VĐV tham gia.",
                video_url="https://youtu.be/dQw4w9WgXcQ",
                gallery_images="",
            )
            self.db.add(legacy)
            self.db.commit()
            self.db.refresh(legacy)

            legacy_res = client.get(f"/event/{legacy.id}/slides")
            self.assertEqual(legacy_res.status_code, 200)
            self.assertIn("Giải Chạy Mùa Thu 2025", legacy_res.text)
            parsed_legacy = parse_legacy_summary_text(legacy.title, legacy.summary_text)
            self.assertTrue(parsed_legacy["is_legacy"])
            self.assertTrue(parsed_legacy["has_data"])
            self.assertFalse(parsed_legacy["has_structured_details"])
        finally:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_parse_legacy_summary_text_full_7_sections_roundtrip(self):
        comp = self._seed_ongoing_competition_with_q3_and_q4_data()
        for metric in ("kcal", "distance"):
            comp.ranking_metric = metric
            self.db.commit()
            live_data = build_event_summary_data(
                self.db,
                comp,
                start_date=comp.start_date,
                end_date=comp.end_date,
                period_type="full_event",
                period_label="Toàn bộ giải đấu",
            )
            text = render_summary_text(live_data)
            parsed = parse_legacy_summary_text(comp.title, text)

            self.assertTrue(parsed["is_legacy"])
            self.assertTrue(parsed["has_data"])
            self.assertTrue(parsed["has_structured_kpis"])
            self.assertTrue(parsed["has_structured_details"])
            self.assertEqual(parsed["ranking_metric"], metric)
            self.assertEqual(parsed["start_date"], comp.start_date)
            self.assertEqual(parsed["end_date"], comp.end_date)

            for key in (
                "total_registered_athletes",
                "participating_athletes",
                "sso_athletes",
                "non_sso_athletes",
                "sso_active_athletes",
                "non_sso_active_athletes",
                "total_activities",
                "sso_activities",
                "non_sso_activities",
                "total_distance_km",
                "sso_distance_km",
                "non_sso_distance_km",
                "total_kcal",
                "sso_kcal",
                "non_sso_kcal",
                "total_hours",
                "sso_hours",
                "non_sso_hours",
                "total_reward_amount",
            ):
                self.assertEqual(parsed["kpis"][key], live_data["kpis"][key], msg=f"metric={metric} key={key}")

            self.assertEqual(len(parsed["sports"]), len(live_data["sports"]))
            self.assertEqual(parsed["sports"][0]["sport_type"], live_data["sports"][0]["sport_type"])
            self.assertEqual(parsed["sports"][0]["sso_count"], live_data["sports"][0]["sso_count"])
            self.assertEqual(parsed["sports"][0]["non_sso_kcal"], live_data["sports"][0]["non_sso_kcal"])

            self.assertEqual(len(parsed["run_walk_top"]["Nam"]), len(live_data["run_walk_top"]["Nam"]))
            self.assertEqual(len(parsed["run_walk_top"]["Nữ"]), len(live_data["run_walk_top"]["Nữ"]))
            self.assertEqual(len(parsed["sso_kcal_top"]["Nam"]), len(live_data["sso_kcal_top"]["Nam"]))
            self.assertEqual(len(parsed["dept_ranking"]), len(live_data["dept_ranking"]))
            self.assertEqual(parsed["rewards"], live_data["rewards"])
            self.assertEqual(parsed["participation"], live_data["participation"])

    def test_parse_legacy_summary_text_sso50_format_and_hybrid_enrichment(self):
        comp = CompetitionEvent(
            title="SSO50 – Chung Một Hành Trình",
            strava_club_id="2200313",
            start_date="2026-06-16",
            end_date="2026-08-04",
            is_active=False,
            ranking_metric="kcal",
            ranking_sports="All",
        )
        ath = Athlete(
            full_name="Nguyễn Văn A",
            department="SSO - CNTT & SCADA",
            gender="Nam",
            weight=70.0,
            strava_name="NVA",
            is_active=True,
        )
        self.db.add_all([comp, ath])
        self.db.commit()
        self.db.refresh(comp)
        self.db.refresh(ath)
        self.db.add(CompetitionRegistration(athlete_id=ath.id, event_id=comp.id))
        # Cố tình tạo số liệu DB khác hẳn bản chốt trong summary_text để xác nhận không bị ghi đè KPI/bảng
        self.db.add(Activity(
            id="act_sso50_1",
            athlete_id=ath.id,
            event_id=comp.id,
            athlete_name_raw="NVA",
            name="Morning Run",
            type="Run",
            sport_type="Run",
            distance_km=10.5,
            moving_time_min=60.0,
            elapsed_time_min=62.0,
            pace_min_km=5.7,
            elevation_gain_m=15.0,
            activity_date="2026-07-02",
            activity_time="06:00",
            kcal_burned=650.0,
            mets_value=9.0,
            is_suspicious=False,
        ))

        sso50_text = """🏆 SƠ KẾT PHONG TRÀO THỂ THAO - SSO50 – CHUNG MỘT HÀNH TRÌNH 🏆
==================================================

📊 1. TỔNG QUAN GIẢI ĐẤU:
  - Thời gian diễn ra: 2026-06-16 đến 2026-08-04
  - Tổng số VĐV tham gia: 134 VĐV (SSO: 46 | Ngoài SSO: 88)
  - Tổng lượt hoạt động: 3,628 lượt (SSO: 1,328 | Ngoài SSO: 2,300)
  - Tổng quãng đường: 20,756.1 km (SSO: 4,551.3 km | Ngoài SSO: 16,204.8 km)
  - Tổng calo tiêu thụ: 1,726,165 KCAL (SSO: 574,046 KCAL | Ngoài SSO: 1,152,119 KCAL)
  - Tổng thời gian vận động: 3,216.3 giờ (SSO: 1,163.1h | Ngoài SSO: 2,053.2h)
  - Tổng chi phí giải thưởng: 16,950,000 VNĐ

🚴 2. THỐNG KÊ THEO MÔN THỂ THAO:
  • Môn Run: 2,183 lượt | 16,918.170000000002 km | 1,212,001.0 KCAL
    + Khối SSO: 449 lượt (3,432.68 km, 252,582.0 KCAL)
    + Khối Khách mời: 1,734 lượt (13,485.490000000002 km, 959,419.0 KCAL)

🏃 3. BẢNG XẾP HẠNG VĐV CHẠY & ĐI BỘ (TOÀN BỘ VĐV):
  [NAM]:
    🥇 Trần Ngọc Báu (CÔNG TY NHIỆT ĐIỆN PHÚ MỸ): 955.5 km / 68,057 kcal (115 buổi)
  [NỮ]:
    🥇 Hoàng Thị Hà (SSO - KẾ HOẠCH): 1200.7 km / 73,197 kcal (150 buổi)

🔥 4. BẢNG XẾP HẠNG VĐV SSO THEO KCAL TÍCH LŨY:
  [NAM - SSO]:
    🥇 Huỳnh Ngọc Nhiên (SSO - PHƯƠNG THỨC): 79,770 KCAL (177.5 km)
  [NỮ - SSO]:
    🥇 Hoàng Thị Hà (SSO - KẾ HOẠCH): 89,226 KCAL (1200.7 km)

🏢 5. BẢNG XẾP HẠNG PHÒNG BAN (TOÀN BỘ PHÒNG BAN):
  🥇 SSO - KẾ HOẠCH: TB 30,815 kcal/người (3/3 VĐV tham gia | Tổng 1266.3 km | 92,445 kcal)

💰 6. TỔNG HỢP CHI PHÍ GIẢI THƯỞNG (TOÀN BỘ PHÒNG BAN):
  - Tổng VĐV đạt thưởng: 35 VĐV
  - Tổng tiền thưởng: 16,950,000 VNĐ
  - Phân bổ giới tính: Nam 11,910,000 VNĐ | Nữ 5,040,000 VNĐ
  - Chi tiết theo phòng ban:
    + SSO - CNTT & SCADA: 4 VĐV (405,000 VNĐ)

📈 7. TỶ LỆ VĐV HOẠT ĐỘNG THEO PHÒNG BAN:
  • SSO - CNTT & SCADA: 5/5 VĐV (100%)
  • CÔNG TY NHIỆT ĐIỆN PHÚ MỸ: 43/48 VĐV (90%)
"""
        arch_match = ArchivedEvent(
            title="SSO50 – Chung Một Hành Trình",
            banner_image="/branding/default_banner.jpg",
            summary_text=sso50_text,
            snapshot_json=None,
        )
        arch_orphan = ArchivedEvent(
            title="Giải Cũ Không Còn Nguồn",
            banner_image="/branding/default_banner.jpg",
            summary_text=sso50_text,
            snapshot_json=None,
        )
        self.db.add_all([arch_match, arch_orphan])
        self.db.commit()
        self.db.refresh(arch_match)
        self.db.refresh(arch_orphan)

        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        try:
            client = TestClient(main_mod.app)

            # Có giải nguồn khớp -> giữ nguyên KPI/bảng từ summary_text, chỉ bổ sung monthly_trend & highlights
            res_match = client.get(f"/api/event/{arch_match.id}/slides-data")
            self.assertEqual(res_match.status_code, 200)
            sd = res_match.json()["slide_data"]
            self.assertEqual(sd["kpis"]["total_activities"], 3628)
            self.assertEqual(sd["kpis"]["sso_activities"], 1328)
            self.assertEqual(sd["kpis"]["non_sso_activities"], 2300)
            self.assertEqual(sd["kpis"]["total_distance_km"], 20756.1)
            self.assertEqual(sd["kpis"]["total_kcal"], 1726165)
            self.assertEqual(sd["kpis"]["participating_athletes"], 48)
            self.assertEqual(sd["kpis"]["sso_active_athletes"], 5)
            self.assertEqual(sd["sports"][0]["total_km"], 16918.2)
            self.assertEqual(sd["rewards"]["by_department"][0]["department"], "SSO - CNTT & SCADA")
            self.assertEqual(sd["rewards"]["by_department"][0]["total"], 405000)
            self.assertEqual(len(sd["monthly_trend"]), 1)
            self.assertEqual(sd["monthly_trend"][0]["month"], "2026-07")
            self.assertIsNotNone(sd["highlights"]["longest_activity"])
            self.assertIn("supplemental_source", sd)

            # HTML slides render ok (Jinja tojson escapes & -> \u0026 safely inside <script>)
            html_res = client.get(f"/event/{arch_match.id}/slides")
            self.assertEqual(html_res.status_code, 200)
            self.assertIn(r"SSO - CNTT \u0026 SCADA", html_res.text)
            self.assertIn("supplemental_source", html_res.text)
            for marker in ("month-bar-slot", "fmtCompactNum", "month-lbl-main", "month-lbl-sub", "supplemental-note", "SPORT_META", "renderSportCell", "sport-icon-badge"):
                self.assertIn(marker, html_res.text)

            # Không có giải nguồn khớp -> không bịa monthly_trend/highlights
            res_orphan = client.get(f"/api/event/{arch_orphan.id}/slides-data")
            self.assertEqual(res_orphan.status_code, 200)
            sd_orphan = res_orphan.json()["slide_data"]
            self.assertEqual(sd_orphan["monthly_trend"], [])
            self.assertEqual(sd_orphan["highlights"], {})
            self.assertNotIn("supplemental_source", sd_orphan)
            self.assertEqual(sd_orphan["kpis"]["total_activities"], 3628)
        finally:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_auto_archive_ended_competitions_preserves_periodic(self):
        comp_ended = self._seed_ongoing_competition_with_q3_and_q4_data()
        comp_ended.end_date = "2026-11-30"

        comp_ongoing = CompetitionEvent(
            title="Giải Cuối Năm 2026",
            strava_club_id="99999",
            start_date="2026-12-01",
            end_date="2026-12-31",
            is_active=True,
        )
        # Tạo sẵn một bản tổng kết định kỳ tháng 10 cho comp_ended -> không được bị ghi đè
        periodic_oct = ArchivedEvent(
            title="Tổng Kết Tháng 10/2026 - SSO's HC 2026",
            banner_image="/branding/default_banner.jpg",
            summary_text="Tháng 10",
            source_event_id=comp_ended.id,
            period_type="month",
            period_label="Tháng 10/2026",
            period_start="2026-10-01",
            period_end="2026-10-31",
            snapshot_json=json.dumps({"period_label": "Tháng 10/2026", "kpis": {"total_activities": 1}}),
        )
        self.db.add_all([comp_ongoing, periodic_oct])
        self.db.commit()

        archived_list = main_mod.auto_archive_ended_competitions(self.db, today_iso="2026-12-14")
        self.assertEqual(len(archived_list), 1)
        self.db.expire_all()

        ended_after = self.db.query(CompetitionEvent).filter(CompetitionEvent.id == comp_ended.id).first()
        ongoing_after = self.db.query(CompetitionEvent).filter(CompetitionEvent.id == comp_ongoing.id).first()
        oct_after = self.db.query(ArchivedEvent).filter(ArchivedEvent.id == periodic_oct.id).first()

        self.assertFalse(ended_after.is_active)
        self.assertTrue(ongoing_after.is_active)
        self.assertEqual(oct_after.period_type, "month")
        self.assertEqual(oct_after.period_label, "Tháng 10/2026")

        full_arch = archived_list[0]
        self.assertEqual(full_arch.source_event_id, comp_ended.id)
        self.assertEqual(full_arch.period_type, "full_event")
        self.assertIsNotNone(full_arch.snapshot_json)
        snap = json.loads(full_arch.snapshot_json)
        self.assertEqual(snap["kpis"]["total_activities"], 3)

    def test_edit_competition_deactivate_auto_creates_slide(self):
        comp = self._seed_ongoing_competition_with_q3_and_q4_data()
        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        try:
            client = TestClient(main_mod.app)
            token = auth_mod.create_admin_session(self.db, "admin_test")
            client.cookies.set(auth_mod.COOKIE_NAME, token)

            res = client.post(
                f"/admin/competitions/edit/{comp.id}",
                data={
                    "title": comp.title,
                    "strava_club_id": comp.strava_club_id,
                    "start_date": comp.start_date,
                    "end_date": comp.end_date,
                    "is_active": "false",
                },
                follow_redirects=False,
            )
            self.assertEqual(res.status_code, 303)
            self.assertIn("Slide", res.headers["location"])

            arch = self.db.query(ArchivedEvent).filter(
                ArchivedEvent.source_event_id == comp.id,
                ArchivedEvent.period_type == "full_event",
            ).first()
            self.assertIsNotNone(arch)
            self.assertIsNotNone(arch.snapshot_json)

            slides_res = client.get(f"/event/{arch.id}/slides")
            self.assertEqual(slides_res.status_code, 200)
            self.assertIn("guide-deck", slides_res.text)
            api_res = client.get(f"/api/event/{arch.id}/slides-data")
            self.assertEqual(api_res.status_code, 200)
            self.assertEqual(api_res.json()["event"]["title"], "SSO's HC 2026")
        finally:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_archive_and_edit_event_video_and_gallery_preserved_on_slides(self):
        from io import BytesIO
        from PIL import Image

        comp = self._seed_ongoing_competition_with_q3_and_q4_data()
        img_buf = BytesIO()
        Image.new("RGB", (120, 80), color=(10, 100, 200)).save(img_buf, format="PNG")
        img_bytes = img_buf.getvalue()

        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmpdir.name)
            client = TestClient(main_mod.app)
            token = auth_mod.create_admin_session(self.db, "admin_test")
            client.cookies.set(auth_mod.COOKIE_NAME, token)

            res = client.post(
                f"/admin/competitions/archive/{comp.id}",
                data={
                    "video_url": "https://youtu.be/abc123XYZ",
                    "open_slides": "1",
                },
                files=[("gallery_files", ("team1.png", img_bytes, "image/png"))],
                follow_redirects=False,
            )
            self.assertEqual(res.status_code, 303)
            loc = res.headers["location"]
            self.assertRegex(loc, r"^/event/\d+/slides$")
            arch_id = int(loc.split("/")[2])

            self.db.expire_all()
            arch = self.db.query(ArchivedEvent).filter(ArchivedEvent.id == arch_id).first()
            self.assertEqual(arch.video_url, "https://youtu.be/abc123XYZ")
            self.assertIn("/static/uploads/event_gal_", arch.gallery_images)

            # Chỉnh sửa tiêu đề + giữ nguyên album ảnh -> snapshot_json không bị mất
            edit_res = client.post(
                f"/admin/events/edit/{arch_id}",
                data={
                    "title": "SSO's HC 2026 - Gala Tổng Kết",
                    "video_url": "https://www.youtube.com/watch?v=newVideo99",
                    "summary_text": arch.summary_text,
                    "keep_existing_gallery": "true",
                    "deleted_images": "",
                },
                follow_redirects=False,
            )
            self.assertEqual(edit_res.status_code, 303)

            self.db.expire_all()
            arch_after = self.db.query(ArchivedEvent).filter(ArchivedEvent.id == arch_id).first()
            self.assertIsNotNone(arch_after.snapshot_json)
            snap_after = json.loads(arch_after.snapshot_json)
            self.assertEqual(snap_after["event_title"], "SSO's HC 2026 - Gala Tổng Kết")
            self.assertEqual(snap_after["kpis"]["total_activities"], 3)

            os.chdir(old_cwd)
            slides_res = client.get(f"/event/{arch_id}/slides")
            self.assertEqual(slides_res.status_code, 200)
            html = slides_res.text
            self.assertIn("https://www.youtube.com/embed/newVideo99", html)
            self.assertIn("renderSlideVideo", html)
            self.assertIn("renderSlideGalleryPages", html)
            self.assertIn("event_gal_", html)
        finally:
            os.chdir(old_cwd)
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_home_page_shows_side_rail_poster_and_archived_events(self):
        comp = self._seed_ongoing_competition_with_q3_and_q4_data()
        arch = ArchivedEvent(
            title="SSO50 – Chung Một Hành Trình",
            banner_image="/branding/default_banner.jpg",
            summary_text="Tổng kết giải đấu 50 năm",
            period_label="Toàn bộ giải đấu",
            source_event_id=comp.id,
        )
        self.db.add(arch)
        self.db.commit()
        self.db.refresh(arch)

        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        try:
            client = TestClient(main_mod.app)
            res = client.get("/")
            self.assertEqual(res.status_code, 200)
            html = res.text
            self.assertIn("home-stage-grid", html)
            self.assertIn("side-rail-left", html)
            self.assertIn("side-rail-right", html)
            self.assertIn("posterLightboxDialog", html)
            self.assertIn("rail-countdown", html)
            self.assertIn("rail-top3-list", html)
            self.assertIn("mobile-event-strip", html)
            self.assertEqual(html.count('id="event-countdown"'), 1)
            self.assertNotIn("main-hero-banner", html)
            self.assertIn(f'/event/{arch.id}/slides', html)
            self.assertNotIn('<details class="glass-card archived-details"', html)
        finally:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_delete_archived_event_preserves_shared_competition_banner(self):
        upload_dir = os.path.join(self.tmpdir.name, "static", "uploads")
        os.makedirs(upload_dir, exist_ok=True)
        shared_path = os.path.join(upload_dir, "shared_banner.png")
        private_gal_path = os.path.join(upload_dir, "only_archived.png")
        with open(shared_path, "wb") as f:
            f.write(b"shared-image-bytes")
        with open(private_gal_path, "wb") as f:
            f.write(b"private-gallery-bytes")

        comp = CompetitionEvent(
            title="Giải Nguồn Dùng Banner Chung",
            strava_club_id="1534169",
            start_date="2026-01-01",
            end_date="2026-12-31",
            is_active=True,
            banner_image="/static/uploads/shared_banner.png",
        )
        self.db.add(comp)
        self.db.commit()
        self.db.refresh(comp)

        arch = ArchivedEvent(
            title="Sự kiện test xóa",
            banner_image="/static/uploads/shared_banner.png",
            gallery_images="/static/uploads/only_archived.png",
            summary_text="Test xóa an toàn",
            source_event_id=comp.id,
        )
        self.db.add(arch)
        self.db.commit()
        self.db.refresh(arch)

        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmpdir.name)
            client = TestClient(main_mod.app)
            token = auth_mod.create_admin_session(self.db, "admin_test")
            client.cookies.set(auth_mod.COOKIE_NAME, token)

            res = client.post(f"/admin/events/delete/{arch.id}", follow_redirects=False)
            self.assertEqual(res.status_code, 303)
            self.assertTrue(os.path.exists(shared_path), "Ảnh banner dùng chung với giải nguồn không được bị xóa!")
            self.assertFalse(os.path.exists(private_gal_path), "Ảnh gallery riêng của sự kiện đã xóa phải được dọn dẹp!")
            self.assertIsNone(self.db.query(ArchivedEvent).filter(ArchivedEvent.id == arch.id).first())
        finally:
            os.chdir(old_cwd)
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_profile_page_clearly_distinguishes_oauth_linked_vs_unlinked(self):
        comp = self._seed_ongoing_competition_with_q3_and_q4_data()
        ath_unlinked = Athlete(
            full_name="VĐV Chưa OAuth",
            department="SSO - ĐIỀU ĐỘ",
            gender="Nam",
            weight=70.0,
            strava_name="Unlinked Athlete",
            strava_athlete_id="111222333",
            strava_refresh_token=None,
            is_active=True,
        )
        ath_linked = Athlete(
            full_name="VĐV Đã OAuth",
            department="SSO - ĐIỀU ĐỘ",
            gender="Nam",
            weight=68.0,
            strava_name="Linked Athlete",
            strava_athlete_id="444555666",
            strava_refresh_token="valid_refresh_token_sample",
            is_active=True,
        )
        self.db.add_all([ath_unlinked, ath_linked])
        self.db.commit()
        self.db.refresh(ath_unlinked)
        self.db.refresh(ath_linked)
        self.db.add_all([
            CompetitionRegistration(athlete_id=ath_unlinked.id, event_id=comp.id),
            CompetitionRegistration(athlete_id=ath_linked.id, event_id=comp.id),
        ])
        self.db.commit()

        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        try:
            client = TestClient(main_mod.app)
            r_unlinked = client.get(f"/profile/{ath_unlinked.id}")
            self.assertEqual(r_unlinked.status_code, 200)
            self.assertIn("Chưa liên kết • Kết nối Strava API", r_unlinked.text)
            self.assertNotIn("Đã kết nối Strava API", r_unlinked.text)

            r_linked = client.get(f"/profile/{ath_linked.id}")
            self.assertEqual(r_linked.status_code, 200)
            self.assertIn("Đã kết nối Strava API", r_linked.text)
        finally:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)


if __name__ == "__main__":
    unittest.main()
