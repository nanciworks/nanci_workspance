"""启动前环境/健康检查脚本。

用法：
    python scripts\\check_env.py

返回：
    所有检查通过则退出码 0，否则退出码 1。
"""
import importlib
import socket
import sys
from pathlib import Path

# 定位项目根目录
ROOT = Path(__file__).resolve()
while not (ROOT / "main.py").exists():
    ROOT = ROOT.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Windows 终端彩色输出
PASS = "\033[92m[PASS]\033[0m"
FAIL = "\033[91m[FAIL]\033[0m"
WARN = "\033[93m[WARN]\033[0m"

results = []


def _ok(msg: str):
    results.append(True)
    print(f"{PASS} {msg}")


def _err(msg: str):
    results.append(False)
    print(f"{FAIL} {msg}")


def _warn(msg: str):
    print(f"{WARN} {msg}")


def check_python_version():
    """Python >= 3.11（pydantic-settings 2.16 要求；3.10 已 EOL）"""
    ver = sys.version_info
    if ver.major >= 3 and ver.minor >= 11:
        _ok(f"Python version {ver.major}.{ver.minor}.{ver.micro}")
    else:
        _err(f"Python version {ver.major}.{ver.minor}.{ver.micro} (需要 >= 3.11，建议 3.12/3.13)")


def check_requirements():
    """requirements.txt 中的包已安装"""
    req_file = ROOT / "requirements.txt"
    if not req_file.exists():
        _err("未找到 requirements.txt")
        return
    missing = []
    # pip 包名 -> Python 模块名映射
    import_name_map = {
        "playwright-stealth": "playwright_stealth",
        "pillow": "PIL",
        "pycryptodome": "Crypto",
        "pymysql": "pymysql",
        "curl_cffi": "curl_cffi",
        "requests_toolbelt": "requests_toolbelt",
        "undetected-chromedriver": "undetected_chromedriver",
        "opencv-python": "cv2",
        "pydantic-settings": "pydantic_settings",
        "prometheus-client": "prometheus_client",
    }
    for line in req_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pkg = line.split("=")[0].split(">")[0].split("<")[0].strip().lower()
        module_name = import_name_map.get(pkg, pkg)
        try:
            importlib.import_module(module_name)
        except ImportError:
            missing.append(pkg)
    if missing:
        _err(f"缺少依赖包: {', '.join(missing)} (请运行 pip install -r requirements.txt)")
    else:
        _ok("requirements.txt 中的依赖已安装")


def check_playwright_chromium():
    """Playwright Chromium 已安装"""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                p.chromium
                _ok("Playwright Chromium 可用")
            except Exception as e:
                _err(f"Playwright Chromium 不可用: {e}")
    except Exception as e:
        _err(f"Playwright 导入失败: {e}")


def check_chrome_executable():
    """Chrome 可执行文件存在"""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        Path.home() / "AppData/Local/Google/Chrome/Application/chrome.exe",
    ]
    found = [c for c in candidates if Path(c).exists()]
    if found:
        _ok(f"Chrome 可执行文件: {found[0]}")
    else:
        _err("未找到 Chrome 可执行文件，请安装 Chrome 或修改 CHROME_PATHS")


def check_writable_dirs():
    """关键目录可写"""
    dirs = ["data", "logs", "browser_profile_walmart_a", "browser_profile_walmart_b",
            "data/product_images", "data/ip_cookies", "data/results", "data/baseline"]
    bad = []
    for name in dirs:
        p = ROOT / name
        p.mkdir(parents=True, exist_ok=True)
        test_file = p / ".write_test"
        try:
            test_file.write_text("ok", encoding="utf-8")
            test_file.unlink()
        except Exception as e:
            bad.append(f"{name}: {e}")
    if bad:
        _err("目录不可写: " + "; ".join(bad))
    else:
        _ok("关键目录可写")


def check_file_exists(path: Path, required: bool = True):
    """检查文件是否存在且非空"""
    rel = path.relative_to(ROOT)
    if not path.exists():
        ( _err if required else _warn )(f"文件不存在: {rel}")
        return
    if path.stat().st_size == 0:
        ( _err if required else _warn )(f"文件为空: {rel}")
        return
    _ok(f"文件存在且非空: {rel}")


