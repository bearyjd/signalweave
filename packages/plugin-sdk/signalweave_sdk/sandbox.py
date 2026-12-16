"""Confinement for a plugin process (Linux only; see ADR-0011).

Called once, in the plugin's own process, before any plugin code is imported. Each layer reports whether it
took effect, and the supervisor refuses a plugin whose required layers did not (fail closed). Nothing here
needs root: Landlock and seccomp both work with `no_new_privs`.

  cpu       lower scheduling priority; orphaned descendants stay with the plugin so their CPU time is counted
  rlimit    memory, open files, core files, file size; optionally a lifetime CPU-seconds cap per process
  landlock  files: read-only access to the Python install and the listed paths, write access to one private
            scratch directory, and the listed devices; TCP bind/connect denied; signals to, and abstract
            sockets of, processes outside the sandbox denied (needs a recent kernel)
  seccomp   socket() altogether (only connected stream pairs from socketpair), ptrace, process_vm_*,
            perf_event_open, bpf, io_uring; what would take a process out of the CPU accounting: setsid,
            setpgid, CLONE_PARENT, clone3, a SIGCHLD action, giving up the subreaper role; and what could act
            on the supervisor: sched_setscheduler, sched_setattr, ioprio_set, and sched_setaffinity,
            sched_setparam, prlimit and setpriority unless aimed at the caller itself

The sandbox does not itself cap CPU use: the supervisor measures it and kills (see isolated.py). Nor does it
stop a plugin from reading files the allow-list includes, or from lying about what it sensed (the supervisor
validates every event it returns).
"""
from __future__ import annotations

import ctypes
import os
import platform
import resource
import signal
import struct
import sys

# required by default. "signals_scoped" (Landlock ABI 6) is the only thing that stops a plugin signalling the
# supervisor through SIGIO ownership (fcntl F_SETOWN + F_SETSIG + O_ASYNC), which seccomp does not filter, so
# kernels below ABI 6 are refused unless the operator lists a shorter `require`.
LAYERS = ("rlimit", "landlock", "seccomp", "signals_scoped")
# "cpu" may be required, but is not by default (ADR-0011). "container" and "container_limits" are attested by the
# supervisor, never by the plugin's process (ADR-0014): see CONTAINER_LAYERS.
KNOWN_LAYERS = ("cpu", *LAYERS, "container", "container_limits")
CONTAINER_LAYERS = ("rlimit", "seccomp", "container")  # the default `require` of backend = "container"
SUPERVISOR_LAYERS = ("container", "container_limits")
NICE = 10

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
# Refused whatever the arguments, on every architecture. socket(): a plugin has no use for a new socket that
# Landlock could not be relied on to confine (it does not stop connect() to a socket file). setsid and setpgid
# would take a process out of the group whose CPU time is measured. The scheduler and ioprio calls could
# starve the supervisor, which runs as the same user.
_DENIED = ("socket", "ptrace", "process_vm_readv", "process_vm_writev", "perf_event_open", "bpf",
           "io_uring_setup", "io_uring_enter", "io_uring_register", "setsid", "setpgid", "sched_setscheduler",
           "sched_setattr", "ioprio_set", "pidfd_send_signal")
