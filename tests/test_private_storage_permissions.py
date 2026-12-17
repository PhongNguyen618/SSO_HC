import os
import stat
from types import SimpleNamespace

import docker_entrypoint
from backend import database


def test_safe_restrict_permissions_skips_chmod_when_owner_differs(tmp_path, monkeypatch):
    target = tmp_path / "deleted_activities_backup.jsonl"
    target.write_text("", encoding="utf-8")

    chmod_calls = []
    monkeypatch.setattr(database.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(
        database.os,
        "stat",
        lambda path, *args, **kwargs: SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFREG | 0o644),
    )
    monkeypatch.setattr(
        database.os,
        "chmod",
        lambda path, mode: chmod_calls.append((path, mode)),
    )

    assert database.safe_restrict_permissions(str(target), 0o600) is False
    assert chmod_calls == []


def test_safe_restrict_permissions_applies_chmod_when_owner_matches(tmp_path, monkeypatch):
    target = tmp_path / "deleted_activities_backup.jsonl"
    target.write_text("", encoding="utf-8")

    chmod_calls = []
    monkeypatch.setattr(database.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(
        database.os,
        "stat",
        lambda path, *args, **kwargs: SimpleNamespace(st_uid=1000, st_gid=1000, st_mode=stat.S_IFREG | 0o644),
    )
    monkeypatch.setattr(
        database.os,
        "chmod",
        lambda path, mode: chmod_calls.append((path, mode)),
    )

    assert database.safe_restrict_permissions(str(target), 0o600) is True
    assert chmod_calls == [(str(target), 0o600)]


def test_get_private_audit_log_path_does_not_self_lock_on_foreign_uid(tmp_path, monkeypatch):
    db_path = tmp_path / "SSO_HC.db"
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit_file = audit_dir / "deleted_activities_backup.jsonl"
    audit_file.write_text('{"id": 1}\n', encoding="utf-8")

    chmod_calls = []
    monkeypatch.setattr(database, "get_sqlite_db_path", lambda: str(db_path))
    monkeypatch.setattr(database.os, "geteuid", lambda: 1000, raising=False)

    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if os.path.abspath(path) in {os.path.abspath(audit_dir), os.path.abspath(audit_file)}:
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=st.st_mode)
        return st

    monkeypatch.setattr(database.os, "stat", fake_stat)
    monkeypatch.setattr(
        database.os,
        "chmod",
        lambda path, mode: chmod_calls.append((path, mode)),
    )

    resolved = database.get_private_audit_log_path()
    assert resolved == str(audit_file)
    assert chmod_calls == []
    with open(resolved, "a", encoding="utf-8") as fh:
        fh.write('{"id": 2}\n')
    assert '{"id": 2}' in audit_file.read_text(encoding="utf-8")


def test_docker_entrypoint_builds_uvicorn_argv_and_repairs_root_owned_bind_mount(tmp_path, monkeypatch):
    assert docker_entrypoint.build_uvicorn_argv({}) == [
        "uvicorn",
        "backend.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--proxy-headers",
        "--forwarded-allow-ips",
        "127.0.0.1",
    ]
    assert docker_entrypoint.build_uvicorn_argv({"FORWARDED_ALLOW_IPS": "172.18.0.0/16"})[-1] == "172.18.0.0/16"

    data_root = tmp_path / "data"
    audit_dir = data_root / "audit"
    backups_dir = data_root / "backups"
    uploads_root = tmp_path / "uploads"
    avatars_dir = uploads_root / "avatars"
    audit_dir.mkdir(parents=True)
    audit_file = audit_dir / "deleted_activities_backup.jsonl"
    audit_file.write_text("", encoding="utf-8")

    modes = {
        os.path.abspath(data_root): stat.S_IFDIR | 0o700,
        os.path.abspath(audit_dir): stat.S_IFDIR | 0o700,
        os.path.abspath(backups_dir): stat.S_IFDIR | 0o700,
        os.path.abspath(uploads_root): stat.S_IFDIR | 0o755,
        os.path.abspath(avatars_dir): stat.S_IFDIR | 0o755,
        os.path.abspath(audit_file): stat.S_IFREG | 0o600,
    }
    chown_calls = []
    chmod_calls = []
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        abs_path = os.path.abspath(path)
        if abs_path in modes:
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=modes[abs_path])
        return real_stat(path, *args, **kwargs)

    def fake_chown(path, uid, gid):
        chown_calls.append((os.path.abspath(path), uid, gid))
        raise PermissionError("simulated immutable WSL2 bind mount")

    def fake_chmod(path, mode):
        abs_path = os.path.abspath(path)
        chmod_calls.append((abs_path, mode))
        if abs_path in modes:
            file_type = stat.S_IFMT(modes[abs_path])
            modes[abs_path] = file_type | (mode & 0o7777)

    monkeypatch.setattr(docker_entrypoint.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(docker_entrypoint.os, "chown", fake_chown, raising=False)
    monkeypatch.setattr(docker_entrypoint.os, "stat", fake_stat)
    monkeypatch.setattr(docker_entrypoint.os, "chmod", fake_chmod)

    runtime_dirs = (
        str(data_root),
        str(audit_dir),
        str(backups_dir),
        str(uploads_root),
        str(avatars_dir),
    )
    docker_entrypoint.prepare_runtime_dirs(
        runtime_dirs,
        uid=1000,
        gid=1000,
        roots=(str(data_root), str(uploads_root)),
    )

    assert (os.path.abspath(audit_file), 1000, 1000) in chown_calls
    assert (os.path.abspath(audit_dir), 0o777) in chmod_calls
    assert (os.path.abspath(audit_file), 0o666) in chmod_calls
    assert docker_entrypoint._can_user_write(str(data_root), 1000, 1000) is True
    assert docker_entrypoint._can_user_write(str(audit_dir), 1000, 1000) is True
    assert docker_entrypoint._can_user_write(str(audit_file), 1000, 1000) is True

    # Verify chmod is NOT expanded when chown succeeds (st_uid == uid)
    chmod_calls.clear()
    monkeypatch.setattr(docker_entrypoint.os, "chown", lambda p, u, g: None, raising=False)
    monkeypatch.setattr(
        docker_entrypoint.os,
        "stat",
        lambda p, *a, **kw: SimpleNamespace(st_uid=1000, st_gid=1000, st_mode=stat.S_IFDIR | 0o700),
    )
    docker_entrypoint.prepare_runtime_dirs(
        runtime_dirs,
        uid=1000,
        gid=1000,
        roots=(str(data_root),),
    )
    assert chmod_calls == []
