"""Resource limits for the CURRENT process (called by ``hub.sandbox.boot`` before user code).

Windows: assigns the process to a new Job Object (ctypes, no pywin32, no admin needed) with a
per-process memory cap, an active-process cap, a CPU-time cap, kill-on-close and UI
restrictions (no clipboard, no global atoms, no desktop switch, no ExitWindows, no system
parameters). A process in a job cannot leave it, and its children inherit it.
POSIX: ``resource.setrlimit`` equivalents.

Every function returns ``(ok, detail)``; callers decide whether failure is fatal.
"""
from __future__ import annotations

import sys

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x8
JOB_OBJECT_LIMIT_PROCESS_TIME = 0x2
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x100
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
# Basic UI restrictions (JOBOBJECT_BASIC_UI_RESTRICTIONS.UIRestrictionsClass); HANDLES omitted on purpose
# (it breaks ordinary console programs).
UI_READCLIPBOARD = 0x2
UI_WRITECLIPBOARD = 0x4
UI_SYSTEMPARAMETERS = 0x8
UI_DISPLAYSETTINGS = 0x10
UI_GLOBALATOMS = 0x20
UI_DESKTOP = 0x40
UI_EXITWINDOWS = 0x80
UI_ALL_BUT_HANDLES = (UI_READCLIPBOARD | UI_WRITECLIPBOARD | UI_SYSTEMPARAMETERS | UI_DISPLAYSETTINGS
                      | UI_GLOBALATOMS | UI_DESKTOP | UI_EXITWINDOWS)
# Forge profile only (additive, never applied to run_python): also block USER handles from outside the job.
UI_HANDLES = 0x1
UI_FORGE = UI_ALL_BUT_HANDLES | UI_HANDLES
FORGE_NOFILE = 32

DEFAULT_MEMORY_BYTES = 1 << 30  # 1 GiB
DEFAULT_PROCESSES = 4


def apply_limits(memory_bytes: int = DEFAULT_MEMORY_BYTES, max_processes: int = DEFAULT_PROCESSES,
                 cpu_seconds: int = 20, *, forge: bool = False, fsize_bytes: int | None = None) -> tuple[bool, str]:
    """``forge=True`` is the Tool Forge profile (hub/forge/sandbox_runner.py): everything run_python gets plus, on
    POSIX, RLIMIT_FSIZE / RLIMIT_NOFILE / RLIMIT_CORE=0, and on Windows the USER-handles UI restriction. The default
    (``forge=False``) is byte-for-byte the pre-existing run_python profile."""
    if sys.platform == "win32":
        return _apply_windows(memory_bytes, max_processes, cpu_seconds, forge)
    return _apply_posix(memory_bytes, max_processes, cpu_seconds, forge, fsize_bytes)


def _apply_posix(memory_bytes: int, max_processes: int, cpu_seconds: int, forge: bool = False,
                 fsize_bytes: int | None = None) -> tuple[bool, str]:
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
        resource.setrlimit(resource.RLIMIT_NPROC, (max_processes, max_processes))
        if forge:
            fsize = int(fsize_bytes if fsize_bytes is not None else 1 << 20)
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
            resource.setrlimit(resource.RLIMIT_NOFILE, (FORGE_NOFILE, FORGE_NOFILE))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError) as e:
        return False, f"rlimit failed: {type(e).__name__}: {e}"
    return True, "rlimit"


def _apply_windows(memory_bytes: int, max_processes: int, cpu_seconds: int, forge: bool = False) -> tuple[bool, str]:
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class UIRESTR(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.GetCurrentProcess.restype = wintypes.HANDLE

    job = k32.CreateJobObjectW(None, None)
    if not job:
        return False, f"CreateJobObject failed ({ctypes.get_last_error()})"
    ext = EXTENDED()
    b = ext.BasicLimitInformation
    b.LimitFlags = (JOB_OBJECT_LIMIT_ACTIVE_PROCESS | JOB_OBJECT_LIMIT_PROCESS_TIME
                    | JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
    b.ActiveProcessLimit = max_processes
    b.PerProcessUserTimeLimit = int(cpu_seconds) * 10_000_000  # 100 ns units
    ext.ProcessMemoryLimit = int(memory_bytes)
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext)):  # ExtendedLimit
        return False, f"SetInformationJobObject(limits) failed ({ctypes.get_last_error()})"
    ui = UIRESTR(UI_FORGE if forge else UI_ALL_BUT_HANDLES)
    if not k32.SetInformationJobObject(job, 4, ctypes.byref(ui), ctypes.sizeof(ui)):  # BasicUIRestrictions
        return False, f"SetInformationJobObject(ui) failed ({ctypes.get_last_error()})"
    if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
        return False, f"AssignProcessToJobObject failed ({ctypes.get_last_error()})"
    return True, "job object"


# ---------------------------------------------------------------------------------------------- per-CHILD jobs (SA-W6-B M9)
def child_job(memory_bytes: int, max_processes: int) -> "object | None":
    """A Job Object (Windows) for ONE toolchain child: per-process memory cap, active-process cap, kill-on-close and the UI
    restrictions. Returns an opaque handle for :func:`assign_pid` / :func:`close_job`, or None (not Windows / failed:
    callers keep going with the scratch quota alone)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        class UIRESTR(ctypes.Structure):
            _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        ext = EXTENDED()
        ext.BasicLimitInformation.LimitFlags = (JOB_OBJECT_LIMIT_ACTIVE_PROCESS | JOB_OBJECT_LIMIT_PROCESS_MEMORY
                                                | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        ext.BasicLimitInformation.ActiveProcessLimit = int(max_processes)
        ext.ProcessMemoryLimit = int(memory_bytes)
        ui = UIRESTR(UI_ALL_BUT_HANDLES)
        if not (k32.SetInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext))
                and k32.SetInformationJobObject(job, 4, ctypes.byref(ui), ctypes.sizeof(ui))):
            k32.CloseHandle(job)
            return None
        return job
    except Exception:  # noqa: BLE001 - limits are best effort; the caller still has the quota and the timeout
        return None


def assign_pid(job: object, pid: int) -> bool:
    """Put process ``pid`` (and so its later children) into ``job``. False when it could not be done."""
    if job is None or sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x0100 | 0x0001, False, int(pid))      # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not h:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(job, h))
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return False


def close_job(job: object) -> None:
    """Close the handle; KILL_ON_JOB_CLOSE ends anything still inside."""
    if job is None or sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle(job)
    except Exception:  # noqa: BLE001
        pass
