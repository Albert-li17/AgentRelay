"""Whitelist-bounded snapshots and reviewable Git patches."""
import fnmatch
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .isolation import GIT_ENV, run, sandbox, system_tool
from .settings import project_roots

MAX_FILE = 2 * 1024 * 1024
MAX_SNAPSHOT = 64 * 1024 * 1024
MAX_FILES = 4000
DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
BLOCKED = {
    ".git", ".hg", ".svn", ".codex", ".agents", ".claude", ".claude.json", ".mcp.json", ".ssh", ".aws", ".azure",
    ".gnupg", ".kube", ".docker", ".config", ".local", ".ollama", ".cursor",
    ".cache", ".envrc", ".npmrc", ".pypirc", ".netrc", ".gitconfig", ".git-credentials", ".venv",
    "node_modules", "__pycache__", ".pytest_cache", "id_rsa", "id_ed25519",
    "credentials", "secrets", "passwd", "shadow", "auth.json",
}
SECRET_NAME = re.compile(
    r'(?:^|[_.-])(?:secret|secrets|credentials|password|passwords|token|tokens)(?:[_.-]|$)'
    r'|\.(?:pem|key|pfx|p12|jks|kdbx|keystore)$', re.IGNORECASE,
)


def forbidden(name):
    low = name.lower()
    return (low in BLOCKED or low == ".env" or low.startswith(".env.")
            or bool(SECRET_NAME.search(low)))


def parts_for(name):
    if not isinstance(name, str) or not name or len(name.encode()) > 900:
        raise ValueError("Invalid relative path")
    parts = name.split("/")
    if len(parts) > 40 or any(
        p in {"", ".", ".."} or forbidden(p) or "\\" in p
        or any(ord(char) < 32 or ord(char) == 127 for char in p) for p in parts
    ):
        raise ValueError("Path contains a protected or invalid component")
    return parts


def validate_patterns(patterns):
    if not isinstance(patterns, list) or not 1 <= len(patterns) <= 64:
        raise ValueError("Provide 1 to 64 authorized path patterns")
    for pattern in patterns:
        parts_for(pattern)
    return patterns


def open_absolute_dir(path):
    if not path.is_absolute():
        raise ValueError("Project directory must be absolute")
    handle = os.open("/", DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            next_handle = os.open(part, DIRECTORY_FLAGS, dir_fd=handle)
            os.close(handle)
            handle = next_handle
        return handle
    except BaseException:
        os.close(handle)
        raise


def directory_identity(path):
    fd = open_absolute_dir(path)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            raise ValueError("Project directory must belong to this user")
        return [info.st_dev, info.st_ino]
    finally:
        os.close(fd)


def project_path(raw, *, verify=True, settings=None, data_dir=None):
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Use an absolute project path without '..'")
    if data_dir and (path.is_relative_to(data_dir) or data_dir.is_relative_to(path)):
        raise ValueError("Worker data cannot be authorized as a project")
    home = Path.home().resolve()
    if path == home:
        raise ValueError("Authorize a specific project beneath the home directory")
    if home in path.parents and path.relative_to(home).parts[0].startswith("."):
        raise ValueError("Choose a project outside hidden home directories")
    parts_for(path.relative_to("/").as_posix())
    if any(root in path.parents for root in project_roots(settings)):
        if verify:
            directory_identity(path)
        return path
    raise ValueError("Choose a project beneath home, the system temporary directory or a configured project root")


class Scope:
    def __init__(self, approved, requested=None):
        self.approved = validate_patterns(approved)
        self.requested = validate_patterns(requested) if requested is not None else self.approved
        self.allows = (self.approved, self.requested)

    def includes(self, name):
        return all(any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)
                   for patterns in self.allows)

    def may_descend(self, name):
        prefix = name + "/"
        return all(any(
            re.split(r"[*?\[]", pattern, 1)[0].startswith(prefix)
            or prefix.startswith(re.split(r"[*?\[]", pattern, 1)[0])
            and re.search(r"[*?\[]", pattern)
            for pattern in patterns
        ) for patterns in self.allows)

    def path(self, root, name):
        parts = parts_for(name)
        if not self.includes(name):
            raise ValueError("Path is outside this task's file scope")
        target = root.joinpath(*parts)
        # Snapshot construction and patch validation also enforce this invariant.
        for path in (target, *target.parents):
            if path == root:
                break
            if path.is_symlink():
                raise ValueError("Symbolic links are excluded")
        return target


