"""Local process ownership, recoverable views and raw object validation."""

import contextlib
import hashlib
import os
import time
import zipfile
from pathlib import Path

from engine import digest, get, store, write
from engine import load as load
from engine import save as save


def io_path(path):
    """Allow SHA-named object files below long Windows folders."""
    path = Path(path)
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\?\\") or len(absolute) < 105:
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def filehash(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for b in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def view(path, data):
    # Non-authoritative views may be locked by Excel. Never retry an HTTP request for this.
    try:
        write(path, data)
        return True
    except PermissionError:
        fallback = path.with_name(path.stem + ".latest" + path.suffix)
        try:
            write(fallback, data)
        except PermissionError:
            print("표시 파일 쓰기 보류 · 원문 대장 유지", path, flush=True)
            return False
        print("원본 표시 파일이 열려 있습니다. 최신 내용", fallback, flush=True)
        return False


@contextlib.contextmanager
def local_lock(folder):
    # Hold a kernel lock for the lifetime of the worker. OS releases it on process exit.
    marker = folder / "running.lock"
    with (folder / ".worker32").open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("같은 담당자가 실행 중입니다.") from exc
        if marker.exists():
            if not marker.read_bytes().startswith(b"venfit32 "):
                raise ValueError("이전 버전 실행 여부와 잠금 확인 필요")
            marker.rename(folder / f"running-{time.time_ns()}.previous")
        with marker.open("xb") as mark:
            mark.write(f"venfit32 {os.getpid()}".encode())
        try:
            yield
        finally:
            marker.unlink(missing_ok=True)


def check_report(report, folder, checked, archives):
    items = report["records"] + report.get("public", []) + report.get("public_sources", [])
    if not report["records"]:
        raise ValueError("빈 원문 기록")
    for x in items:
        h = x.get("sha256")
        if not h:
            if x.get("status") in ("확보", "화면 틀"):
                raise ValueError("원문 식별값 누락")
            continue
        if h in checked:
            continue
        try:
            get(folder, h)
        except (ValueError, FileNotFoundError):
            if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
                raise ValueError("원문 식별값 형식") from None
            for path in archives:
                try:
                    with zipfile.ZipFile(path) as old:
                        raw = old.read("objects/" + h[:2] + "/" + h)
                    if digest(raw) != h:
                        continue
                    store(folder, raw)
                    print("기존 결과 ZIP에서 복원", h[:12], flush=True)
                    break
                except (zipfile.BadZipFile, OSError, KeyError, EOFError):
                    continue
            else:
                raise ValueError("원문 유실 또는 손상 " + h)
        checked.add(h)
