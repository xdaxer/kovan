"""Yeni kurulumlar için isteğe bağlı, elle açılan LUKS2 veri birimi."""
import argparse
import fcntl
import os
import pwd
import resource
import stat
import subprocess
import sys
from pathlib import Path

BASE = Path("/var/lib/kovan-disk")
IMAGE = BASE / "data.luks"
TARGET = Path("/var/lib/kovan")
NAME = "kovan-data"
DEVICE = Path("/dev/mapper") / NAME


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def run(*args, key=None):
    subprocess.run(args, input=key, check=True, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})


def check_path(path, mode, kind):
    info = path.lstat()
    require(kind(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == mode,
            f"Sahip, tür veya izin hatası: {path}")
    if kind is stat.S_ISREG:
        require(info.st_nlink == 1, "Ek bağlantı var")


def read_key(stream):
    key = stream.read(65)
    require(len(key) == 64, "Standart girdiden tam 64 rastgele bayt gerekli")
    return key


def prepare(size):
    require(1 <= size <= 1024, "Boyut 1–1024 GiB olmalı")
    require(not os.path.lexists(IMAGE), "Disk zaten var")
    # Mevcut veri dizinini bağlama altında gizleme.
    TARGET.mkdir(mode=0)
    with IMAGE.open("xb") as output:
        os.posix_fallocate(output.fileno(), 0, size * 1024**3)
        os.fsync(output.fileno())


def mount(key, create, account):
    check_path(TARGET, 0, stat.S_ISDIR)
    require(not any(TARGET.iterdir()), "Bağlama dizini boş olmalı")
    check_path(IMAGE, 0o600, stat.S_ISREG)
    if create:
        run("cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode",
            "--pbkdf-memory", "65536", "--key-file", "-", IMAGE, key=key)
    run("cryptsetup", "open", "--type", "luks2", "--key-file", "-", IMAGE, NAME, key=key)
    try:
        if create:
            run("mkfs.ext4", "-q", "-m", "0", DEVICE)
        run("mount", "-t", "ext4", "-o", "nodev,nosuid,noexec", DEVICE, TARGET)
    except BaseException:
        run("cryptsetup", "close", NAME)
        raise
    try:
        require(TARGET.stat().st_dev == DEVICE.stat().st_rdev, "Yanlış aygıt")
        if create:
            TARGET.chmod(0o700)
            os.chown(TARGET, account.pw_uid, account.pw_gid)
        info = TARGET.stat()
        require(info.st_uid == account.pw_uid and stat.S_IMODE(info.st_mode) == 0o700,
                "Veri dizini izinleri hatalı")
    except BaseException:
        close()
        raise


def close():
    require(TARGET.is_mount() and TARGET.stat().st_dev == DEVICE.stat().st_rdev,
            "Kovan birimi bağlı değil")
    run("umount", TARGET)
    run("cryptsetup", "close", NAME)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("kur", "ac", "kapat"))
    parser.add_argument("--gib", type=int)
    args = parser.parse_args()
    require((args.action == "kur") == (args.gib is not None), "Yalnız kur için --gib gerekli")
    require(os.geteuid() == 0, "root gerekli")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    account = pwd.getpwnam("kovand")
    require(account.pw_uid != 0, "Geçersiz hesap")
    if args.action == "kur":
        BASE.mkdir(mode=0o700)
    check_path(BASE, 0o700, stat.S_ISDIR)
    with (BASE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "kapat":
            close()
            return
        require(not os.path.lexists(DEVICE), "Aygıt adı kullanımda")
        key = read_key(sys.stdin.buffer)
        if args.action == "kur":
            prepare(args.gib)
        mount(key, args.action == "kur", account)


if __name__ == "__main__":
    main()