# Signals: only to itself (its pid) or its own process group (0, or minus its pid: it leads its session).
# Landlock refuses the rest only from ABI 6. This covers the kill family only (not SIGIO ownership), a
# second layer on ABI 6 kernels; below ABI 6 the plugin is refused by default (LAYERS).
_SIGNALS = ("kill", "tkill", "tgkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo")
# Allowed only with a first argument (a pid) of 0, meaning the caller itself.
_OWN_PID = ("prlimit64", "sched_setaffinity", "sched_setparam")
_ARCH = {"x86_64": (0xC000003E, {"socket": 41, "ptrace": 101, "process_vm_readv": 310, "process_vm_writev": 311,
                                  "perf_event_open": 298, "bpf": 321, "io_uring_setup": 425,
                                  "io_uring_enter": 426, "io_uring_register": 427, "setsid": 112, "setpgid": 109,
                                  "sched_setscheduler": 144, "sched_setattr": 314, "ioprio_set": 251,
                                  "pidfd_send_signal": 424, "kill": 62, "tkill": 200, "tgkill": 234,
                                  "rt_sigqueueinfo": 129, "rt_tgsigqueueinfo": 297,
                                  "prlimit64": 302, "sched_setaffinity": 203, "sched_setparam": 142,
                                  "setpriority": 141, "socketpair": 53, "clone": 56, "clone3": 435, "prctl": 157,
                                  "rt_sigaction": 13}),
         "aarch64": (0xC00000B7, {"socket": 198, "ptrace": 117, "process_vm_readv": 270, "process_vm_writev": 271,
                                  "perf_event_open": 241, "bpf": 280, "io_uring_setup": 425,
                                  "io_uring_enter": 426, "io_uring_register": 427, "setsid": 157, "setpgid": 154,
                                  "sched_setscheduler": 119, "sched_setattr": 274, "ioprio_set": 30,
                                  "pidfd_send_signal": 424, "kill": 129, "tkill": 130, "tgkill": 131,
                                  "rt_sigqueueinfo": 138, "rt_tgsigqueueinfo": 240,
                                  "prlimit64": 261, "sched_setaffinity": 122, "sched_setparam": 118,
                                  "setpriority": 140, "socketpair": 199, "clone": 220, "clone3": 435, "prctl": 167,
                                  "rt_sigaction": 134})}
_LD, _AND, _JEQ, _JGE, _JSET, _RET = 0x20, 0x54, 0x15, 0x35, 0x45, 0x06
_ALLOW, _KILL, _EPERM, _ENOSYS = 0x7FFF0000, 0x80000000, 0x00050000 | 1, 0x00050000 | 38
_SOCK_TYPE_MASK, _SOCK_STREAM, _SOCK_SEQPACKET = 0xF, 1, 5
_CLONE_PARENT = 0x00008000
_PR_SET_CHILD_SUBREAPER = 36
_ARG0, _ARG1 = 16, 24  # offsets of the low 32 bits in seccomp_data (both architectures are little-endian)


def _assemble(program: list) -> bytes:
    """Instructions as (code, if_true, if_false, k), with labels (strings) between them. A jump is a number of
    instructions to skip, or the label to go to; BPF only jumps forwards."""
    labels: dict[str, int] = {}
    instructions: list[tuple] = []
    for item in program:
        if isinstance(item, str):
            labels[item] = len(instructions)
        else:
            instructions.append(item)
    out = []
    for i, (code, jt, jf, k) in enumerate(instructions):
        jt, jf = (labels[j] - i - 1 if isinstance(j, str) else j for j in (jt, jf))
        out.append(struct.pack("<HBBI", code, jt, jf, k))  # raises for a backward or too long jump
    return b"".join(out)


