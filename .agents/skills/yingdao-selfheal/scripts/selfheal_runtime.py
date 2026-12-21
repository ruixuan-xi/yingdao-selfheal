"""本机运行目录约定：代码留在 skill，凭据与状态放到用户目录。

可用环境变量 ``YINGDAO_SELFHEAL_HOME`` 指定运行目录；未指定时：
- Windows: ``%LOCALAPPDATA%\\yingdao-selfheal``
- 其他系统: ``~/.local/share/yingdao-selfheal``

``.env``、``state/``、``logs/``、``skip_apps.txt`` 都属于本机数据，
不随 skill 目录分发，也不提交或打包给其他人。
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path


def _default_home() -> Path:
    override = (os.environ.get("YINGDAO_SELFHEAL_HOME") or "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "yingdao-selfheal"
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg).expanduser() / "yingdao-selfheal"
    return Path.home() / ".local" / "share" / "yingdao-selfheal"


RUNTIME_HOME = _default_home()
ENV_FILE = RUNTIME_HOME / ".env"
STATE_DIR = RUNTIME_HOME / "state"
LOGS_DIR = RUNTIME_HOME / "logs"
REPORTS_DIR = RUNTIME_HOME / "reports"
MEMORY_DIR = RUNTIME_HOME / "memory"
SKIP_APPS_FILE = RUNTIME_HOME / "skip_apps.txt"
UPLOAD_ARCHIVE_DIR = RUNTIME_HOME / "uploads"
JOB_TMP_DIR = STATE_DIR / "job_tmp"


def _clean_app_id(value: object) -> str:
    """规范化应用 ID；兼容从文档复制时自带尖括号的写法。"""
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == "<" and text[-1] == ">":
        text = text[1:-1].strip()
    return text


@dataclass(frozen=True)
class SkippedApps:
    """已解析的跳过规则。

    ``names`` 是兼容旧写法的应用名，会命中所有同名应用；``app_ids`` 是
    ``应用名 | robotUuid`` 写法的应用 ID，只按 ID 精确匹配，名称仅用于阅读。
    """

    names: frozenset[str] = frozenset()
    app_ids: frozenset[str] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.names or self.app_ids)

    def matches(self, name: object = "", app_id: object = "") -> bool:
        clean_name = str(name or "").strip()
        clean_id = _clean_app_id(app_id)
        return bool((clean_name and clean_name in self.names)
                    or (clean_id and clean_id in self.app_ids))

    def legacy_name_collisions(self, apps: Iterable[tuple[object, object]]) -> dict[str, tuple[str, ...]]:
        """返回旧式“只写名称”规则命中的重名应用：name -> 多个不同 app_id。"""
        ids_by_name: dict[str, set[str]] = {}
        for name, app_id in apps:
            clean_name = str(name or "").strip()
            clean_id = _clean_app_id(app_id)
            if clean_name and clean_id and clean_name in self.names:
                ids_by_name.setdefault(clean_name, set()).add(clean_id)
        return {name: tuple(sorted(ids)) for name, ids in ids_by_name.items() if len(ids) > 1}


def load_skipped_apps() -> SkippedApps:
    """读取用户维护的跳过名单（每次调用都重读）。

    每行格式：
    - ``应用名 | robotUuid``：推荐写法，按右边的应用 ID 精确匹配，左边名称仅用于阅读；
    - 旧写法只写应用名：继续兼容，按名称匹配（企业内重名时会命中多个应用）。
    # 开头为注释，空行忽略。
    """
    try:
        lines = SKIP_APPS_FILE.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return SkippedApps()
    names: set[str] = set()
    app_ids: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            _label, raw_id = line.rsplit("|", 1)
            app_id = _clean_app_id(raw_id)
            if app_id:
                app_ids.add(app_id)
            continue
        names.add(line)
    return SkippedApps(frozenset(names), frozenset(app_ids))


def job_temp_dir(job_uuid: str) -> Path:
    """每次自愈任务的临时文件目录（不要写进项目根目录）。"""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(job_uuid or "").strip())[:120] or "_unknown"
    return JOB_TMP_DIR / safe


def ensure_job_temp_dir(job_uuid: str) -> Path:
    path = job_temp_dir(job_uuid)
    path.mkdir(parents=True, exist_ok=True)
    return path


def cleanup_job_temp(job_uuid: str) -> bool:
    """任务到终态后清掉该任务的临时工作目录；目录不存在视为已清理。"""
    path = job_temp_dir(job_uuid)
    try:
        if path.resolve().parent != JOB_TMP_DIR.resolve():
            return False
        shutil.rmtree(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def ensure_runtime_dirs() -> None:
    for p in (RUNTIME_HOME, STATE_DIR, LOGS_DIR, REPORTS_DIR):
        p.mkdir(parents=True, exist_ok=True)


ensure_runtime_dirs()


# ---------------------------------------------------------------- 跨进程状态锁
_PATH_RLOCKS: dict[str, threading.RLock] = {}
_PATH_RLOCKS_GUARD = threading.Lock()
_HELD_DEPTH = threading.local()


class FileLock:
    """跨进程文件锁（同线程可重入）。

    watch / authorize / bridge / notify 是独立进程，threading.Lock 只能保护同进程线程。
    这里用目标状态文件旁边的 ``<文件名>.lock`` + OS 级锁（Windows msvcrt / POSIX flock）
    串行化整个“读取-修改-写回”过程。进程退出时 OS 自动释放，不会留下死锁。
    """

    def __init__(self, target: str | Path):
        self.target = Path(target)
        self.key = os.path.normcase(os.path.abspath(str(self.target)))

    def _rlock(self) -> threading.RLock:
        with _PATH_RLOCKS_GUARD:
            return _PATH_RLOCKS.setdefault(self.key, threading.RLock())

    def __enter__(self):
        depths = getattr(_HELD_DEPTH, "depths", None)
        if depths is None:
            depths = {}
            _HELD_DEPTH.depths = depths
        if depths.get(self.key, 0) > 0:
            depths[self.key] += 1
            return self

        rlock = self._rlock()
        rlock.acquire()
        fh = None
        locked = False
        try:
            self.target.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.target.with_name(self.target.name + ".lock")
            fh = open(lock_path, "a+b")
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            deadline = time.monotonic() + 120.0
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待状态锁超时：{self.target}")
                    time.sleep(0.05)
            depths[self.key] = 1
            self._fh = fh
            return self
        except BaseException:
            if locked and fh is not None:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            if fh is not None:
                fh.close()
            rlock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        depths = getattr(_HELD_DEPTH, "depths", {})
        depth = depths.get(self.key, 0)
        if depth > 1:
            depths[self.key] = depth - 1
            return False
        fh = getattr(self, "_fh", None)
        try:
            if fh is not None:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()
        finally:
            try:
                del self._fh
            except AttributeError:
                pass
            depths.pop(self.key, None)
            self._rlock().release()
        return False


def file_lock(target: str | Path) -> FileLock:
    """返回某个状态文件的跨进程互斥锁（可嵌套使用）。"""
    return FileLock(target)
