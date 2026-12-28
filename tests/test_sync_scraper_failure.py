import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend import sync_engine
from backend.database import Activity, Base, CompetitionEvent, Config


def _make_fake_response(
    text: str,
    url: str = "https://www.strava.com/clubs/1534169/recent_activity",
    status_code: int = 200,
    history=None,
):
    resp = MagicMock()
    resp.text = text
    resp.url = url
    resp.status_code = status_code
    resp.history = history or []
    resp.raise_for_status = MagicMock()
    return resp


class SyncScraperFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "sync_scraper_test.db")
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

    def tearDown(self):
        self.engine.dispose()
        self.tmpdir.cleanup()

    def test_scraper_raises_on_login_redirect_200(self):
        fake_resp = _make_fake_response(
            "<html><title>Log In | Strava</title><body>Please login</body></html>",
            url="https://www.strava.com/login",
        )
        with patch("requests.get", return_value=fake_resp), patch("time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                sync_engine.scrape_club_activities_web("1534169", cookie="expired_cookie")
        msg = str(ctx.exception)
        self.assertIn("strava_cookie", msg)
        self.assertIn("/login", msg)

    def test_scraper_raises_on_login_form_html_with_cookie(self):
        fake_resp = _make_fake_response(
            '<html><body><form action="/session" id="login_form"></form></body></html>',
            url="https://www.strava.com/clubs/1534169/recent_activity",
        )
        with patch("requests.get", return_value=fake_resp), patch("time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                sync_engine.scrape_club_activities_web("1534169", cookie="expired_cookie")
        self.assertIn("strava_cookie", str(ctx.exception))

    def test_scraper_raises_on_cloudflare_challenge(self):
        fake_resp = _make_fake_response(
            "<html><title>Just a moment...</title><div class='cf-challenge'>Checking browser</div></html>",
            url="https://www.strava.com/clubs/1534169/recent_activity",
        )
        with patch("requests.get", return_value=fake_resp), patch("time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                sync_engine.scrape_club_activities_web("1534169", cookie="abc")
        self.assertIn("chống bot", str(ctx.exception).lower())

    def test_scraper_raises_on_unrecognized_html_without_feed(self):
        fake_resp = _make_fake_response(
            "<html><body><div>Unexpected layout without feed</div></body></html>",
            url="https://www.strava.com/clubs/1534169/recent_activity",
        )
        with patch("requests.get", return_value=fake_resp), patch("time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                sync_engine.scrape_club_activities_web("1534169", cookie="abc")
        self.assertIn("strava_cookie", str(ctx.exception))

    def test_scraper_allows_confirmed_empty_strava_feed(self):
        html = (
            "<div data-react-class='Microfrontend' "
            "data-react-props='{&quot;scope&quot;:&quot;strava_feed&quot;,"
            "&quot;appContext&quot;:{&quot;preFetchedEntries&quot;:[]}}'></div>"
        )
        fake_resp = _make_fake_response(html)
        with patch("requests.get", return_value=fake_resp), patch("time.sleep"):
            result = sync_engine.scrape_club_activities_web("1534169", cookie="valid_cookie")
        self.assertEqual(result, [])

    def test_sync_club_activities_records_error_status_when_scraper_cookie_expired(self):
        db = self.Session()
        try:
            db.add_all([
                Config(key="sync_method", value="scraper"),
                Config(key="strava_cookie", value="expired_cookie"),
                CompetitionEvent(
                    title="SSO's HC",
                    strava_club_id="1534169",
                    start_date="2025-06-01",
                    end_date="2030-12-31",
                    is_active=True,
                ),
            ])
            db.commit()
        finally:
            db.close()

        err_msg = "Cookie Strava (_strava4_session) đã hết hạn hoặc bị chuyển hướng sang trang đăng nhập (/login)."
        with (
            patch.object(sync_engine, "SessionLocal", self.Session),
            patch.object(sync_engine, "scrape_club_activities_web", side_effect=RuntimeError(err_msg)),
        ):
            res = sync_engine._sync_club_activities_unlocked()

        self.assertEqual(res["status"], "error")
        self.assertEqual(res["new_activities"], 0)
        self.assertIn("Cookie Strava", res["error"])

        check_db = self.Session()
        try:
            cfg = {c.key: c.value for c in check_db.query(Config).all()}
            self.assertEqual(cfg["last_sync_status"], "error")
            self.assertEqual(cfg["last_sync_new_count"], "0")
            self.assertIn("Cookie Strava", cfg["last_sync_error"])
            self.assertEqual(check_db.query(Activity).count(), 0)
        finally:
            check_db.close()

    def _seed_api_event(self, db, strava_cookie: str = ""):
        comp = CompetitionEvent(
            title="SSO's HC",
            strava_club_id="1534169",
            start_date="2025-06-01",
            end_date="2030-12-31",
            is_active=True,
        )
        db.add(comp)
        db.commit()
        db.refresh(comp)
        return comp, {"sync_method": "api", "strava_cookie": strava_cookie}

    def test_club_api_404_with_short_typo_cookie_returns_clear_diagnostic(self):
        db = self.Session()
        try:
            comp, configs = self._seed_api_event(db, strava_cookie="g")
            fake_resp = MagicMock()
            fake_resp.status_code = 404
            fake_resp.raise_for_status = MagicMock()
            with (
                patch("requests.get", return_value=fake_resp) as mock_get,
                patch.object(sync_engine, "scrape_club_activities_web") as mock_scraper,
            ):
                # Khi response.raise_for_status được gọi trên 404 không có cookie hợp lệ
                import requests as req_mod
                http_err = req_mod.HTTPError("404 Client Error: Not Found", response=fake_resp)
                fake_resp.raise_for_status.side_effect = http_err
                res = sync_engine._sync_single_event(db, configs, "admin_token", comp)

            mock_get.assert_called_once()
            mock_scraper.assert_not_called()
            self.assertEqual(res["status"], "error")
            self.assertIn("404 Not Found", res["error"])
            self.assertIn("1534169", res["error"])
        finally:
            db.close()

    def test_club_api_404_with_valid_cookie_falls_back_to_scraper(self):
        db = self.Session()
        try:
            valid_cookie = "a" * 32
            comp, configs = self._seed_api_event(db, strava_cookie=valid_cookie)
            fake_resp = MagicMock()
            fake_resp.status_code = 404
            with (
                patch("requests.get", return_value=fake_resp),
                patch.object(sync_engine, "scrape_club_activities_web", return_value=[]) as mock_scraper,
            ):
                res = sync_engine._sync_single_event(db, configs, "admin_token", comp)

            mock_scraper.assert_called_once_with("1534169", valid_cookie)
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["new_activities"], 0)
        finally:
            db.close()

    def test_club_api_401_returns_reauth_message(self):
        import requests as req_mod
        db = self.Session()
        try:
            comp, configs = self._seed_api_event(db, strava_cookie="")
            fake_resp = MagicMock()
            fake_resp.status_code = 401
            fake_resp.raise_for_status.side_effect = req_mod.HTTPError(
                "401 Client Error: Unauthorized", response=fake_resp
            )
            with patch("requests.get", return_value=fake_resp):
                res = sync_engine._sync_single_event(db, configs, "expired_admin_token", comp)

            self.assertEqual(res["status"], "error")
            self.assertIn("401", res["error"])
            self.assertIn("Ủy quyền / Kết nối lại Strava", res["error"])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
