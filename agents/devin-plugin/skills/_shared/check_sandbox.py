"""Filesystem, network and process isolation for local static checks."""

import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile


class VerificationError(ValueError):
    """Dependency verification could not be set up safely."""


class VerificationCancelled(VerificationError):
    """Verification was interrupted."""


@contextmanager
def cancel_on_sigterm():
    def cancel(signum, _frame):
        raise VerificationCancelled(
            f"verification cancelled by {signal.Signals(signum).name}"
        )

    previous = signal.signal(signal.SIGTERM, cancel)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _check_env(support: Path, tool_paths: Sequence[Path]) -> dict[str, str]:
    home = support / "home"
    temporary = support / "tmp"
    home.mkdir()
    temporary.mkdir()
    return {
        "PATH": os.pathsep.join(
            [*map(str, tool_paths), os.environ.get("PATH", os.defpath)]
        ),
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


_LINUX_RUNTIME = (
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/usr/bin",
    "/usr/sbin",
    "/usr/lib",
    "/usr/lib64",
    "/usr/libexec",
    "/usr/share",
    "/etc/alternatives",
    "/etc/ld.so.cache",
    "/etc/nsswitch.conf",
    "/etc/passwd",
    "/etc/group",
)

_BLOCK_HOST_SOCKETS = """\
import ctypes
import errno
import os
import socket
import sys

class Arg(ctypes.Structure):
    _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64)]

seccomp = ctypes.CDLL("libseccomp.so.2")
seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
seccomp.seccomp_init.restype = ctypes.c_void_p
seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
seccomp.seccomp_rule_add_array.argtypes = (
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Arg),
)
seccomp.seccomp_load.argtypes = (ctypes.c_void_p,)
seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)

context = seccomp.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
if not context:
    sys.exit(125)
deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
try:
    # Anonymous stream pairs support piped subprocesses. Datagram pairs can
    # still address other endpoints, so do not permit them.
    unix = (Arg(0, 4, socket.AF_UNIX, 0),)
    addressed_pair_types = (socket.SOCK_DGRAM, socket.SOCK_RAW)
    for name, args in (
        (b"socket", unix),
        # SCMP_CMP_MASKED_EQ ignores SOCK_NONBLOCK and SOCK_CLOEXEC.
        *((b"socketpair", (*unix, Arg(1, 7, 0xf, kind))) for kind in addressed_pair_types),
        (b"connect", ()), (b"bind", ()), (b"io_uring_setup", ()),
    ):
        number = seccomp.seccomp_syscall_resolve_name(name)
        if number < 0 or seccomp.seccomp_rule_add_array(context, deny, number, len(args), (Arg * len(args))(*args)):
            sys.exit(125)
    if seccomp.seccomp_load(context):
        sys.exit(125)
finally:
    seccomp.seccomp_release(context)
os.chdir(sys.argv[1])
os.environ["PATH"] = sys.argv[2]
os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
"""

_UNSHARE_SETUP = """set -eu
jail=$1 scratch=$2 worktree=$3 path=$4 filter=$5
shift 5
mount --make-rprivate / || exit 125
mount -t tmpfs -o nosuid,nodev tmpfs "$jail"
bind_read_only() {
    target=$(realpath -m -- "$jail$1")
    case "$target" in "$jail"/*) ;; *) exit 125 ;; esac
    if [ -d "$1" ]; then
        mkdir -p "$target"
    else
        mkdir -p "${target%/*}"
        [ -f "$target" ] || touch "$target"
    fi
    mount --bind "$1" "$target"
    mount -o remount,bind,ro,nosuid,nodev "$target"
}
while [ "$1" != "--" ]; do
    entry=$1
    shift
    if [ -L "$entry" ]; then
        ln -s "$(readlink "$entry")" "$jail$entry"
    elif [ -e "$entry" ]; then
        bind_read_only "$entry"
    fi
done
shift
mkdir "$jail/dev" "$jail/proc"
mount -t tmpfs -o nosuid,nodev tmpfs "$jail/dev"
for dev in null zero urandom; do
    touch "$jail/dev/$dev"
    mount --bind "/dev/$dev" "$jail/dev/$dev"
done
mount -t proc -o ro,nosuid,nodev,noexec proc "$jail/proc"
while [ "$1" != "--" ]; do
    bind_read_only "$1"
    shift
done
shift
mkdir -p "$jail$scratch"
mount --bind "$scratch" "$jail$scratch"
mount -o remount,bind,ro,nosuid,nodev "$jail$scratch"
for writable in "$worktree" "$HOME" "$TMPDIR"; do
    [ "$writable" != "$scratch" ] || continue
    mount --bind "$writable" "$jail$writable"
    mount -o remount,bind,rw,nosuid,nodev "$jail$writable"
done
while [ "$1" != "--" ]; do
    if [ -L "$jail$1" ]; then
        : # The resolved path is masked separately.
    elif [ -d "$jail$1" ]; then
        mount --bind "$jail.mask/directory" "$jail$1"
        mount -o remount,bind,ro,nosuid,nodev,noexec "$jail$1"
    elif [ -e "$jail$1" ]; then
        mount --bind "$jail.mask/file" "$jail$1"
        mount -o remount,bind,ro,nosuid,nodev,noexec "$jail$1"
    fi
    shift
done
shift
mount -t tmpfs -o remount,ro,nosuid,nodev tmpfs "$jail"
exec /usr/sbin/chroot "$jail" /usr/bin/setpriv --no-new-privs --bounding-set=-all --inh-caps=-all --ambient-caps=-all /usr/bin/python3 -I -S -c "$filter" "$worktree" "$path" "$@"
"""


def _credential_paths() -> tuple[Path, ...]:
    home = Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    paths = {
        home / name
        for name in (
            ".ssh",
            ".gnupg",
            ".netrc",
            "_netrc",
            ".aws",
            ".azure",
            ".docker",
            ".git-credentials",
            ".gitconfig",
            ".npmrc",
            ".pypirc",
            ".kube",
            ".git-credential-cache",
            "Library/Keychains",
            "Library/Application Support/GitHub CLI",
        )
    }
    paths.update(config / name for name in ("gh", "hub", "git", "gcloud"))
    paths.add(home / ".config/gh")
    paths.update(
        map(
            Path,
            (
                "/etc/ssh",
                "/etc/shadow",
                "/etc/gitconfig",
                "/Library/Keychains",
                "/System/Library/Keychains",
                "/run/user",
            ),
        )
    )
    for name in (
        "GH_CONFIG_DIR",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_CONFIG_FILE",
        "DOCKER_CONFIG",
        "NETRC",
        "GNUPGHOME",
        "KUBECONFIG",
        "SSH_AUTH_SOCK",
    ):
        if value := os.environ.get(name):
            paths.update(
                Path(entry).expanduser().absolute()
                for entry in value.split(os.pathsep)
                if entry
            )
    paths = {path for path in paths if path != Path("/") and path != home}
    resolved = {path.resolve() for path in paths}
    return tuple(
        sorted(path for path in paths | resolved if path not in (Path("/"), home))
    )


def _macos_profile(writable: Sequence[Path], masked: Sequence[Path]) -> str:
    def paths_rule(action, operation, paths):
        clauses = " ".join(
            f"(subpath {json.dumps(str(path), ensure_ascii=False)})" for path in paths
        )
        return f"({action} {operation} {clauses})"

    return "\n".join(
        (
            "(version 1)",
            "(allow default)",
            "(deny network*)",
            "(deny ipc-posix-sem*)",
            "(deny ipc-posix-shm*)",
            "(deny file-write*)",
            paths_rule("allow", "file-write*", writable),
            '(allow file-write* (literal "/dev/null"))',
            paths_rule("deny", "file-read*", masked),
            paths_rule("deny", "file-write*", masked),
            '(deny mach-lookup (global-name "com.apple.securityd") (global-name "com.apple.SecurityServer") (global-name "com.apple.security.agent"))',
        )
    )


def _linux_tool_paths(env: dict[str, str], masked: Sequence[Path]) -> list[str]:
    excluded = [Path(path) for path in ("/dev", "/proc", "/sys", "/run", "/var/run")]
    if runtime := os.environ.get("XDG_RUNTIME_DIR"):
        excluded.append(Path(runtime).resolve())
    if agent := os.environ.get("SSH_AUTH_SOCK"):
        excluded.append(Path(agent).absolute().parent.resolve())
    excluded.extend(masked)
    broad_roots = {
        Path(path) for path in ("/home", "/opt", "/tmp", "/usr", "/var", "/etc")
    }
    broad_roots.add(Path.home().resolve())
    runtime_dirs = [
        Path(path).resolve() for path in _LINUX_RUNTIME if Path(path).is_dir()
    ]
    executable = Path(sys.executable)
    prefix = Path(sys.base_prefix)
    binary = executable.resolve()
    executable_prefix = (
        executable.parents[len(binary.relative_to(prefix).parts) - 1]
        if binary.is_relative_to(prefix)
        else executable.parent
    )
    mounts: set[Path] = set()
    for entry in [
        *env["PATH"].split(os.pathsep),
        str(executable_prefix),
        sys.base_prefix,
    ]:
        location = Path(entry)
        if not location.is_absolute() or not location.is_dir():
            continue
        location = Path(os.path.normpath(location))
        if (location.parent / "pyvenv.cfg").is_file():
            location = location.parent
        canonical = location.resolve()
        if any(
            path == Path("/")
            or path in broad_roots
            or any(path.is_relative_to(root) for root in excluded)
            for path in (location, canonical)
        ):
            continue
        if not any(canonical.is_relative_to(root) for root in runtime_dirs):
            mounts.update((location, canonical))
    ordered: list[Path] = []
    for path in sorted(mounts, key=lambda path: (len(path.parts), path)):
        if not any(path.is_relative_to(parent) for parent in ordered):
            ordered.append(path)
    return list(map(str, ordered))


def _sandbox_prefix(
    scratch: Path,
    worktree: Path,
    env: dict[str, str],
    tool_paths: Sequence[Path],
) -> list[str] | None:
    masked = _credential_paths()
    if any(
        not path.is_dir() or any(path.is_relative_to(mask) for mask in masked)
        for path in tool_paths
    ):
        raise VerificationError(
            "--tool-path must designate a directory outside masked credential paths"
        )
    if sys.platform == "darwin":
        executable = Path("/usr/bin/sandbox-exec")
        writable = (
            (worktree, Path(env["HOME"]), Path(env["TMPDIR"]))
            if worktree != scratch
            else (Path(env["HOME"]), Path(env["TMPDIR"]))
        )
        return (
            [str(executable), "-p", _macos_profile(writable, masked)]
            if executable.is_file()
            else None
        )
    unshare = shutil.which("unshare", path=os.defpath)
    if sys.platform != "linux" or not unshare or not Path("/usr/bin/python3").is_file():
        return None
    mounts = _linux_tool_paths(env, masked)
    jail = scratch.parent / "jail"
    jail.mkdir(exist_ok=True)
    mask = scratch.parent / "jail.mask"
    mask.mkdir(exist_ok=True)
    (mask / "directory").mkdir(exist_ok=True)
    (mask / "file").touch()
    return [
        unshare,
        "--user",
        "--map-root-user",
        "--net",
        "--ipc",
        "--mount",
        "--pid",
        "--fork",
        "--kill-child",
        "/bin/sh",
        "-c",
        _UNSHARE_SETUP,
        "sh",
        str(jail),
        str(scratch),
        str(worktree),
        env["PATH"],
        _BLOCK_HOST_SOCKETS,
        *_LINUX_RUNTIME,
        "--",
        *mounts,
        "--",
        *map(str, masked),
        "--",
    ]


def _run(
    argv: Sequence[str],
    worktree: Path,
    env: dict[str, str],
    timeout: int,
    *,
    ready_marker: bytes = b"",
) -> dict:
    with (
        TemporaryFile(dir=env["TMPDIR"]) as stdout,
        TemporaryFile(dir=env["TMPDIR"]) as stderr,
    ):
        try:
            with subprocess.Popen(
                argv,
                cwd=worktree,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            ) as process:
                try:
                    code = process.wait(timeout=timeout)
                finally:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        except subprocess.TimeoutExpired:
            return {
                "status": "check_error",
                "detail": f"static check timed out after {timeout}s",
            }
        except OSError as error:
            return {"status": "check_error", "detail": str(error)}
        stdout.seek(0)
        ready = not ready_marker or stdout.read(len(ready_marker)) == ready_marker
        output = {}
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            size = stream.seek(0, os.SEEK_END)
            offset = len(ready_marker) if name == "stdout" and ready else 0
            stream.seek(max(offset, size - 8000))
            output[name] = stream.read().decode(errors="replace")
    status = (
        "check_error"
        if not ready
        else "pass"
        if code == 0
        else "check_failed"
        if 0 < code < 126
        else "check_error"
    )
    return {"status": status, "exit_code": code, **output}


def sandbox_available(scratch: Path, *, tool_paths: Sequence[Path] = ()) -> bool:
    with TemporaryDirectory(dir=scratch) as support:
        env = _check_env(Path(support), tool_paths)
        prefix = _sandbox_prefix(scratch, scratch, env, tool_paths)
        if not prefix:
            return False
        if sys.platform == "linux":
            env["PATH"] = os.defpath
        return _run([*prefix, "/bin/true"], scratch, env, 10)["status"] == "pass"


def run_check(
    worktree: Path,
    command: Sequence[str],
    timeout: int,
    *,
    tool_paths: Sequence[Path] = (),
) -> dict:
    with TemporaryDirectory(dir=worktree.parent) as support:
        env = _check_env(Path(support), tool_paths)
        prefix = _sandbox_prefix(worktree.parent, worktree, env, tool_paths)
        if prefix is None:
            return {
                "status": "check_error",
                "detail": "static-check sandbox unavailable",
            }
        if sys.platform == "linux":
            env["PATH"] = os.defpath
        marker = "PR_CHECK_SANDBOX_READY"
        wrapper = 'printf "%s\\n" "$1"; shift; exec "$@"'
        return _run(
            [*prefix, "/bin/sh", "-c", wrapper, "sh", marker, *command],
            worktree,
            env,
            timeout,
            ready_marker=(marker + "\n").encode(),
        )
