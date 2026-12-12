"""Confinement for a plugin process (Linux only; see ADR-0011).

Called once, in the plugin's own process, before any plugin code is imported. Each layer reports whether it
took effect, and the supervisor refuses a plugin whose required layers did not (fail closed). Nothing here
needs root: Landlock and seccomp both work with `no_new_privs`.

  rlimit    memory, open files, core files, file size
  landlock  files: read-only access to the Python install and the listed paths, write access to one private
            scratch directory, and the listed devices; TCP bind/connect denied; signals to, and abstract
            sockets of, processes outside the sandbox denied (needs a recent kernel)
  seccomp   any socket that is not AF_UNIX, ptrace, process_vm_*, perf_event_open, bpf, io_uring

What it does not do: it does not stop a plugin from using the CPU, from reading files the allow-list
includes, or from lying about what it sensed (the supervisor validates every event it returns).
"""
from __future__ import annotations

import ctypes
import os
import platform
import resource
import struct
import sys

LAYERS = ("rlimit", "landlock", "seccomp")

# ---- Landlock -------------------------------------------------------------------------------------------
_FS = {"execute": 1 << 0, "write_file": 1 << 1, "read_file": 1 << 2, "read_dir": 1 << 3, "remove_dir": 1 << 4,
       "remove_file": 1 << 5, "make_char": 1 << 6, "make_dir": 1 << 7, "make_reg": 1 << 8, "make_sock": 1 << 9,
       "make_fifo": 1 << 10, "make_block": 1 << 11, "make_sym": 1 << 12, "refer": 1 << 13,
       "truncate": 1 << 14, "ioctl_dev": 1 << 15}
_FIRST_ABI = {"refer": 2, "truncate": 3, "ioctl_dev": 5}
_NET_BIND_TCP, _NET_CONNECT_TCP = 1 << 0, 1 << 1
_SCOPE_ABSTRACT_UNIX, _SCOPE_SIGNAL = 1 << 0, 1 << 1
_FILE_RIGHTS = {"execute", "write_file", "read_file", "truncate", "ioctl_dev"}  # the rest apply to directories
_SYS_CREATE, _SYS_ADD, _SYS_RESTRICT = 444, 445, 446  # the same on x86_64 and aarch64


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    # without this a pointer is passed as a 32-bit int
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    return libc


def landlock_abi() -> int:
    """0 when Landlock is not available."""
    try:
        v = _libc().syscall(_SYS_CREATE, None, 0, 1)
    except (OSError, AttributeError):
        return 0
    return max(v, 0)


def _rights(names: set[str], abi: int) -> int:
    return sum(_FS[n] for n in names if abi >= _FIRST_ABI.get(n, 1))


def _landlock(read_paths: list[str], write_paths: list[str], device_paths: list[str]) -> dict:
    abi, libc = landlock_abi(), _libc()
    if abi < 1:
        return {"landlock": False}
    handled = _rights(set(_FS), abi)
    net = (_NET_BIND_TCP | _NET_CONNECT_TCP) if abi >= 4 else 0
    scoped = (_SCOPE_ABSTRACT_UNIX | _SCOPE_SIGNAL) if abi >= 6 else 0
    size = 8 if abi < 4 else 16 if abi < 6 else 24
    attr = struct.pack("<QQQ", handled, net, scoped)[:size]
    fd = libc.syscall(_SYS_CREATE, attr, size, 0)
    if fd < 0:
        return {"landlock": False}
    read = {"execute", "read_file", "read_dir"}
    write = set(_FS) - {"execute", "refer"}  # a private scratch directory: everything but moving files out
    device = {"read_file", "write_file", "ioctl_dev", "truncate"}

    def allow(path: str, names: set[str]) -> None:
        try:
            pfd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except OSError:
            return  # a path that does not exist grants nothing
        try:
            kind = names if os.path.isdir(path) else names & _FILE_RIGHTS
            rule = _PathBeneath(_rights(kind, abi) & handled, pfd)
            if rule.allowed_access and libc.syscall(_SYS_ADD, fd, 1, ctypes.byref(rule), 0) < 0:
                raise OSError(ctypes.get_errno(), f"landlock rule for {path}")
        finally:
            os.close(pfd)

    for p in read_paths:
        allow(p, read)
    for p in write_paths:
        allow(p, write | read)
    for p in device_paths:
        allow(p, device)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "no_new_privs")
    if libc.syscall(_SYS_RESTRICT, fd, 0) != 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    os.close(fd)
    return {"landlock": True, "landlock_abi": abi, "signals_scoped": bool(scoped & _SCOPE_SIGNAL),
            "tcp_denied": bool(net)}


