"""Tek iş için ayrı süreçte uygulanan Linux dosya sistemi sınırı."""

import ctypes
import os
import stat
import struct
import sys

# Linux x86-64, arm64 ve riscv64 syscall numaraları.
_CREATE, _ADD, _RESTRICT = 444, 445, 446
_EXEC, _WRITE, _READ, _LIST, _MAKE_REG = 1, 2, 4, 8, 1 << 8
_libc = ctypes.CDLL(None, use_errno=True)


def _call(number, *args):
    result = _libc.syscall(number, *args)
    if result < 0:
        raise OSError(ctypes.get_errno())
    return result


def _allow(rules, path, rights, *, data=False):
    fd = os.open(path, os.O_PATH | (os.O_NOFOLLOW if data else 0))
    try:
        if data and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError()
        # LANDLOCK_RULE_PATH_BENEATH, packed struct landlock_path_beneath_attr.
        _call(_ADD, rules, 1, struct.pack("=Qi", rights, fd), 0)
    finally:
        os.close(fd)


def _launch(files, argv):
    if os.uname().machine not in ("x86_64", "aarch64", "riscv64"):
        raise OSError()
    abi = _call(_CREATE, 0, 0, 1)
    # ABI 3 ile truncate da kapsanır. Eski çekirdekte aracı çalıştırma.
    if abi < 3:
        raise OSError()
    rules = _call(_CREATE, struct.pack("=Q", (1 << 15) - 1), 8, 0)
    try:
        _allow(rules, argv[0], _READ | _EXEC)
        for path in ("/usr/lib", "/usr/lib64", "/lib", "/lib64"):
            if os.path.isdir(path):
                _allow(rules, path, _READ | _LIST | _EXEC)
        for path in ("/etc/ld.so.cache", "/usr/share/zoneinfo/UTC", "/proc/self/mountinfo"):
            if os.path.isfile(path):
                _allow(rules, path, _READ)
        for path in files:
            _allow(rules, path, _READ, data=True)
        # Yalnız sürecin kendi özel çalışma dizininde geçici dosya oluşturabilir.
        # Katalogdaki root sahipli cwd işçiye bu hakkı vermez.
        cwd = os.stat(".")
        if cwd.st_uid == os.geteuid() and not cwd.st_mode & 0o077:
            _allow(rules, ".", _MAKE_REG | _WRITE)
        if _libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
            raise OSError()
        _call(_RESTRICT, rules, 0)
    finally:
        os.close(rules)
    argv[0] = os.path.realpath(argv[0])
    os.execv(argv[0], argv)


if __name__ == "__main__":
    try:
        end = 2 + int(sys.argv[1])
        _launch(sys.argv[2:end], sys.argv[end:])
    except (OSError, ValueError):
        sys.exit(126)
