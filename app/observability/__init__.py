"""Zero-upward-dependency observability: tracing, crash hooks, artifacts, and env reports."""
from app.observability.artifacts import (
    BLOCK_PAGE_MARKERS,
    check_block_page,
    save_failure_artifacts,
)
from app.observability.crash_hooks import (
    StderrTee,
    install_exception_hooks,
    setup_asyncio_exception_handler,
)
from app.observability.env_report import (
    check_directory_writable,
    format_environment_report_text,
    get_chromium_executable_path,
    get_environment_report,
    get_free_disk_space_gb,
    get_package_version,
    log_environment_report,
    mask_proxy_url,
)
from app.observability.tracing import CANONICAL_STEPS, traced_step

__all__ = [
    "BLOCK_PAGE_MARKERS",
    "CANONICAL_STEPS",
    "StderrTee",
    "check_block_page",
    "check_directory_writable",
    "format_environment_report_text",
    "get_chromium_executable_path",
    "get_environment_report",
    "get_free_disk_space_gb",
    "get_package_version",
    "install_exception_hooks",
    "log_environment_report",
    "mask_proxy_url",
    "save_failure_artifacts",
    "setup_asyncio_exception_handler",
    "traced_step",
]