def _safe_text(s: str) -> str:
    """控制台为 GBK 时，把不可编码字符去掉，避免 UnicodeEncodeError。"""
    try:
        return s.encode("gbk", errors="ignore").decode("gbk")
    except Exception:
        return s.encode("ascii", errors="ignore").decode("ascii")


def check_gpu_and_session():
    """GPU / 会话类型：T1+ 闸门要求硬件 ANGLE，RDP 会话常回退 Microsoft Basic Render。"""
    import subprocess as _sp
    gpus = []
    try:
        cp = _sp.run(["wmic", "path", "win32_VideoController", "get", "Name"],
                     capture_output=True, timeout=15)
        raw = (cp.stdout or b"").decode("utf-16-le", errors="ignore")
        if "Name" not in raw:
            raw = (cp.stdout or b"").decode("utf-8", errors="ignore")
        gpus = [_safe_text(ln.strip()) for ln in raw.splitlines()[1:] if ln.strip()]
    except Exception as e:
        _warn(f"GPU 查询失败: {e}")
    soft = []
    real = []
    for g in gpus:
        low = g.lower()
        # 真实 GPU 厂商名必为 ASCII；Microsoft/远程/基本适配器一律算软渲染
        if any(k in low for k in ("nvidia", "amd", "radeon", "geforce", "intel")):
            real.append(g)
        else:
            soft.append(g)
    session = ""
    try:
        cp = _sp.run(["query", "session"], capture_output=True, timeout=10)
        out = (cp.stdout or b"").decode("utf-8", errors="ignore")
        if "rdp-tcp" in out.lower() and ">" in out:
            for ln in out.splitlines():
                if ln.strip().startswith(">"):
                    session = "rdp" if "rdp" in ln.lower() else "console"
                    break
    except Exception:
        session = ""
    if real:
        _ok(f"GPU: {', '.join(real[:2])}（会话={session or '未知'}）")
    else:
        _warn(
            "未检测到硬件 GPU（仅 "
            + (", ".join(soft) if soft else "无显示适配器")
            + f"），会话={session or '未知'} → 闸门 software_renderer 必挂；"
            "T1+ 需带 GPU 的非 RDP 会话，或设 WALMART_GATE_REQUIRE_GPU=0 降级 T2"
        )


def check_ports():
    """CDP 端口 9222、9224 未被占用 + API 端口 8018 未被占用"""
    busy = []
    for port in (9222, 9224, 8018):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                busy.append(port)
    if busy:
        _warn(f"端口被占用: {busy} (请关闭已运行的 Chrome / API 服务)")
    else:
        _ok("CDP 端口 9222、9224 与 API 端口 8018 可用")


def check_module_imports():
    """关键模块可导入"""
    modules = [
        "config.settings",
        "config.walmart_config",
        "core.errors",
        "core.keys",
        "core.security",
        "core.filters",
        "core.pacing",
        "engines.http_engine",
        "browser.collect_dispatcher",
        "results",
        "scheduling.outbox",
        "observability.metrics",
        "utils.logger",
        "utils.ip_identity",
        "utils.event_store",
        "utils.proxy_geo",
        "utils.proxy_census",
        "utils.fingerprint",
        "utils.stealth_gate",
        "utils.ladder",
        "utils.session",
        "browser.walmart_store",
        "browser.product_extractor",
        "task_db",
        "worker",
        "worker_supervisor",
        "server",
    ]
    bad = []
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as e:
            bad.append(f"{name}: {e}")
    if bad:
        _err("模块导入失败: " + "; ".join(bad))
    else:
        _ok("关键模块可导入")


def main():
    print("=" * 60)
    print("  沃尔玛店铺采集服务 — 启动前环境检查")
    print("=" * 60)
    print()

    check_python_version()
    check_requirements()
    check_playwright_chromium()
    check_chrome_executable()
    check_gpu_and_session()
    check_writable_dirs()
    check_file_exists(ROOT / "config" / "proxies.txt")
    check_ports()
    check_module_imports()

    print()
    if all(results):
        print("\033[92m所有检查通过，可以启动 main.py\033[0m")
        return 0
    else:
        failed = len([r for r in results if not r])
        print(f"\033[91m存在 {failed} 项检查失败，请修复后再启动\033[0m")
        return 1


if __name__ == "__main__":
    sys.exit(main())
