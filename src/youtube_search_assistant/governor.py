#!/usr/bin/env python3
"""Hardware telemetry and a conservative concurrency planner."""

from __future__ import annotations

import ctypes
import math
import os
import platform
import time
from dataclasses import dataclass
from enum import Enum
from typing import NamedTuple

if platform.system() == "Windows":
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

        def to_uint64(self) -> int:
            return int((self.dwHighDateTime << 32) | self.dwLowDateTime)

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    _kernel32 = ctypes.windll.kernel32
    _GetSystemTimes = _kernel32.GetSystemTimes
    _GetSystemTimes.argtypes = [
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    _GetSystemTimes.restype = wintypes.BOOL

    _GlobalMemoryStatusEx = _kernel32.GlobalMemoryStatusEx
    _GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
    _GlobalMemoryStatusEx.restype = wintypes.BOOL
else:
    FILETIME = None  # type: ignore[assignment,misc]
    MEMORYSTATUSEX = None  # type: ignore[assignment,misc]
    _GetSystemTimes = None  # type: ignore[assignment]
    _GlobalMemoryStatusEx = None  # type: ignore[assignment]


class SystemState(str, Enum):
    NORMAL = "NORMAL"
    THROTTLED = "THROTTLED"
    CRITICAL = "CRITICAL"


class SystemMetrics(NamedTuple):
    cpu_percent: float
    ram_used_percent: float
    ram_avail_mb: float
    ram_total_mb: float
    vram_avail_mb: float | None = None
    vram_total_mb: float | None = None


@dataclass(frozen=True)
class ConcurrencyBudget:
    max_network_downloads: int
    max_worker_concurrency: int
    chunk_target_seconds: int
    allow_local_whisper: bool
    state: SystemState
    smoothed_load_pct: float
    available_ram_gb: float


class TelemetrySensor:
    __slots__ = (
        "_is_windows",
        "_prev_idle",
        "_prev_kernel",
        "_prev_user",
        "_idle_ft",
        "_kernel_ft",
        "_user_ft",
        "_mem_status",
    )

    def __init__(self) -> None:
        self._is_windows = platform.system() == "Windows" and _GetSystemTimes is not None
        if self._is_windows:
            self._idle_ft = FILETIME()
            self._kernel_ft = FILETIME()
            self._user_ft = FILETIME()
            self._mem_status = MEMORYSTATUSEX()
            self._mem_status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)

            _GetSystemTimes(
                ctypes.byref(self._idle_ft),
                ctypes.byref(self._kernel_ft),
                ctypes.byref(self._user_ft),
            )
            self._prev_idle = self._idle_ft.to_uint64()
            self._prev_kernel = self._kernel_ft.to_uint64()
            self._prev_user = self._user_ft.to_uint64()
        else:
            self._prev_idle = 0
            self._prev_kernel = 0
            self._prev_user = 0

    def sample(self) -> SystemMetrics:
        if not self._is_windows:
            try:
                import psutil

                cpu_pct = psutil.cpu_percent(interval=None)
                mem = psutil.virtual_memory()
                return SystemMetrics(
                    cpu_percent=round(cpu_pct, 2),
                    ram_used_percent=round(mem.percent, 1),
                    ram_avail_mb=round(mem.available / (1024 * 1024), 1),
                    ram_total_mb=round(mem.total / (1024 * 1024), 1),
                )
            except ImportError:
                cores = os.cpu_count() or 1
                getloadavg = os.__dict__.get("getloadavg")
                try:
                    cpu_pct = min(100.0, max(0.0, getloadavg()[0] / cores * 100.0)) if callable(getloadavg) else 50.0
                except OSError:
                    cpu_pct = 50.0
                total_mb = 8192.0
                available_mb = 2048.0
                if hasattr(os, "sysconf"):
                    try:
                        page_size = int(os.sysconf("SC_PAGE_SIZE"))
                        total_pages = int(os.sysconf("SC_PHYS_PAGES"))
                        available_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
                        total_mb = page_size * total_pages / (1024 * 1024)
                        available_mb = page_size * available_pages / (1024 * 1024)
                    except (OSError, ValueError):
                        pass
                used_pct = 100.0 * (1.0 - available_mb / total_mb) if total_mb else 75.0
                return SystemMetrics(
                    cpu_percent=round(cpu_pct, 2),
                    ram_used_percent=round(used_pct, 1),
                    ram_avail_mb=round(available_mb, 1),
                    ram_total_mb=round(total_mb, 1),
                )

        _GetSystemTimes(
            ctypes.byref(self._idle_ft),
            ctypes.byref(self._kernel_ft),
            ctypes.byref(self._user_ft),
        )
        curr_idle = self._idle_ft.to_uint64()
        curr_kernel = self._kernel_ft.to_uint64()
        curr_user = self._user_ft.to_uint64()

        d_idle = curr_idle - self._prev_idle
        d_kernel = curr_kernel - self._prev_kernel
        d_user = curr_user - self._prev_user

        self._prev_idle = curr_idle
        self._prev_kernel = curr_kernel
        self._prev_user = curr_user

        total_sys = d_kernel + d_user
        if total_sys > 0:
            busy_sys = total_sys - d_idle
            cpu_pct = max(0.0, min(100.0, (busy_sys / total_sys) * 100.0))
        else:
            cpu_pct = 0.0

        _GlobalMemoryStatusEx(ctypes.byref(self._mem_status))
        ram_total_mb = self._mem_status.ullTotalPhys / (1024 * 1024)
        ram_avail_mb = self._mem_status.ullAvailPhys / (1024 * 1024)
        ram_used_pct = float(self._mem_status.dwMemoryLoad)

        return SystemMetrics(
            cpu_percent=round(cpu_pct, 2),
            ram_used_percent=round(ram_used_pct, 1),
            ram_avail_mb=round(ram_avail_mb, 1),
            ram_total_mb=round(ram_total_mb, 1),
        )


