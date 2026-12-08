"""Runtime environment diagnostics and structured reporting."""
from __future__ import annotations

import asyncio
import concurrent.futures
import getpass
import importlib.metadata
import importlib.util
import logging
import os
import platform
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.browser.session_utils import resolve_headless

logger = logging.getLogger(__name__)


def mask_proxy_url(url: str | None) -> str:
    """Mask username/password credentials in proxy URLs."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        if parts.username or parts.password:
            user = parts.username or ""
            netloc = f"{user}:***@{parts.hostname}"
            if parts.port:
                netloc = f"{netloc}:{parts.port}"
            return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        pass
    return re.sub(r"://([^:@]+):[^@]+@", r"://\1:***@", str(url))


def get_package_version(name: str) -> str:
    """Return installed package version or 'not installed'."""
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        pass
    except Exception:
        return "not installed"
    try:
        if importlib.util.find_spec(name) is None:
            return "not installed"
        return importlib.metadata.version(name)
    except Exception:
        return "not installed"


def get_chromium_executable_path() -> tuple[str, bool]:
    """Resolve chromium executable path using playwright and check existence."""
    try:
        def _resolve():
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                return p.chromium.executable_path

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_resolve)
            resolved = future.result(timeout=10)
            exists = os.path.exists(resolved) if resolved else False
            return str(resolved), exists
    except Exception as exc:
        return f"error resolving path ({type(exc).__name__}: {exc})", False


def check_directory_writable(dir_path: str | Path) -> tuple[bool, str]:
    """Test actual writability of a directory by writing and removing a temporary file."""
    p = Path(dir_path)
    try:
        p.mkdir(parents=True, exist_ok=True)
        test_file = p / f".write_test_{int(time.time() * 1000)}.tmp"
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink(missing_ok=True)
        return True, "writable"
    except Exception as exc:
        return False, f"not writable: {type(exc).__name__}: {exc}"


def get_free_disk_space_gb(path: str | Path) -> float | None:
    """Return free disk space in GB for the given path."""
    try:
        usage = shutil.disk_usage(str(path))
        return round(usage.free / (1024**3), 2)
    except Exception:
        return None


def get_environment_report(settings: Any = None, registry: Any = None) -> dict[str, Any]:
    """Generate structured dictionary containing full runtime environment details."""
    logs_dir = getattr(settings, "logs_dir", "logs") if settings else "logs"
    temp_dir = tempfile.gettempdir()

    logs_writable, logs_writable_msg = check_directory_writable(logs_dir)
    temp_writable, temp_writable_msg = check_directory_writable(temp_dir)
    logs_free_gb = get_free_disk_space_gb(logs_dir)

    chromium_path, chromium_exists = get_chromium_executable_path()

    # Event loop check
    loop_policy_name = type(asyncio.get_event_loop_policy()).__name__
    try:
        running_loop = asyncio.get_running_loop()
        loop_class = type(running_loop).__name__
    except RuntimeError:
        loop_class = "none (no running loop)"

    is_windows = sys.platform == "win32"
    proactor_class = getattr(asyncio, "ProactorEventLoop", None)
    is_proactor = False
    if is_windows:
        try:
            running_loop = asyncio.get_running_loop()
            is_proactor = proactor_class is not None and isinstance(running_loop, proactor_class)
        except Exception:
            is_proactor = False
        loop_status = f"{loop_class} (Proactor={is_proactor})"
        if loop_class != "none (no running loop)" and not is_proactor:
            loop_status += " [WARNING: SelectorEventLoop on Windows breaks Playwright subprocess spawning; ProactorEventLoop required]"
    else:
        loop_status = f"{loop_class} (policy={loop_policy_name})"

    # Effective carrier browser configurations
    carrier_configs: dict[str, Any] = {}
    if registry is not None and hasattr(registry, "all_classes"):
        try:
            for carrier_cls in registry.all_classes():
                defn = carrier_cls.definition
                b = defn.browser
                headless = resolve_headless(b.headless)

                carrier_configs[defn.code] = {
                    "headless": headless,
                    "configured_headless": b.headless,
                    "browser_mode": b.engine,
                    "channel": b.channel or "default",
                    "launch_args": ["--disable-blink-features=AutomationControlled"] if b.engine == "playwright_stealth" else [],
                    "proxy": mask_proxy_url(b.proxy.get("server") if isinstance(b.proxy, dict) else str(b.proxy or "")) if b.proxy else "none",
                    "user_agent": "default",
                    "batch_size": defn.batch_size,
                    "nav_timeout_s": b.nav_timeout_s,
                    "response_timeout_s": defn.response_timeout_s,
                    "idle_window_s": defn.idle_window_s,
                }
        except Exception as exc:
            carrier_configs["error"] = f"failed to inspect carrier configs: {exc}"

    # Credential decryption status (non-secret metadata only)
    backend_cfg = getattr(settings, "backend", None) if settings else None
    key_env = getattr(backend_cfg, "credentials_key_env", "SECRET_KEY") if backend_cfg else "SECRET_KEY"
    resolver_name = getattr(backend_cfg, "credential_resolver", "unknown") if backend_cfg else "unknown"
    credentials_status = {
        "resolver": resolver_name,
        "key_env": key_env,
        "key_configured": bool(os.environ.get(key_env)),
    }

    # Proxies
    proxies = {
        "HTTP_PROXY": mask_proxy_url(os.environ.get("HTTP_PROXY")),
        "HTTPS_PROXY": mask_proxy_url(os.environ.get("HTTPS_PROXY")),
        "NO_PROXY": os.environ.get("NO_PROXY", ""),
        "ALL_PROXY": mask_proxy_url(os.environ.get("ALL_PROXY")),
    }

    try:
        current_user = getpass.getuser()
    except Exception:
        current_user = "unknown"

    stealth_ver = get_package_version("playwright-stealth")
    if stealth_ver == "not installed":
        stealth_ver = get_package_version("playwright_stealth")

    return {
        "python": {
            "version": sys.version.replace("\n", " "),
            "executable": sys.executable,
            "platform": platform.platform(),
            "architecture": platform.machine(),
        },
        "system": {
            "user": current_user,
            "cwd": os.getcwd(),
            "session_name": os.environ.get("SESSIONNAME", "<none>"),
            "user_domain": os.environ.get("USERDOMAIN", "<none>"),
            "stdout_isatty": getattr(sys.stdout, "isatty", lambda: False)(),
        },
        "packages": {
            "playwright": get_package_version("playwright"),
            "patchright": get_package_version("patchright"),
            "playwright_stealth": stealth_ver,
            "pycryptodome": get_package_version("pycryptodome"),
        },
        "credentials": credentials_status,
        "browser_binaries": {
            "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "<unset>"),
            "chromium_executable_path": chromium_path,
            "chromium_executable_exists": chromium_exists,
        },
        "event_loop": {
            "policy": loop_policy_name,
            "loop_class": loop_class,
            "status": loop_status,
            "is_proactor_on_windows": is_proactor if is_windows else "n/a (non-windows)",
        },
        "storage": {
            "logs_dir": str(logs_dir),
            "logs_free_space_gb": logs_free_gb,
            "logs_dir_writable": logs_writable,
            "logs_dir_status": logs_writable_msg,
            "temp_dir": temp_dir,
            "temp_dir_writable": temp_writable,
            "temp_dir_status": temp_writable_msg,
        },
        "proxies": proxies,
        "carriers": carrier_configs,
    }


def format_environment_report_text(rep: dict[str, Any]) -> str:
    """Format report dictionary into a clean, human-readable multi-line log block."""
    creds = rep.get("credentials", {})
    lines = [
        "--- ENVIRONMENT REPORT ---",
        f"Python: {rep['python']['version']} | Executable: {rep['python']['executable']}",
        f"Platform: {rep['python']['platform']} ({rep['python']['architecture']})",
        f"User: {rep['system']['user']} | Domain: {rep['system']['user_domain']} | Session: {rep['system']['session_name']} | CWD: {rep['system']['cwd']} | isatty={rep['system']['stdout_isatty']}",
        f"Packages: playwright={rep['packages']['playwright']}, patchright={rep['packages']['patchright']}, playwright_stealth={rep['packages']['playwright_stealth']}, pycryptodome={rep['packages'].get('pycryptodome', 'not installed')}",
        f"Credentials: resolver={creds.get('resolver', 'unknown')}, key_env={creds.get('key_env', 'SECRET_KEY')}, key_configured={creds.get('key_configured', False)}",
        f"Browsers: PLAYWRIGHT_BROWSERS_PATH={rep['browser_binaries']['PLAYWRIGHT_BROWSERS_PATH']} | Chromium: {rep['browser_binaries']['chromium_executable_path']} (exists={rep['browser_binaries']['chromium_executable_exists']})",
        f"Asyncio Loop: {rep['event_loop']['status']}",
        f"Storage: logs_dir='{rep['storage']['logs_dir']}' (free={rep['storage']['logs_free_space_gb']} GB, {rep['storage']['logs_dir_status']}) | temp_dir='{rep['storage']['temp_dir']}' ({rep['storage']['temp_dir_status']})",
        f"Proxies: HTTP_PROXY='{rep['proxies']['HTTP_PROXY']}', HTTPS_PROXY='{rep['proxies']['HTTPS_PROXY']}', NO_PROXY='{rep['proxies']['NO_PROXY']}'",
    ]
    if rep.get("carriers"):
        lines.append("Carriers Effective Config:")
        for k, v in rep["carriers"].items():
            if isinstance(v, dict):
                lines.append(
                    f"  - {k}: headless={v.get('headless')} (config={v.get('configured_headless')}), mode={v.get('browser_mode')}, channel={v.get('channel')}, batch={v.get('batch_size')}, nav_timeout={v.get('nav_timeout_s')}s, resp_timeout={v.get('response_timeout_s')}s, proxy={v.get('proxy')}"
                )
            else:
                lines.append(f"  - {k}: {v}")
    lines.append("--- END ENVIRONMENT REPORT ---")
    return "\n".join(lines)


def log_environment_report(
    settings: Any = None,
    registry: Any = None,
    log_obj: logging.Logger = logger,
    level: int = logging.INFO,
) -> dict[str, Any]:
    """Generate and log environment report once per run."""
    report = get_environment_report(settings, registry)
    formatted = format_environment_report_text(report)
    log_obj.log(level, "environment report\n%s", formatted)
    return report
