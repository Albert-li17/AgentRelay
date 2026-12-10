"""Run untrusted project code in a dedicated filesystem and PID namespace."""
import ctypes
import errno
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import tempfile
import time

SYSTEM_PATH = "/usr/bin:/bin"


def system_tool(name, *, required=True):
    path = shutil.which(name, path=SYSTEM_PATH)
    if path is None and required:
        raise RuntimeError(f"System executable is missing from {SYSTEM_PATH}: {name}")
    return path


GIT_ENV = {
    "PATH": SYSTEM_PATH, "LANG": "C.UTF-8", "HOME": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_ATTR_NOSYSTEM": "1",
}
OUTPUT_LIMIT = 16384


class Deadline(Exception):
    pass


class Cancelled(Exception):
    pass


def terminate(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def run(argv, *, env, cwd=None, timeout, check=None, stdin=None, inherited=(),
        output_limit=OUTPUT_LIMIT, strict_output=False, local_log=None):
    """Keep only bounded output and kill the group on expiry or cancellation."""
    with tempfile.TemporaryFile() as input_file:
        if stdin is not None:
            input_file.write(stdin)
            input_file.seek(0)
        proc = subprocess.Popen(
            argv, env=env, cwd=cwd, start_new_session=True, pass_fds=inherited,
            stdin=input_file if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        end = time.monotonic() + timeout
        output = bytearray()
        truncated = False
        logged_bytes = 0
        log_limit = 1024 * 1024
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while selector.get_map() or proc.poll() is None:
                    if check:
                        check()
                    if time.monotonic() >= end:
                        raise Deadline("Process time limit reached")
                    if not selector.get_map():
                        time.sleep(0.05)
                        continue
                    for key, _ in selector.select(0.1):
                        chunk = os.read(key.fd, 8192)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        if local_log is not None and logged_bytes <= log_limit:
                            keep = log_limit - logged_bytes
                            local_log.write(chunk[:keep])
                            logged_bytes += len(chunk)
                            if logged_bytes > log_limit:
                                local_log.write(b"\n[Local command log exceeded 1 MiB]\n")
                        output.extend(chunk)
                        if len(output) > output_limit:
                            if strict_output:
                                raise ValueError("Subprocess output exceeds its byte limit")
                            truncated = True
                            del output[:-output_limit]
            return proc.wait(), bytes(output), truncated
        finally:
            terminate(proc)
            proc.stdout.close()


def seccomp_policy():
    # Deny new network endpoints (including UNIX/netlink), namespace changes,
    # additional tasks, inherited-process introspection and io_uring.
    rules = (
        "socket", "socketpair", "connect", "bind", "listen",
        "accept", "accept4", "sendto", "sendmsg", "sendmmsg", "recvfrom",
        "recvmsg", "recvmmsg", "mount", "umount2", "pivot_root", "chroot",
        "open_tree", "move_mount", "fsopen", "fsconfig", "fsmount", "fspick",
        "mount_setattr", "setns", "unshare", "clone", "clone3", "fork", "vfork",
        "ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd",
        "io_uring_setup", "io_uring_enter", "io_uring_register", "bpf",
        "keyctl", "add_key", "request_key", "perf_event_open", "setsid",
        "setpgid", "open_by_handle_at", "name_to_handle_at", "userfaultfd",
    )
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                    ctypes.c_int, ctypes.c_uint]
    lib.seccomp_export_bpf.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    context = lib.seccomp_init(0x7fff0000)
    if not context:
        raise RuntimeError("Cannot initialize seccomp")
    try:
        for name in rules:
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if number <= -10000 or number == -1:
                raise RuntimeError(f"Unknown seccomp syscall: {name}")
            if lib.seccomp_rule_add(context, 0x50000 | errno.EPERM, number, 0):
                raise RuntimeError(f"Cannot block syscall: {name}")
        policy = tempfile.TemporaryFile()
        if lib.seccomp_export_bpf(context, policy.fileno()):
            policy.close()
            raise RuntimeError("Cannot export seccomp BPF")
        policy.seek(0)
        return policy
    finally:
        lib.seccomp_release(context)


def sandbox(workspace, command, *, write=False, timeout=30, check=None, stdin=None, local_log=None):
    with seccomp_policy() as policy:
        argv = [
            system_tool("bwrap"), "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL",
        ]
        # Distros with merged /usr use symlinks, while others have separate system trees.
        for directory in ("/usr/bin", "/usr/lib", "/usr/lib32", "/usr/lib64", "/usr/libx32",
                          "/bin", "/lib", "/lib32", "/lib64", "/libx32"):
            path = Path(directory)
            if path.is_symlink():
                target = path.resolve()
                if not target.is_relative_to("/usr"):
                    raise RuntimeError(f"Unsupported system library or binary path: {path}")
                argv.extend(("--symlink", str(target), directory))
            elif path.is_dir():
                argv.extend(("--ro-bind", directory, directory))
        argv += [
            "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind" if write else "--ro-bind", str(workspace), "/workspace",
            "--remount-ro", "/", "--chdir", "/workspace",
            "--seccomp", str(policy.fileno()),
        ]
        for key, value in {
            **GIT_ENV, "HOME": "/tmp", "TMPDIR": "/tmp", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        }.items():
            argv += ["--setenv", key, value]
        argv += ["--", system_tool("prlimit"), f"--cpu={max(1, int(timeout))}",
                 "--as=1073741824", "--fsize=4194304", "--nofile=64", "--core=0",
                 "--", *command]
        return run(argv, env=GIT_ENV, timeout=timeout, check=check, stdin=stdin,
                   inherited=(policy.fileno(),), local_log=local_log)


def probe(workspace, *, timeout=10, check=None):
    code = """import os, socket
assert os.getpid() < 10 and os.getcwd() == '/workspace'
assert not os.path.exists('/home') and not os.path.exists('/proc')
try:
    socket.socket()
except PermissionError:
    pass
else:
    raise AssertionError('network enabled')
print('isolated')
"""
    rc, output, _ = sandbox(Path(workspace), [system_tool("python3"), "-c", code],
                            timeout=timeout, check=check)
    if rc or output.strip() != b"isolated":
        raise RuntimeError(f"Sandbox self-check failed: {output.decode(errors='replace')[:400]}")