def seccomp_program(machine: str | None = None, own_pid: int | None = None) -> bytes:
    """The BPF program, split out so that tests can read it. own_pid is the process that will run it."""
    me = os.getpid() if own_pid is None else own_pid
    audit_arch, nr = _ARCH[machine or platform.machine()]

    def load(offset):
        return (_LD, 0, 0, offset)

    def jeq(k, if_true, if_false):
        return (_JEQ, if_true, if_false, k)

    def ret(value):
        return (_RET, 0, 0, value)

    p: list = [load(4), jeq(audit_arch, 1, 0), ret(_KILL), load(0)]  # a foreign ABI: kill; then the number
    if audit_arch == 0xC000003E:  # x32 calls have bit 30 set and would dodge the numbers below
        p += [(_JGE, 0, 1, 0x40000000), ret(_KILL)]
    p += [jeq(nr[name], "deny", 0) for name in _DENIED]
    # clone3 passes its flags in memory, which a filter cannot read; "not implemented" makes libc use clone
    p += [jeq(nr["clone3"], "enosys", 0)]
    # CLONE_PARENT would make a process a child of the supervisor, outside the plugin's tree
    p += [jeq(nr["clone"], 0, "not-clone"), load(_ARG0), (_JSET, "deny", "allow", _CLONE_PARENT), "not-clone"]
    # without the subreaper role, orphans and their CPU time go to init
    p += [jeq(nr["prctl"], 0, "not-prctl"), load(_ARG0), jeq(_PR_SET_CHILD_SUBREAPER, "deny", "allow"),
          "not-prctl"]
    # ignoring SIGCHLD (or SA_NOCLDWAIT) discards the CPU time of children; refuse any new SIGCHLD action
    p += [jeq(nr["rt_sigaction"], 0, "not-sigaction"), load(_ARG0), jeq(int(signal.SIGCHLD), 0, "allow"),
          load(_ARG1), jeq(0, 0, "deny"), load(_ARG1 + 4), jeq(0, "allow", "deny"),  # deny when act != NULL
          "not-sigaction"]
    p += [jeq(nr[name], "signal", 0) for name in _SIGNALS]
    p += [jeq(nr[name], "own", 0) for name in _OWN_PID[:-1]]
    p += [jeq(nr[_OWN_PID[-1]], 0, "not-own"), "own", load(_ARG0), jeq(0, "allow", "deny"), "not-own"]
    # a connected pair only: a datagram socket could be pointed at any socket file afterwards
    p += [jeq(nr["socketpair"], 0, "not-pair"), load(_ARG1), (_AND, 0, 0, _SOCK_TYPE_MASK),
          jeq(_SOCK_STREAM, "allow", 0), jeq(_SOCK_SEQPACKET, "allow", "deny"), "not-pair"]
    # os.nice(): itself (who == 0, which PRIO_PROCESS 0 or PRIO_PGRP 1); PRIO_USER would reach the supervisor
    p += [jeq(nr["setpriority"], 0, "allow"), load(_ARG0), (_JGE, "deny", 0, 2), load(_ARG1),
          jeq(0, "allow", "deny")]
    p += ["signal", load(_ARG0), jeq(0, "allow", 0), jeq(me, "allow", 0), jeq((1 << 32) - me, "allow", "deny")]
    p += ["allow", ret(_ALLOW), "deny", ret(_EPERM), "enosys", ret(_ENOSYS)]
    return _assemble(p)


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


# ---- CPU ------------------------------------------------------------------------------------------------
def _cpu() -> dict:
    """Lower this process's priority, and keep every descendant where the supervisor can measure it."""
    ok = True
    try:
        os.nice(NICE)
    except OSError:
        ok = False
    try:  # the child has its own session, so with autogrouping its nice value alone would not count against others
        with open("/proc/self/autogroup", "w") as f:
            f.write(str(NICE))
    except OSError:
        pass  # no autogrouping, or the kernel's rate limit: the nice value above is what "cpu" reports
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # an ignored SIGCHLD is inherited, and loses CPU time
        ok = _libc().prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0 and ok
    except (OSError, ValueError, AttributeError):
        ok = False
    return {"cpu": ok}


# ---- resource limits ------------------------------------------------------------------------------------
def _rlimit(memory_mb: int, open_files: int, cpu_seconds_max: int | None) -> dict:
    try:
        cap = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        resource.setrlimit(resource.RLIMIT_NOFILE, (open_files, open_files))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_NICE, (0, 0))  # setpriority can then only lower the priority
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
        if cpu_seconds_max:  # per process, over its whole life; the kernel kills at the limit
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds_max, cpu_seconds_max))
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
          open_files: int = 64, cpu_seconds_max: int | None = None) -> dict:
    """Confine this process. Returns which layers took effect (see KNOWN_LAYERS); never raises for a missing
    layer."""
    report: dict = {}
    report.update(_cpu())  # first: Landlock and seccomp close what it uses
    report.update(_rlimit(memory_mb, open_files, cpu_seconds_max))
    try:
        report.update(_landlock(sorted({*python_paths(), *read_paths}), [scratch], devices))
    except OSError:
        report["landlock"] = False
    report.update(_seccomp())
    return report
