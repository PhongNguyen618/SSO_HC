import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend import auth as auth_mod
from backend import main as main_mod
from backend.database import ArchivedEvent, Base
from backend.slide_studio_client import (
    SlideStudioClientError,
    build_sso_hc_slide_deck,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_SHELL_DIR = REPO_ROOT.parent / "SSO-Platform-Gateway" / "platform" / "design"


def _make_sample_snapshot():
    return {
        "schema": "sso-hc.summary-snapshot/v1",
        "is_legacy": False,
        "has_data": True,
        "event_id": 7,
        "event_title": "SSO HC Mùa Xuân 2026",
        "period_label": "Quý 1/2026",
        "start_date_vi": "01/01/2026",
        "end_date_vi": "31/03/2026",
        "kpis": {
            "total_registered_athletes": 30,
            "participating_athletes": 25,
            "total_activities": 120,
            "sso_activities": 95,
            "total_distance_km": 640.5,
            "sso_distance_km": 510.2,
            "total_kcal": 48200,
            "total_hours": 86.4,
            "total_reward_amount": 3500000,
        },
        "sports": [
            {"sport_type": "Run", "count": 80, "total_km": 520.0, "total_kcal": 35000},
            {"sport_type": "Walk", "count": 40, "total_km": 120.5, "total_kcal": 13200},
        ],
        "run_walk_top": {
            "Nam": [
                {
                    "rank": 1,
                    "full_name": "Nguyễn Văn An",
                    "department": "SSO - Điều độ",
                    "total_dist": 125.4,
                    "total_kcal": 8900,
                }
            ],
            "Nữ": [],
        },
        "sso_kcal_top": {"Nam": [], "Nữ": []},
        "dept_ranking": [
            {
                "rank": 1,
                "department": "SSO - Điều độ",
                "members": 12,
                "active": 11,
                "participation_rate": 92,
                "avg_kcal": 2100,
                "total_kcal": 25200,
                "total_km": 320.0,
            }
        ],
        "rewards": {
            "total_amount": 3500000,
            "reward_athletes_count": 5,
            "by_department": [{"department": "SSO - Điều độ", "count": 3, "total": 2000000}],
        },
        "monthly_trend": [{"month": "2026-01", "total_kcal": 15000}],
        "highlights": {},
    }


def _make_isolated_app():
    tmpdir = tempfile.TemporaryDirectory()
    db_path = os.path.join(tmpdir.name, "sso_hc_slide_test.db")
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _fk(dbapi_connection, _):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def _override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = _override_get_db
    return tmpdir, engine, Session


def test_build_sso_hc_slide_deck_real_and_no_data():
    snap = _make_sample_snapshot()
    deck = build_sso_hc_slide_deck({"id": 7, "title": "SSO HC Mùa Xuân 2026"}, snap)
    assert deck["provenance"]["source_app"] == "sso-hc"
    assert deck["provenance"]["source_ref"] == "event:7"
    layouts = [s["layout"] for s in deck["slides"]]
    assert layouts[0] == "cover"
    assert "kpi_grid" in layouts
    assert "chart_bar" in layouts
    assert "data_table" in layouts
    assert layouts[-1] == "quote_closing"

    try:
        build_sso_hc_slide_deck(
            {"id": 8, "title": "Empty Event"},
            {"has_data": False, "kpis": {"total_activities": 0}, "sports": [], "dept_ranking": []},
        )
        raise AssertionError("Phải raise NO_DATA khi không có hoạt động thật")
    except SlideStudioClientError as exc:
        assert exc.status_code == 400
        assert exc.code == "NO_DATA"


def test_compose_studio_endpoint_auth_and_fail_closed(monkeypatch):
    tmpdir, engine, Session = _make_isolated_app()
    try:
        db = Session()
        ev = ArchivedEvent(
            title="SSO HC Test",
            summary_text="Tổng kết",
            snapshot_json=json.dumps(_make_sample_snapshot(), ensure_ascii=False),
        )
        db.add(ev)
        db.commit()
        db.refresh(ev)
        ev_id = ev.id
        admin_token = auth_mod.create_admin_session(db, "admin_tester")
        db.close()

        client = TestClient(main_mod.app)

        # 1. Chưa đăng nhập admin -> 401
        r_unauth = client.post(f"/api/event/{ev_id}/slides/compose-studio")
        assert r_unauth.status_code == 401
        assert r_unauth.json()["code"] == "ADMIN_LOGIN_REQUIRED"

        # 2. Đã đăng nhập nhưng chưa cấu hình -> 503 UNCONFIGURED
        monkeypatch.delenv("IMAGE_TO_TEXT_URL", raising=False)
        monkeypatch.delenv("IMAGE_TO_TEXT_SERVICE_TOKEN", raising=False)
        client.cookies.set(auth_mod.COOKIE_NAME, admin_token)
        r_unconf = client.post(f"/api/event/{ev_id}/slides/compose-studio")
        assert r_unconf.status_code == 503
        assert r_unconf.json()["code"] == "UNCONFIGURED"

        # 3. Lỗi kết nối upstream -> 503 UNAVAILABLE
        monkeypatch.setenv("IMAGE_TO_TEXT_URL", "http://127.0.0.1:5005")
        monkeypatch.setenv("IMAGE_TO_TEXT_SERVICE_TOKEN", "tok_test_sso_hc_slide_studio_123456")

        class _FailClient:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def post(self, *args, **kwargs):
                raise httpx.ConnectError("connection refused")

        with patch("backend.slide_studio_client.httpx.Client", _FailClient):
            r_unavail = client.post(f"/api/event/{ev_id}/slides/compose-studio")
        assert r_unavail.status_code == 503
        assert r_unavail.json()["code"] == "UNAVAILABLE"

        # 4. Upstream 201 -> trả receipt & studio_url, gửi X-Caller-App: sso-hc và owner_user
        captured = {}

        class _FakeResp:
            status_code = 201

            def json(self):
                return {
                    "status": "success",
                    "deck_id": "deck_20261230_abcd1234",
                    "version": 1,
                    "slides_count": 8,
                    "theme": "nsmo-official",
                    "editor_url": "/slides?deck_id=deck_20261230_abcd1234",
                    "public_url": "/slides?deck_id=deck_20261230_abcd1234",
                }

        class _OkClient:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def post(self, url, headers=None, json=None):
                captured["url"] = url
                captured["headers"] = headers or {}
                captured["json"] = json or {}
                return _FakeResp()

        with patch("backend.slide_studio_client.httpx.Client", _OkClient):
            r_ok = client.post(f"/api/event/{ev_id}/slides/compose-studio")
        assert r_ok.status_code == 201, r_ok.text
        body = r_ok.json()
        assert body["deck_id"] == "deck_20261230_abcd1234"
        assert body["studio_url"] == "http://127.0.0.1:5005/slides?deck_id=deck_20261230_abcd1234"
        assert captured["headers"].get("X-Caller-App") == "sso-hc"
        assert captured["json"].get("owner_user") == "admin_tester"
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()
        tmpdir.cleanup()


def test_nsmo_slide_shell_parity_with_canonical():
    css_copy = REPO_ROOT / "static" / "css" / "nsmo-slide-shell.css"
    js_copy = REPO_ROOT / "static" / "js" / "nsmo-slide-shell.js"
    css_canon = CANONICAL_SHELL_DIR / "nsmo-slide-shell.css"
    js_canon = CANONICAL_SHELL_DIR / "nsmo-slide-shell.js"
    assert css_copy.read_bytes() == css_canon.read_bytes()
    assert js_copy.read_bytes() == js_canon.read_bytes()
    tpl = (REPO_ROOT / "templates" / "event_slides.html").read_text(encoding="utf-8")
    assert "/static/css/nsmo-slide-shell.css" in tpl
    assert "/static/js/nsmo-slide-shell.js" in tpl
    assert "composeOnSlideStudio" in tpl


def test_validate_base_url_allows_host_docker_internal():
    from backend.slide_studio_client import _validate_base_url

    assert _validate_base_url("http://host.docker.internal:8111") == "http://host.docker.internal:8111"
    assert _validate_base_url("http://127.0.0.1:8111/") == "http://127.0.0.1:8111"
    assert _validate_base_url("https://ocr.ppt-sso.com/") == "https://ocr.ppt-sso.com"
