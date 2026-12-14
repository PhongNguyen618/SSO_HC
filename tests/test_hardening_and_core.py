from io import BytesIO
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend import auth as auth_mod
from backend import main as main_mod
from backend.calculations import (
    check_suspicious_activity,
    get_mets_value,
    get_multiplier_for_date,
)
from backend.database import (
    Athlete,
    Base,
    CompetitionEvent,
    Config,
    EventMultiplier,
    MetsRule,
    SupportTicket,
)
from backend.upload_utils import safe_remove_upload, save_optimized_image


class HardeningAndCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "hardening_test.db")
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(self.engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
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

    def test_sqlite_wal_and_busy_timeout_pragmas(self):
        with self.engine.connect() as conn:
            fk = conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
            busy = conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
            mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
        self.assertEqual(fk, 1)
        self.assertGreaterEqual(busy, 5000)
        self.assertEqual(str(mode).lower(), "wal")

    def test_readyz_fail_closed_and_ok(self):
        client = TestClient(main_mod.app)
        with patch.object(main_mod, "_check_database_ready", return_value=(True, None)):
            ok_res = client.get("/readyz")
        self.assertEqual(ok_res.status_code, 200)
        self.assertEqual(ok_res.json()["status"], "ready")

        with patch.object(main_mod, "_check_database_ready", return_value=(False, "database_unavailable")):
            fail_res = client.get("/readyz")
        self.assertEqual(fail_res.status_code, 503)
        self.assertEqual(fail_res.json()["status"], "not_ready")

    def test_admin_multi_session_lifecycle(self):
        token1 = auth_mod.create_admin_session(self.db, "admin_a")
        token2 = auth_mod.create_admin_session(self.db, "admin_b")
        self.assertNotEqual(token1, token2)

        req1 = MagicMock()
        req1.cookies = {auth_mod.COOKIE_NAME: token1}
        req2 = MagicMock()
        req2.cookies = {auth_mod.COOKIE_NAME: token2}

        self.assertEqual(auth_mod.get_admin_session(req1, self.db), "admin_a")
        self.assertEqual(auth_mod.get_admin_session(req2, self.db), "admin_b")

        self.assertTrue(auth_mod.revoke_admin_session(self.db, token1))
        self.assertIsNone(auth_mod.get_admin_session(req1, self.db))
        self.assertEqual(auth_mod.get_admin_session(req2, self.db), "admin_b")

        auth_mod.revoke_all_admin_sessions(self.db)
        self.assertIsNone(auth_mod.get_admin_session(req2, self.db))

    def test_api_support_validation_and_error_masking(self):
        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        try:
            with patch.object(main_mod, "_rate_limit", return_value=True):
                client = TestClient(main_mod.app)

                bad_json = client.post("/api/support", content="{not-json", headers={"content-type": "application/json"})
                self.assertEqual(bad_json.status_code, 400)

                null_field = client.post("/api/support", json={"athlete_name": None, "content": "  "})
                self.assertEqual(null_field.status_code, 400)

                non_str = client.post("/api/support", json={"athlete_name": 123, "content": "hello"})
                self.assertEqual(non_str.status_code, 400)

                valid = client.post(
                    "/api/support",
                    json={"athlete_name": None, "contact_info": "0900000000", "content": "Cần hỗ trợ"},
                )
                self.assertEqual(valid.status_code, 200)
                self.assertEqual(self.db.query(SupportTicket).count(), 1)

            def _broken_db():
                bad_session = MagicMock()
                bad_session.commit.side_effect = RuntimeError("sensitive_db_path_leak")
                yield bad_session

            main_mod.app.dependency_overrides[main_mod.get_db] = _broken_db
            with patch.object(main_mod, "_rate_limit", return_value=True):
                err_res = client.post("/api/support", json={"content": "test lỗi"})
            self.assertEqual(err_res.status_code, 500)
            self.assertNotIn("sensitive_db_path_leak", err_res.text)
        finally:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_safe_remove_upload_prevents_traversal(self):
        root = Path(self.tmpdir.name)
        upload_dir = root / "static" / "uploads"
        evil_prefix_dir = root / "static" / "uploads_evil"
        upload_dir.mkdir(parents=True, exist_ok=True)
        evil_prefix_dir.mkdir(parents=True, exist_ok=True)

        inside_file = upload_dir / "valid.png"
        inside_file.write_bytes(b"ok")
        outside_file = root / "secret.txt"
        outside_file.write_bytes(b"keep")
        prefix_file = evil_prefix_dir / "trap.png"
        prefix_file.write_bytes(b"keep")

        old_cwd = os.getcwd()
        try:
            os.chdir(root)
            self.assertFalse(safe_remove_upload("../secret.txt"))
            self.assertFalse(safe_remove_upload("/static/uploads/../secret.txt"))
            self.assertFalse(safe_remove_upload(str(outside_file)))
            self.assertFalse(safe_remove_upload("/static/uploads_evil/trap.png"))
            self.assertTrue(safe_remove_upload("/static/uploads/valid.png"))
        finally:
            os.chdir(old_cwd)

        self.assertFalse(inside_file.exists())
        self.assertTrue(outside_file.exists())
        self.assertTrue(prefix_file.exists())

    def test_save_optimized_image_resizes_large_image(self):
        buf = BytesIO()
        Image.new("RGB", (2600, 1300), color=(20, 120, 220)).save(buf, format="PNG")
        raw = buf.getvalue()
        dest = Path(self.tmpdir.name) / "large_banner.png"
        save_optimized_image(raw, str(dest), max_width=1920, optimize_threshold_bytes=1024)
        self.assertTrue(dest.exists())
        with Image.open(dest) as saved:
            self.assertLessEqual(saved.width, 1920)
            self.assertEqual(saved.height, 960)

    def test_rate_limit_blocks_and_prunes_stale_keys(self):
        req = MagicMock(spec=main_mod.Request)
        req.client = MagicMock(host="10.0.0.55")
        with main_mod._rate_limit_lock:
            main_mod._rate_limit_store.clear()
            for idx in range(205):
                main_mod._rate_limit_store[("stale", f"192.0.2.{idx}")] = ([time.time() - 9999], 60)

        self.assertTrue(main_mod._rate_limit(req, "test_bucket", limit=2, window_seconds=60))
        with main_mod._rate_limit_lock:
            self.assertLess(len(main_mod._rate_limit_store), 10)
        self.assertTrue(main_mod._rate_limit(req, "test_bucket", limit=2, window_seconds=60))
        self.assertFalse(main_mod._rate_limit(req, "test_bucket", limit=2, window_seconds=60))

    def test_force_sync_all_athletes_background_and_status(self):
        main_mod.app.dependency_overrides[main_mod.get_db] = self._override_get_db
        try:
            client = TestClient(main_mod.app)
            unauth = client.post("/admin/force-sync-all-athletes")
            self.assertEqual(unauth.status_code, 401)

            token = auth_mod.create_admin_session(self.db, "admin_test")
            ath = Athlete(
                full_name="VĐV Sync",
                department="Ops",
                gender="Nam",
                weight=68.0,
                strava_name="VDV Sync",
                is_active=True,
                strava_refresh_token="dummy_refresh_token",
            )
            self.db.add(ath)
            self.db.commit()

            with main_mod._force_sync_lock:
                main_mod._force_sync_state.update({
                    "running": False,
                    "status": "idle",
                    "total": 0,
                    "processed": 0,
                    "success_count": 0,
                    "failed_count": 0,
                    "message": "",
                    "error": None,
                })

            with patch.object(main_mod, "SessionLocal", self.Session), \
                 patch.object(main_mod, "run_serialized_maintenance", side_effect=lambda fn: (True, fn())), \
                 patch("backend.sync_engine.sync_single_athlete_all_events", return_value=None) as mock_sync:
                client.cookies.set(auth_mod.COOKIE_NAME, token)
                res = client.post("/admin/force-sync-all-athletes")
                try:
                    self.assertEqual(res.status_code, 202)
                    self.assertEqual(res.json()["status"], "started")
                finally:
                    deadline = time.time() + 5.0
                    final_status = None
                    while time.time() < deadline:
                        st = client.get("/admin/force-sync-all-athletes/status")
                        self.assertEqual(st.status_code, 200)
                        payload = st.json()
                        if not payload["running"]:
                            final_status = payload
                            break
                        time.sleep(0.05)

            self.assertIsNotNone(final_status)
            self.assertEqual(final_status["status"], "success")
            self.assertEqual(final_status["success_count"], 1)
            self.assertEqual(mock_sync.call_count, 1)
        finally:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)

    def test_calculations_core_functions(self):
        # 1. ACSM Run/Walk METs
        run_met = get_mets_value("Run", speed_kmh=10.0, db=self.db, distance_km=5.0, elevation_gain_m=0.0)
        self.assertGreater(run_met, 8.0)

        # 2. Linear interpolation for Ride
        self.db.add(MetsRule(sport_type="Ride", min_speed=10.0, max_speed=20.0, met_value=6.0))
        self.db.add(MetsRule(sport_type="Ride", min_speed=20.0, max_speed=30.0, met_value=10.0))
        self.db.commit()
        ride_met = get_mets_value("Ride", speed_kmh=25.0, db=self.db)
        self.assertEqual(ride_met, 8.0)

        # 3. Multiplier priority: special_date > day_of_week > 1.0
        ev = CompetitionEvent(title="Test Event", is_active=True)
        self.db.add(ev)
        self.db.commit()
        self.db.refresh(ev)

        # 2026-12-13 is Sunday (weekday == 6)
        self.db.add(EventMultiplier(event_id=ev.id, day_of_week=6, multiplier=1.5))
        self.db.add(EventMultiplier(event_id=ev.id, special_date="2026-12-13", multiplier=2.5))
        self.db.commit()
        self.assertEqual(get_multiplier_for_date("2026-12-13", ev.id, self.db), 2.5)
        self.assertEqual(get_multiplier_for_date("2026-12-06", ev.id, self.db), 1.5)
        self.assertEqual(get_multiplier_for_date("2026-12-07", ev.id, self.db), 1.0)

        # 4. Suspicious check
        flagged, reason = check_suspicious_activity("Run", distance_km=10.0, pace_min_km=2.0, elevation_gain_m=10.0, configs={})
        self.assertTrue(flagged)
        self.assertIn("Pace cực nhanh", reason)
        clean, clean_reason = check_suspicious_activity("Run", distance_km=5.0, pace_min_km=5.5, elevation_gain_m=20.0, configs={})
        self.assertFalse(clean)
        self.assertIsNone(clean_reason)


if __name__ == "__main__":
    unittest.main()
