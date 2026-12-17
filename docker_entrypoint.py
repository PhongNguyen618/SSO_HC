"""Container entrypoint that repairs bind-mount permissions and drops to appuser."""

import os
import stat
import sys
from typing import Iterable, Mapping, Optional, Sequence

RUNTIME_DIRS = (
    "/app/data",
    "/app/data/audit",
    "/app/data/backups",
    "/app/static/uploads",
    "/app/static/uploads/avatars",
)


def build_uvicorn_argv(env: Optional[Mapping[str, str]] = None) -> list[str]:
    """Build the uvicorn argv list using FORWARDED_ALLOW_IPS from the environment."""
    source_env = env if env is not None else os.environ
    forwarded_allow_ips = source_env.get("FORWARDED_ALLOW_IPS") or "127.0.0.1"
    return [
        "uvicorn",
        "backend.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--proxy-headers",
        "--forwarded-allow-ips",
        forwarded_allow_ips,
    ]


def _iter_tree(root: str) -> Iterable[str]:
    if not os.path.exists(root):
        return
    if not os.path.isdir(root):
        yield root
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        yield dirpath
        for fname in filenames:
            yield os.path.join(dirpath, fname)


def prepare_runtime_dirs(
    dirs: Sequence[str],
    uid: int,
    gid: int,
    roots: Sequence[str] = ("/app/data", "/app/static/uploads"),
    *,
    force_repair: bool = False,
) -> None:
    """Create runtime directories and ensure appuser can access bind-mounted roots."""
    for directory in dirs:
        os.makedirs(directory, exist_ok=True)

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if not (force_repair or is_root):
        return

    chown_fn = getattr(os, "chown", None)
    for root in roots:
        for path in _iter_tree(root):
            if chown_fn is not None:
                try:
                    chown_fn(path, uid, gid)
                except OSError:
                    pass
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_uid != uid:
                mode = stat.S_IMODE(st.st_mode)
                if stat.S_ISDIR(st.st_mode):
                    if (mode & 0o007) != 0o007:
                        try:
                            os.chmod(path, mode | 0o777)
                        except OSError:
                            pass
                else:
                    if (mode & 0o006) != 0o006:
                        try:
                            os.chmod(path, mode | 0o666)
                        except OSError:
                            pass


def _can_user_write(path: str, uid: int, gid: int) -> bool:
    """Check via stat mode bits whether (uid, gid) has rw(x for dirs) access."""
    try:
        st = os.stat(path)
    except OSError:
        return False

    is_dir = stat.S_ISDIR(st.st_mode)
    required = 0o7 if is_dir else 0o6
    if st.st_uid == uid:
        perms = (st.st_mode >> 6) & 0o7
    elif st.st_gid == gid:
        perms = (st.st_mode >> 3) & 0o7
    else:
        perms = st.st_mode & 0o7

    if (perms & required) != required:
        return False

    if is_dir:
        audit_file = os.path.join(path, "deleted_activities_backup.jsonl")
        if os.path.exists(audit_file) and not _can_user_write(audit_file, uid, gid):
            return False

    return True


def main() -> None:
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        import pwd

        pw = pwd.getpwnam("appuser")
        prepare_runtime_dirs(RUNTIME_DIRS, pw.pw_uid, pw.pw_gid)

        required_paths = ["/app/data", "/app/data/audit"]
        audit_file = "/app/data/audit/deleted_activities_backup.jsonl"
        if os.path.exists(audit_file):
            required_paths.append(audit_file)

        if all(_can_user_write(p, pw.pw_uid, pw.pw_gid) for p in required_paths):
            os.initgroups(pw.pw_name, pw.pw_gid)
            os.setgid(pw.pw_gid)
            os.setuid(pw.pw_uid)
            os.environ["HOME"] = pw.pw_dir
            os.environ["USER"] = pw.pw_name
        else:
            print(
                "WARNING: bind-mounted /app/data is not writable by appuser; "
                "continuing as root to avoid startup crash loop.",
                file=sys.stderr,
                flush=True,
            )

    argv = build_uvicorn_argv()
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    main()
