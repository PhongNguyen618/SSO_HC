import os
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi import Request
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.database import Activity, Athlete, Base, Config
from backend.main import _strava_identity_matches, get_effective_strava_config


class TestStravaLinkingFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_strava_linking.db")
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

    def test_effective_strava_config_local(self):
        self.db.add(Config(key="strava_client_id", value="prod-test-id"))
        self.db.add(Config(key="strava_client_secret", value="prod-test-secret"))
        self.db.commit()

        request = MagicMock(spec=Request)
        request.headers = {"host": "localhost:8008"}
        request.url = MagicMock(scheme="http")

        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "local-test-id",
                "STRAVA_CLIENT_SECRET": "local-test-secret",
            },
            clear=False,
        ):
            client_id, client_secret, app_url = get_effective_strava_config(request, self.db)

        self.assertEqual(client_id, "local-test-id")
        self.assertEqual(client_secret, "local-test-secret")
        self.assertEqual(app_url, "http://localhost:8008")

    def test_effective_strava_config_prod(self):
        self.db.add(Config(key="strava_client_id", value="prod-test-id"))
        self.db.add(Config(key="strava_client_secret", value="prod-test-secret"))
        self.db.commit()

        request = MagicMock(spec=Request)
        request.headers = {"host": "ssohc.ppt-sso.com"}
        request.url = MagicMock(scheme="https")

        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "local-test-id",
                "STRAVA_CLIENT_SECRET": "local-test-secret",
            },
            clear=False,
        ), patch("backend.main.APP_URL", "https://ssohc.ppt-sso.com"):
            client_id, client_secret, app_url = get_effective_strava_config(request, self.db)

        self.assertEqual(client_id, "prod-test-id")
        self.assertEqual(client_secret, "prod-test-secret")
        self.assertEqual(app_url, "https://ssohc.ppt-sso.com")

    def test_strava_identity_matches_verified_vs_unverified(self):
        # 1. VĐV đã xác minh OAuth thật: không cho phép đổi sang Strava ID khác
        verified_ath = Athlete(
            id=9991,
            full_name="Nguyễn Văn A",
            strava_name="Van A",
            strava_athlete_id="111111",
            strava_refresh_token="valid_token_xyz",
        )
        self.assertTrue(_strava_identity_matches(verified_ath, {"id": 111111}))
        self.assertFalse(_strava_identity_matches(verified_ath, {"id": 222222, "firstname": "Van", "lastname": "A"}))

        # 2. VĐV chưa từng có refresh_token (ID chỉ do Scraper gán đoán trước đó):
        # Nếu ID khác nhưng tên khớp hợp lý -> CHO PHÉP xác minh
        unverified_ath = Athlete(
            id=9992,
            full_name="Trần Minh Mẩn",
            strava_name="Man T.",
            strava_athlete_id="999999",
            strava_refresh_token=None,
        )
        strava_data_real = {"id": 333333, "firstname": "Minh Man", "lastname": "Tran"}
        self.assertTrue(_strava_identity_matches(unverified_ath, strava_data_real))

    def test_strava_name_non_unique_index(self):
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.cursor()
            cur.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='ix_athletes_strava_name'")
            row = cur.fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertNotIn("UNIQUE", row[0].upper())

    def test_zero_orphan_activities(self):
        athlete = Athlete(
            full_name="Nguyễn Test",
            department="IT",
            gender="Nam",
            weight=65.0,
            strava_name="Nguyen Test",
            is_active=True,
        )
        self.db.add(athlete)
        self.db.commit()
        self.db.refresh(athlete)

        act = Activity(
            id="act_test_1",
            athlete_id=athlete.id,
            athlete_name_raw="Nguyen Test",
            name="Morning Run",
            type="Run",
            sport_type="Run",
            distance_km=5.0,
            moving_time_min=30.0,
            elapsed_time_min=32.0,
            pace_min_km=6.0,
            elevation_gain_m=10.0,
            mets_value=8.0,
            kcal_burned=300.0,
            activity_date="2026-12-01",
            activity_time="06:00",
        )
        self.db.add(act)
        self.db.commit()

        orphan_count = self.db.query(Activity).filter(Activity.athlete_id == None).count()
        self.assertEqual(orphan_count, 0)


if __name__ == "__main__":
    unittest.main()