class ResourceGovernor:
    def __init__(
        self,
        min_workers: int = 1,
        max_workers: int | None = None,
        theta_low: float = 65.0,
        theta_high: float = 82.0,
        theta_crit: float = 92.0,
        tau_seconds: float = 15.0,
        dwell_down_seconds: float = 30.0,
        dwell_up_seconds: float = 5.0,
    ) -> None:
        if min_workers < 1:
            raise ValueError("min_workers must be at least 1")
        resolved_max_workers = max_workers if max_workers is not None else min(8, max(2, os.cpu_count() or 4))
        if resolved_max_workers < min_workers:
            raise ValueError("max_workers cannot be lower than min_workers")
        if not 0 <= theta_low < theta_high < theta_crit <= 100:
            raise ValueError("load thresholds must satisfy 0 <= low < high < critical <= 100")
        if tau_seconds <= 0:
            raise ValueError("tau_seconds must be positive")
        if dwell_down_seconds < 0 or dwell_up_seconds < 0:
            raise ValueError("dwell times cannot be negative")

        self.sensor = TelemetrySensor()
        self.cpu_cores = os.cpu_count() or 4
        self.min_workers = min_workers
        self.max_workers = resolved_max_workers

        self.theta_low = theta_low
        self.theta_high = theta_high
        self.theta_crit = theta_crit

        self.tau = tau_seconds
        self.dwell_down = dwell_down_seconds
        self.dwell_up = dwell_up_seconds

        self.current_workers = max(self.min_workers, self.max_workers // 2)
        self.smoothed_load = 40.0
        self.state = SystemState.NORMAL

        self.last_sample_time = time.monotonic()
        self.last_state_change_time = time.monotonic()
        self.last_scale_time = time.monotonic()

    def update(self) -> ConcurrencyBudget:
        now = time.monotonic()
        dt = max(1e-4, now - self.last_sample_time)
        self.last_sample_time = now

        metrics = self.sensor.sample()
        raw_load = max(metrics.cpu_percent, metrics.ram_used_percent)

        alpha = 1.0 - math.exp(-dt / self.tau)
        self.smoothed_load += alpha * (raw_load - self.smoothed_load)

        new_state = self.state
        if self.smoothed_load >= self.theta_crit:
            new_state = SystemState.CRITICAL
        elif self.smoothed_load >= self.theta_high:
            if (now - self.last_state_change_time) >= self.dwell_up or self.state == SystemState.CRITICAL:
                new_state = SystemState.THROTTLED
        elif self.smoothed_load <= self.theta_low and (now - self.last_state_change_time) >= self.dwell_down:
            new_state = SystemState.NORMAL

        if new_state != self.state:
            self.state = new_state
            self.last_state_change_time = now

        free_ram_gb = metrics.ram_avail_mb / 1024.0

        if self.state == SystemState.CRITICAL:
            self.current_workers = self.min_workers
            self.last_scale_time = now
        elif self.state == SystemState.THROTTLED:
            if (now - self.last_scale_time) >= self.dwell_up:
                self.current_workers = max(self.min_workers, self.current_workers - 1)
                self.last_scale_time = now
        elif self.state == SystemState.NORMAL:
            if (now - self.last_scale_time) >= self.dwell_down:
                if self.current_workers < self.max_workers and free_ram_gb >= 2.5:
                    self.current_workers += 1
                self.last_scale_time = now

        max_network = 1 if self.state == SystemState.CRITICAL else min(2, self.current_workers)
        allow_whisper = free_ram_gb >= 4.0 and self.state != SystemState.CRITICAL
        chunk_seconds = 600 if self.state == SystemState.NORMAL else 400

        return ConcurrencyBudget(
            max_network_downloads=max_network,
            max_worker_concurrency=self.current_workers,
            chunk_target_seconds=chunk_seconds,
            allow_local_whisper=allow_whisper,
            state=self.state,
            smoothed_load_pct=round(self.smoothed_load, 1),
            available_ram_gb=round(free_ram_gb, 2),
        )


_GLOBAL_GOVERNOR: ResourceGovernor | None = None


def get_resource_governor() -> ResourceGovernor:
    global _GLOBAL_GOVERNOR
    if _GLOBAL_GOVERNOR is None:
        _GLOBAL_GOVERNOR = ResourceGovernor()
    return _GLOBAL_GOVERNOR
