import os
import subprocess
import sys
from dotenv import load_dotenv

from app.utils.logger import get_logger
logger = get_logger(__name__)


def _load_dotenv_from_multiple_paths():
    """尝试多个位置加载 .env，适配源码运行和 PyInstaller 打包场景。

    PyInstaller 打包后当前工作目录是 EXE 所在目录，而源码运行时 .env
    通常在项目根目录或 backend/ 同级。遍历常见候选路径确保能命中。
    """
    candidates = []
    # 1. 当前工作目录（EXE 所在目录）
    candidates.append(os.path.join(os.getcwd(), '.env'))
    # 2. 本脚本所在目录（backend/）
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(script_dir, '.env'))
    # 3. 项目根目录（backend/../.env）
    candidates.append(os.path.join(script_dir, '..', '.env'))
    # 4. PyInstaller 打包后的 _internal/ 子目录
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        candidates.append(os.path.join(exe_dir, '_internal', '.env'))

    for path in candidates:
        normalized = os.path.normpath(path)
        if os.path.isfile(normalized):
            load_dotenv(normalized)
            return
    # 都没找到，fallback 到默认行为（从 CWD 找）
    load_dotenv()


_load_dotenv_from_multiple_paths()
import shutil
import time

_FFMPEG_CACHE_TTL = 30.0
_ffmpeg_cache = {"ts": 0.0, "ok": False, "path": None}


def _locate_ffmpeg() -> str:
    """定位 ffmpeg 可执行文件：FFMPEG_BIN_PATH（目录或文件）优先，其次系统 PATH。

    历史实现只遍历 PATH 找 `ffmpeg.exe` 文件名，然后靠裸名 `ffmpeg` 起子进程 ——
    在 uvicorn 事件循环里探测时 CreateProcess 会因句柄继承失败，明明装了却报 missing。
    这里改成先定位绝对路径，再用绝对路径探测。
    """
    configured = (os.getenv("FFMPEG_BIN_PATH") or "").strip().strip('"')
    if configured:
        if os.path.isdir(configured):
            exe = os.path.join(configured, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            # 用户显式配了目录，顺手补进 PATH，供 yt-dlp 等子进程直接调 "ffmpeg"
            os.environ["PATH"] = configured + os.pathsep + os.environ.get("PATH", "")
            if os.path.isfile(exe):
                return exe
        elif os.path.isfile(configured):
            return configured
        else:
            logger.warning("FFMPEG_BIN_PATH 指向的路径不存在: %s", configured)
    return shutil.which("ffmpeg")


def check_ffmpeg_exists(force: bool = False) -> bool:
    """ffmpeg 是否可用（结果缓存 30s，避免健康检查每次 fork 子进程）。"""
    now = time.time()
    if not force and (now - float(_ffmpeg_cache["ts"] or 0.0)) < _FFMPEG_CACHE_TTL:
        return bool(_ffmpeg_cache["ok"])

    path = _locate_ffmpeg()
    ok = False
    if path:
        try:
            subprocess.run(
                [path, "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=10,
            )
            ok = True
        except Exception as exc:
            # 文件在但起不来：缺依赖 DLL / 无执行权限 / 被杀软拦，把真实原因写进日志
            logger.warning("ffmpeg 探测失败 (%s): %s: %s", path, type(exc).__name__, exc)
    else:
        logger.info("PATH 与 FFMPEG_BIN_PATH 中均未找到 ffmpeg")

    _ffmpeg_cache.update({"ts": now, "ok": ok, "path": path})
    if ok:
        logger.info("ffmpeg 可用: %s", path)
    return ok


def ffmpeg_path() -> str:
    """返回 ffmpeg 绝对路径（找不到时回退裸名，交给子进程自己按 PATH 找）。"""
    return str(_ffmpeg_cache.get("path") or _locate_ffmpeg() or "ffmpeg")


def ensure_ffmpeg_or_raise():
    """
    校验 ffmpeg 是否可用，否则抛出异常并提示安装方式。
    """
    if not check_ffmpeg_exists():
        logger.error("未检测到 ffmpeg，请先安装后再使用本功能。")
        raise EnvironmentError(
            " 未检测到 ffmpeg，请先安装后再使用本功能。\n"
            "👉 下载地址：https://ffmpeg.org/download.html\n"
            "🪟 Windows 推荐：https://www.gyan.dev/ffmpeg/builds/\n"
            "💡 如果你已安装，请将其路径写入 `.env` 文件，例如：\n"
            "FFMPEG_BIN_PATH=/your/custom/ffmpeg/bin"
        )
