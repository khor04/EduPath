
import logging
import os
import threading

logger = logging.getLogger("edupath.memory")

MB = 1024 * 1024


def read_number(path):
    try:
        with open(path, "r") as f:
            value = f.read().strip()
        if value == "max":
            return None
        return int(value)
    except (OSError, ValueError):
        return None


def get_process_memory():
    """Read current Python process RSS on Linux."""
    try:
        with open("/proc/self/status", "r") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def get_container_memory():
    """Read cgroup memory usage where available."""
    paths = [
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    ]
    for path in paths:
        value = read_number(path)
        if value is not None:
            return value
    return None


def log_memory(label="periodic"):
    process = get_process_memory()
    container = get_container_memory()

    process_text = (
        f"{process / MB:.1f} MB"
        if process is not None else "unavailable"
    )
    container_text = (
        f"{container / MB:.1f} MB"
        if container is not None else "unavailable"
    )

    logger.warning(
        "[MEMORY] %s | Process: %s | Container: %s",
        label,
        process_text,
        container_text,
    )


def start_memory_monitor(interval=60):
    """Start a lightweight daemon thread for memory logging."""
    def monitor():
        log_memory("startup")
        while True:
            threading.Event().wait(interval)
            log_memory("periodic")

    thread = threading.Thread(
        target=monitor,
        name="edupath-memory-monitor",
        daemon=True,
    )
    thread.start()
