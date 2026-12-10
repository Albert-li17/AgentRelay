"""Whitelist-bounded snapshots and reviewable Git patches."""
from contextlib import contextmanager
import fnmatch
import hashlib
import io
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import tempfile
import time

from .isolation import GIT_ENV, run, sandbox, system_tool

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


class PatchRejected(ValueError):
    """Keep arbitrary Git stderr out of persistent diagnostics."""

    def __init__(self, detail):
        super().__init__(f"Correct the diff or use structured edits. {detail}")
        match = re.search(r"corrupt patch at line \d+|patch does not apply", detail)
        self.diagnostic = match.group() if match else "Git rejected the unified diff"


def account_home():
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        home = os.environ.get("LOCAL_WORKER_PROJECT_HOME") or os.environ.get("HOME")
    return Path(home).resolve() if home and Path(home).is_absolute() else None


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


def workspace_path(raw):
    """Normalize absolute path syntax without resolving links or traversing parents."""
    path = Path(raw)
    if path.anchor != "/" or ".." in path.parts or path == Path("/"):
        raise ValueError("Use a specific absolute directory without '..'")
    parts_for(path.relative_to("/").as_posix())
    home = account_home()
    if home in path.parents and path.relative_to(home).parts[0].startswith("."):
        raise ValueError("Private home directories are excluded")
    return path


def default_project_roots():
    temp = Path(tempfile.gettempdir()).resolve()
    return dict.fromkeys(path for path in (account_home(), temp, Path("/tmp")) if path and path != Path("/"))


def open_directory(parent_fd, parts):
    handle = os.dup(parent_fd)
    try:
        for part in parts:
            next_handle = os.open(part, DIRECTORY_FLAGS, dir_fd=handle)
            os.close(handle)
            handle = next_handle
        return handle
    except BaseException:
        os.close(handle)
        raise


def open_absolute_dir(path):
    root = os.open("/", DIRECTORY_FLAGS)
    try:
        return open_directory(root, path.parts[1:])
    finally:
        os.close(root)


def directory_identity(path):
    fd = open_absolute_dir(path)
    try:
        info = os.fstat(fd)
        return [info.st_dev, info.st_ino]
    finally:
        os.close(fd)


@contextmanager
def open_project(project, root, expected_root=None, expected_project=None):
    """Open the canonical project relative to its verified trusted root."""
    project, root = workspace_path(project), workspace_path(root)
    if root not in project.parents:
        raise ValueError("A project must be beneath a trusted root")
    root_fd = open_absolute_dir(root)
    try:
        info = os.fstat(root_fd)
        root_identity = [info.st_dev, info.st_ino]
        if expected_root is not None and root_identity != expected_root:
            raise ValueError("The trusted root changed; register it again locally")
        # Walk anchored directory FDs with O_NOFOLLOW. Every component must already
        # be a directory on the supplied path, so symlink aliases cannot canonicalize to a grant.
        fd = open_directory(root_fd, project.relative_to(root).parts)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid():
                raise ValueError("Project directory must belong to this user")
            identity = [info.st_dev, info.st_ino]
            if expected_project is not None and identity != expected_project:
                raise ValueError("The authorized directory changed; reauthorize it locally")
            yield fd, root_identity, identity
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise ValueError("Cannot verify the project mount boundary")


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


def snapshot(project, destination, scope, check, identity, trusted_root, root_identity):
    """Traverse using anchored directory FDs. Copy only scoped regular files."""
    destination.mkdir(mode=0o700)
    total_bytes = files = scanned = 0

    def copy_dir(fd, prefix, project_mount):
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
                        if mount_id(child) == project_mount:
                            copy_dir(child, name + "/", project_mount)
                    finally:
                        os.close(child)
                elif entry.is_file(follow_symlinks=False) and scope.includes(name):
                    with os.fdopen(os.open(entry.name, FILE_FLAGS, dir_fd=fd), "rb") as source:
                        info = os.fstat(source.fileno())
                        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                                or mount_id(source.fileno()) != project_mount):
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

    check()
    with open_project(project, trusted_root, root_identity, identity) as (fd, _, _):
        copy_dir(fd, "", mount_id(fd))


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