# ---- seccomp --------------------------------------------------------------------------------------------
_ARCH = {"x86_64": (0xC000003E, {"socket": 41, "ptrace": 101, "process_vm_readv": 310, "process_vm_writev": 311,
                                  "perf_event_open": 298, "bpf": 321, "io_uring_setup": 425,
                                  "io_uring_enter": 426, "io_uring_register": 427}),
         "aarch64": (0xC00000B7, {"socket": 198, "ptrace": 117, "process_vm_readv": 270, "process_vm_writev": 271,
                                  "perf_event_open": 241, "bpf": 280, "io_uring_setup": 425,
                                  "io_uring_enter": 426, "io_uring_register": 427})}
_LD, _JEQ, _JGE, _RET = 0x20, 0x15, 0x35, 0x06
_ALLOW, _KILL, _EPERM = 0x7FFF0000, 0x80000000, 0x00050000 | 1
_AF_UNIX = 1


def _ins(code: int, jt: int, jf: int, k: int) -> bytes:
    return struct.pack("<HBBI", code, jt, jf, k)


def seccomp_program(machine: str | None = None) -> bytes:
    """The BPF program, split out so that tests can read it."""
    audit_arch, nr = _ARCH[machine or platform.machine()]
    p = [_ins(_LD, 0, 0, 4), _ins(_JEQ, 1, 0, audit_arch), _ins(_RET, 0, 0, _KILL)]  # a foreign ABI: kill
    p.append(_ins(_LD, 0, 0, 0))  # syscall number
    if audit_arch == 0xC000003E:  # x32 calls have bit 30 set and would dodge the numbers below
        p += [_ins(_JGE, 0, 1, 0x40000000), _ins(_RET, 0, 0, _KILL)]
    for name, number in nr.items():
        if name != "socket":
            p += [_ins(_JEQ, 0, 1, number), _ins(_RET, 0, 0, _EPERM)]
    p += [_ins(_JEQ, 0, 4, nr["socket"]),  # socket(domain, ...): only AF_UNIX
          _ins(_LD, 0, 0, 16), _ins(_JEQ, 0, 1, _AF_UNIX), _ins(_RET, 0, 0, _ALLOW), _ins(_RET, 0, 0, _EPERM),
          _ins(_RET, 0, 0, _ALLOW)]
    return b"".join(p)


def _seccomp() -> dict:
    if platform.machine() not in _ARCH:
        return {"seccomp": False}
    prog = seccomp_program()
    libc = _libc()
    buf = ctypes.create_string_buffer(prog, len(prog))
    fprog = struct.pack("HxxxxxxP", len(prog) // 8, ctypes.addressof(buf))
    fbuf = ctypes.create_string_buffer(fprog, len(fprog))
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(22, 2, ctypes.addressof(fbuf), 0, 0) != 0:  # SET_SECCOMP, FILTER
        return {"seccomp": False}
    return {"seccomp": True}


# ---- resource limits ------------------------------------------------------------------------------------
def _rlimit(memory_mb: int, open_files: int) -> dict:
    try:
        cap = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        resource.setrlimit(resource.RLIMIT_NOFILE, (open_files, open_files))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
    except (OSError, ValueError):
        return {"rlimit": False}
    return {"rlimit": True}


def python_paths() -> list[str]:
    """What the interpreter and the plugin's imports need to read."""
    keep = {sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix, "/usr", "/lib", "/lib64",
            "/etc/ld.so.cache", "/etc/localtime", "/dev/null", "/dev/urandom", "/dev/zero"}
    keep.update(p for p in sys.path if p and os.path.exists(p))
    return sorted(keep)


def apply(*, scratch: str, read_paths: list[str], devices: list[str], memory_mb: int = 256,
          open_files: int = 64) -> dict:
    """Confine this process. Returns which layers took effect (see LAYERS); never raises for a missing layer."""
    report: dict = {}
    report.update(_rlimit(memory_mb, open_files))
    try:
        report.update(_landlock(sorted({*python_paths(), *read_paths}), [scratch], devices))
    except OSError:
        report["landlock"] = False
    report.update(_seccomp())
    return report
