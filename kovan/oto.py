"""Tek kullanımlık model işi ve PreToolUse izin sınırı."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import sys
from contextlib import contextmanager, suppress
from pathlib import Path

from . import ipc
from .ayar import valid_excluded
from .protokol import canonical, decode, validate_data
from .sozlesme import Fault, Obj

PROFILE = Path("/opt/kovan/oto")
HOOK = "/opt/kovan/venv/bin/kovan-oto"
COMMANDS = ("/opt/kovan/venv/bin/kovan --json durum",
            "/opt/kovan/venv/bin/kovan --json araclar --karsi")
TIMEOUT = 600
MAX_OUTPUT = 1 << 20
FAIL_CODES = ("timeout", "too_large", "schema", "policy", "internal", "closed")
_META = {"tool_name", "tool_input", "session_id", "transcript_path", "cwd",
         "permission_mode", "hook_event_name", "tool_use_id"}


def _path(value, root):
    if not isinstance(value, str) or not value.isprintable() or "\\" in value:
        return False
    path = Path(value)
    return (root.is_absolute() and root != Path("/") and root.is_dir()
            and path.is_relative_to(root) and value == str(path)
            and not value.startswith("//") and ".." not in path.parts
            and not any(p.startswith(".") for p in path.parts)
            and not any(p.is_symlink() for p in (path, *path.parents))
            and path.resolve(strict=True) == path)


def _excluded(path: Path, root: Path, excluded, search: bool) -> bool:
    """Hariç tutulan yolun kendisi ya da içi; aramada ayrıca onu içine alan üst klasör."""
    for item in excluded:
        if not valid_excluded(item):
            return True
        target = root / item
        if path == target or path.is_relative_to(target):
            return True
        if search and target.is_relative_to(path):
            return True
    return False


def check_tool(request: Obj, root: Path | None, excluded=()) -> bool:
    try:
        if (not isinstance(request, dict) or request.keys() - _META
                or request.get("hook_event_name", "PreToolUse") != "PreToolUse"):
            return False
        name, args = request["tool_name"], request["tool_input"]
        if not isinstance(args, dict):
            return False
        if name == "Bash":
            return args.keys() == {"command"} and args["command"] in COMMANDS
        if root is None:
            return False
        if name == "Read":
            return (args.keys() == {"file_path"} and _path(args["file_path"], root)
                    and Path(args["file_path"]).is_file()
                    and not _excluded(Path(args["file_path"]), root, excluded, False))
        if name not in ("Grep", "Glob") or args.keys() != {"path", "pattern"}:
            return False
        pattern = args["pattern"]
        if not (isinstance(pattern, str) and pattern and pattern.isprintable()
                and _path(args["path"], root)):
            return False
        base = Path(args["path"])
        if _excluded(base, root, excluded, True):
            return False
        if name == "Grep":
            return not pattern.startswith("-") and (base.is_dir() or base.is_file())
        # Yalnız basit göreli jokerler. Süslü ayraç ve ters eğik çizgi yok.
        if not base.is_dir():
            return False
        for part in pattern.split("/"):
            if (not part or part.startswith(".")
                    or any(c in part for c in "\\{}[]!~:")):
                return False
            base = base / part
            if base.is_symlink():
                return False
        return True
    except (KeyError, OSError, ValueError, RuntimeError):
        return False


def _hook():
    allowed = False
    try:
        request = decode(sys.stdin.buffer.read(MAX_OUTPUT + 1), MAX_OUTPUT, False)
        root = os.environ.get("KOVAN_KASA")
        excluded = json.loads(os.environ.get("KOVAN_KASA_HARIC", "[]"))
        if not isinstance(excluded, list):
            raise ValueError("kasa_haric")
        allowed = check_tool(request, Path(root) if root else None, excluded)
    except (Fault, OSError, ValueError):
        pass
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "allow" if allowed else "deny"
    }}))
    return 0


def _argv(model, kasa):
    if not isinstance(model, str) or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", model):
        raise Fault("policy")
    reads = ["Read", "Grep", "Glob"] if kasa else []
    return [
        "claude", "-p", "--model", model, "--restricted", "--permission-mode", "dontAsk",
        "--tools", ",".join([*reads, "Bash"]), "--allowedTools", *reads,
        *(f"Bash({cmd})" for cmd in COMMANDS),
        "--disallowedTools", "Write", "Edit", "NotebookEdit", "Agent", "WebFetch",
        "WebSearch", "mcp__*", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands", "--no-session-persistence",
        "--settings", str(PROFILE / "settings.json"),
        "--system-prompt-file", str(PROFILE / "system.txt"),
        *(["--add-dir", kasa] if kasa else []), "--output-format", "json"
    ]


def _profile(kasa):
    for path in (PROFILE, PROFILE / "empty", PROFILE / "settings.json",
                 PROFILE / "system.txt", Path(HOOK)):
        info = path.lstat()
        directory = path in (PROFILE, PROFILE / "empty")
        valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
        if not valid or info.st_uid or info.st_mode & 0o022:
            raise Fault("policy")
    if (not os.access(HOOK, os.X_OK) or any((PROFILE / "empty").iterdir())
            or hashlib.sha256((PROFILE / "settings.json").read_bytes()).hexdigest()
            != "bfb360d48912d6272b4be89d6f47673350419ca59c3d064fbae76205dc06f51e"):
        raise Fault("policy")
    if kasa is not None and (not _path(kasa, Path(kasa))
                             or not os.statvfs(kasa).f_flag & os.ST_RDONLY):
        raise Fault("policy")


def validate_action(action):
    if not isinstance(action, dict):
        raise Fault("schema")
    kind = action.get("type")
    if kind == "none" and len(action) == 1:
        return
    if kind == "tool.call" and action.keys() == {"type", "name", "args"}:
        validate_data(kind, {"name": action["name"], "args": action["args"],
                             "rev": "0" * 64, "thread": None})
        return
    fields = {"type", "text"} if kind == "msg" else {"type", "text", "neden"}
    if kind not in ("msg", "sor") or action.keys() != fields:
        raise Fault("schema")
    for key in fields - {"type"}:
        validate_data("msg", {"thread": "00000000-0000-4000-8000-000000000000",
                              "reply_to": None, "subject": "x", "text": action[key]})


USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
              "cache_read_input_tokens")


def _usage(obj):
    """Yalnız sayısal token alanları. Eksik veya bozuk ölçüm None olur, uydurulmaz."""
    usage = obj.get("usage") if isinstance(obj, dict) else None
    if not isinstance(usage, dict):
        return None
    picked = {k: usage[k] for k in USAGE_KEYS if k in usage}
    if ("input_tokens" not in picked or "output_tokens" not in picked
            or any(type(v) is not int or not 0 <= v <= 2**40 for v in picked.values())):
        return None
    return picked


def _result(raw, meter=None):
    # Claude üst verisinde kesirli maliyet bulunabilir. Eylem ise dar JSON'dur.
    def unique(pairs):
        if len(pairs) != len(dict(pairs)):
            raise Fault("schema")
        return dict(pairs)

    def invalid(_):
        raise Fault("schema")

    try:
        obj = json.loads(raw.decode(), object_pairs_hook=unique, parse_constant=invalid)
        if meter is not None:
            # Eylem reddedilse de harcanan token sayılır.
            meter["usage"] = _usage(obj)
        if (not isinstance(obj, dict) or obj.get("type") != "result"
                or obj.get("subtype") != "success" or obj.get("is_error") is not False
                or not isinstance(obj.get("result"), str)):
            raise Fault("schema")
        action = decode(obj["result"].encode(), MAX_OUTPUT, False)
    except (ValueError, RecursionError):
        raise Fault("schema") from None
    validate_action(action)
    return action


async def _read(stream, limit):
    data = bytearray()
    while True:
        chunk = await stream.read(min(65536, limit + 1 - len(data)))
        if not chunk:
            return bytes(data)
        data.extend(chunk)
        if len(data) > limit:
            raise Fault("too_large")


async def _communicate(proc, payload, meter=None):
    async def feed():
        proc.stdin.write(payload)
        await proc.stdin.drain()
        proc.stdin.close()

    tasks = [asyncio.create_task(coro) for coro in
             (_read(proc.stdout, MAX_OUTPUT), _read(proc.stderr, 65536), feed(), proc.wait())]
    try:
        raw, _, _, status = await asyncio.gather(*tasks)
        if status:
            if meter is not None:
                with suppress(Fault, ValueError, RecursionError):
                    meter["usage"] = _usage(json.loads(raw.decode()))
            raise Fault("internal")
        return _result(raw, meter)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def invoke(job: Obj, meter: Obj | None = None) -> Obj:
    """meter verilirse model başladığında started, sonuçta usage alanı yazılır."""
    kasa = job["kasa"]
    _profile(kasa)
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE",
           "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
           if k in os.environ}
    if kasa:
        env["KOVAN_KASA"] = kasa
        env["KOVAN_KASA_HARIC"] = json.dumps(job.get("kasa_haric", []), ensure_ascii=False)
    instruction = job.get("kind") == "talimat"
    if instruction:
        payload = canonical(dict(kind="talimat", instruction=job["instruction"],
                                 untrusted=dict(message=job["message"], history=job["history"])))
    else:
        payload = canonical({key: job[key] for key in ("message", "permissions", "tools")})
    proc = await asyncio.create_subprocess_exec(
        *_argv(job["model"], kasa), cwd=PROFILE / "empty", env=env,
        close_fds=True, start_new_session=True, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    if meter is not None:
        meter.update(started=True, usage=None)
    try:
        action = await asyncio.wait_for(_communicate(proc, payload, meter), TIMEOUT)
        if instruction and action["type"] not in ("msg", "sor", "none"):
            raise Fault("policy")
        return action
    except asyncio.TimeoutError:
        raise Fault("timeout") from None
    finally:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        # Taşmada boruların bekleyen verisini de tüket, wait() kilitlenmesin.
        await asyncio.gather(proc.stdout.read(), proc.stderr.read(), proc.wait())


@contextmanager
def runner_lock(directory):
    fd = os.open(directory / "kovan-oto.lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise Fault("policy")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Fault("busy") from None
        yield
    finally:
        os.close(fd)


def _measured(meter):
    # Model başlamadıysa alan yok. Başladıysa ölçüm ya sayılardır ya da null.
    return {"usage": meter.get("usage")} if meter.get("started") else {}


async def _work(job, meter=None):
    ref = {k: job[k] for k in ("trigger_id", "lease")}
    meter = {} if meter is None else meter
    try:
        action = await invoke(job, meter)
    except (Fault, OSError) as exc:
        code = exc.code if isinstance(exc, Fault) and exc.code in FAIL_CODES else "internal"
        await ipc.call("job.fail", dict(ref, code=code, **_measured(meter)))
        return
    try:
        await ipc.call("job.finish", dict(ref, policy_rev=job["policy_rev"], action=action,
                                          usage=meter.get("usage")))
    except Fault as exc:
        if exc.code not in ("policy", "schema", "stale_catalog", "too_large"):
            raise
        code = "policy" if exc.code == "stale_catalog" else exc.code
        await ipc.call("job.fail", dict(ref, code=code, **_measured(meter)))


async def _session():
    async with ipc.watch(None) as events:
        change = asyncio.create_task(anext(events))
        work = None
        try:
            while True:
                job = await ipc.call("job.take", {})
                meter = {}
                if job:
                    work = asyncio.create_task(_work(job, meter))
                while True:
                    if work:
                        await asyncio.wait((work, change), return_when=asyncio.FIRST_COMPLETED)
                        if work.done():
                            await work
                            work = None
                            break
                    event = await change
                    change = asyncio.create_task(anext(events))
                    if not work:
                        break
                    if event.kind in ("policy", "fault") and event.item_id is None:
                        work.cancel()
                        await asyncio.gather(work, return_exceptions=True)
                        work = None
                        await ipc.call("job.fail", {"trigger_id": job["trigger_id"],
                                       "lease": job["lease"], "code": "policy",
                                       **_measured(meter)})
                        break
        finally:
            tasks = [t for t in (change, work) if t]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _preflight():
    # İzin kancası çalışmıyorsa hiçbir işi kiralama.
    _profile(None)
    for cmd, expected in ((COMMANDS[0], "allow"), ("id", "deny")):
        proc = await asyncio.create_subprocess_exec(
            HOOK, "--izin-denetle", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(canonical(
                dict(tool_name="Bash", tool_input={"command": cmd}))), 5)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise Fault("timeout") from None
        if proc.returncode or decode(raw, 4096, False) != {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": expected}}:
            raise Fault("policy")


async def _run():
    await _preflight()
    delay = 1
    while True:
        try:
            await _session()
        except (Fault, OSError, StopAsyncIteration):
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)


def main() -> int:
    if sys.argv[1:] == ["--izin-denetle"]:
        return _hook()
    if sys.argv[1:]:
        return 2
    try:
        with runner_lock(Path(os.environ["XDG_RUNTIME_DIR"])):
            asyncio.run(_run())
    except KeyboardInterrupt:
        return 130
    except (KeyError, Fault, OSError):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