def save_text(root, scope, name, content, check, *, limit=131072):
    target = scope.path(root, name)
    data = content.encode()
    if len(data) > limit:
        raise ValueError(f"Resulting file exceeds the {limit // 1024} KiB write limit")
    current = inventory(root, scope, check)
    old = current.get(name)
    if old and target.read_bytes() == data:
        return {"path": name, "bytes_written": 0, "changed": False}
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
    return {"path": name, "bytes_written": len(data), "changed": True}


def edit_text(root, scope, path, match, text, check, *, position=None):
    if not match:
        raise ValueError("Provide non-empty exact text")
    if len(text.encode()) > 131072:
        raise ValueError("One edit is limited to 128 KiB of new text")
    target = scope.path(root, path)
    original = target.read_bytes().decode("utf-8")
    start = original.find(match)
    if start < 0:
        raise ValueError("Exact text was not found. Read the target lines or use replace_lines.")
    if original.find(match, start + 1) >= 0:
        raise ValueError("Exact text occurs more than once. Use a longer unique match.")
    end = start + len(match)
    if position == "before":
        end = start
    elif position == "after":
        start = end
    return save_text(root, scope, path, original[:start] + text + original[end:], check,
                     limit=MAX_FILE)


def source_lines(data):
    return io.StringIO(data.decode("utf-8"), newline="").readlines()


def source_revision(data):
    return hashlib.sha256(data).hexdigest()


def edit_lines(root, scope, path, start, end, revision, text, check):
    """Replace an exact interval in the file revision the model inspected."""
    data = scope.path(root, path).read_bytes()
    if source_revision(data) != revision:
        raise ValueError("File revision has changed. Read the target lines again.")
    lines = source_lines(data)
    if not 1 <= start <= end <= len(lines):
        raise ValueError("Line range must be within the file and use inclusive one-based lines")
    if len(text.encode()) > 131072:
        raise ValueError("One edit is limited to 128 KiB of new text")
    return save_text(root, scope, path, "".join(lines[:start - 1]) + text + "".join(lines[end:]),
                     check, limit=MAX_FILE)


def apply_diff(root, scope, patch, check, timeout, *, validate_candidate=None):
    payload = patch.encode()
    if not payload.endswith(b"\n"):
        payload += b"\n"
    if len(payload) > 128 * 1024:
        raise ValueError("Patch exceeds 128 KiB. Split it into smaller diffs.")
    headers = payload.split(b"\n", 2)
    plain_diff = headers[0].startswith(b"--- ") and headers[1].startswith(b"+++ ")
    if not payload.startswith(b"diff --git ") and not plain_diff:
        raise ValueError(
            "Expected a unified diff starting with 'diff --git' or '---' and '+++' "
            "file headers. Pass the raw diff or use write_file for one authorized file."
        )
    with tempfile.TemporaryDirectory(dir=root.parent, prefix="patch-") as directory:
        candidate = Path(directory) / "candidate"
        shutil.copytree(root, candidate)
        command = [system_tool("git"), "apply", "--whitespace=nowarn"]
        started = time.monotonic()
        rc, output, _ = sandbox(candidate, [*command, "-"], write=True, timeout=timeout,
                                check=check, stdin=payload)
        remaining = timeout - (time.monotonic() - started)
        if rc and b"corrupt patch at line " in output and remaining > 0:
            # Recount can misread file headers in a plain multi-file diff.
            rc, output, _ = sandbox(candidate, [*command, "--recount", "-"], write=True,
                                    timeout=remaining, check=check, stdin=payload)
        if rc:
            detail = output.decode(errors="replace").strip()[-2000:] or "git apply failed"
            raise PatchRejected(detail)
        inventory(candidate, scope, check)
        if validate_candidate is not None:
            validate_candidate(candidate)
        original = Path(directory) / "original"
        root.rename(original)
        try:
            candidate.rename(root)
        except BaseException:
            original.rename(root)
            raise
    return {"applied": True}


def changed_files(original, work, scope, check):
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
    return changed


def build_diff(task_dir, scope, check, timeout):
    changed = changed_files(task_dir / "baseline", task_dir / "workspace", scope, check)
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