def snapshot(project, destination, scope, check, identity):
    """Traverse using anchored directory FDs. Copy only scoped regular files."""
    destination.mkdir(mode=0o700)
    total_bytes = files = scanned = 0

    def copy_dir(fd, prefix):
        nonlocal total_bytes, files, scanned
        with os.scandir(fd) as entries:
            for entry in entries:
                check()
                scanned += 1
                if scanned > 30000:
                    raise ValueError("Project scan limit reached; narrow the authorized scope")
                name = f"{prefix}{entry.name}"
                try:
                    parts_for(name)
                except (ValueError, UnicodeError):
                    continue
                if entry.is_dir(follow_symlinks=False) and scope.may_descend(name):
                    child = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=fd)
                    try:
                        copy_dir(child, name + "/")
                    finally:
                        os.close(child)
                elif entry.is_file(follow_symlinks=False) and scope.includes(name):
                    with os.fdopen(os.open(entry.name, FILE_FLAGS, dir_fd=fd), "rb") as source:
                        info = os.fstat(source.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            continue
                        if info.st_size > MAX_FILE:
                            raise ValueError(f"Authorized file exceeds 2 MiB: {name}")
                        content = source.read(MAX_FILE + 1)
                        if len(content) > MAX_FILE:
                            raise ValueError(f"Authorized file exceeds 2 MiB: {name}")
                    files += 1
                    total_bytes += len(content)
                    if files > MAX_FILES or total_bytes > MAX_SNAPSHOT:
                        raise ValueError("Snapshot limit reached; narrow the authorized scope")
                    target = destination / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    target.chmod(0o700 if info.st_mode & stat.S_IXUSR else 0o600)

    root = open_absolute_dir(project)
    try:
        info = os.fstat(root)
        if info.st_uid != os.getuid() or [info.st_dev, info.st_ino] != identity:
            raise ValueError("The authorized directory changed; reauthorize it locally")
        copy_dir(root, "")
    finally:
        os.close(root)


def inventory(root, scope, check):
    found = {}
    total = 0
    for directory, dirs, filenames in os.walk(root, followlinks=False):
        for name in dirs + filenames:
            check()
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            parts_for(relative)
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                if not scope.may_descend(relative):
                    raise ValueError(f"Directory is outside scope: {relative}")
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Patch produced a link or unsupported file")
            total += info.st_size
            if (not scope.includes(relative) or info.st_size > MAX_FILE
                    or total > MAX_SNAPSHOT or len(found) >= MAX_FILES):
                raise ValueError("Workspace exceeded the authorized file or size limits")
            found[relative] = info
    return found


def save_text(root, scope, name, content, check):
    target = scope.path(root, name)
    data = content.encode()
    if len(data) > 131072:
        raise ValueError("One write is limited to 128 KiB")
    current = inventory(root, scope, check)
    old = current.get(name)
    if len(current) + (old is None) > MAX_FILES:
        raise ValueError("Workspace file limit reached")
    if sum(info.st_size for info in current.values()) + len(data) - (
            old.st_size if old else 0) > MAX_SNAPSHOT:
        raise ValueError("Workspace size limit reached")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            if old and old.st_mode & stat.S_IXUSR:
                temp.chmod(0o700)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return {"path": name, "bytes_written": len(data)}


def apply_diff(root, scope, patch, check, timeout):
    if not patch.startswith("diff --git ") or len(patch.encode()) > 131072:
        raise ValueError("Pass a Git unified diff of at most 128 KiB")
    with tempfile.TemporaryDirectory(dir=root.parent, prefix="patch-") as directory:
        candidate = Path(directory) / "candidate"
        shutil.copytree(root, candidate)
        command = [system_tool("git"), "apply", "--whitespace=nowarn", "-"]
        rc, output, _ = sandbox(candidate, command, write=True, timeout=timeout,
                                check=check, stdin=patch.encode())
        if rc:
            raise ValueError(output.decode(errors="replace")[-2000:] or "git apply failed")
        inventory(candidate, scope, check)
        original = Path(directory) / "original"
        root.rename(original)
        try:
            candidate.rename(root)
        except BaseException:
            original.rename(root)
            raise
    return {"applied": True}


def build_diff(task_dir, scope, check, timeout):
    original, work = task_dir / "baseline", task_dir / "workspace"
    before = inventory(original, scope, check)
    after = inventory(work, scope, check)
    changed = []
    for name in sorted(before.keys() | after.keys()):
        check()
        if name not in before:
            changed.append({"path": name, "change": "added"})
        elif name not in after:
            changed.append({"path": name, "change": "deleted"})
        elif (bool(before[name].st_mode & stat.S_IXUSR) != bool(after[name].st_mode & stat.S_IXUSR)
              or (original / name).read_bytes() != (work / name).read_bytes()):
            changed.append({"path": name, "change": "modified"})
    if not changed:
        return changed, b""
    rc, patch, _ = run(
        [system_tool("git"), "-c", "core.quotePath=false", "diff", "--no-index",
         "--no-ext-diff", "--no-textconv", "--no-renames", "--binary", "--",
         "baseline", "workspace"],
        cwd=task_dir, env=GIT_ENV, check=check, timeout=timeout,
        output_limit=MAX_SNAPSHOT * 2 + 1024 * 1024, strict_output=True,
    )
    if rc != 1 or not patch.startswith(b"diff --git "):
        raise RuntimeError("Cannot produce a validated Git patch")
    return changed, patch
