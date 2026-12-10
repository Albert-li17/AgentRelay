"""Transactional, user-scoped edits for adapter configuration and skill files."""
from contextlib import ExitStack
from dataclasses import dataclass
import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from ..settings import prepare_directory


def marked(markers, body):
    begin, end = markers
    return begin.encode() + b"\n" + body.rstrip(b"\n") + b"\n" + end.encode() + b"\n"


def check_write(path):
    parent = next((p for p in path.parents if p.exists()), None)
    if parent is None or parent.resolve() != parent or path.is_symlink():
        raise ValueError(f"Refusing to modify a setup path with a symlink: {path}")
    if os.statvfs(parent).f_flag & os.ST_RDONLY or not os.access(parent, os.W_OK):
        raise OSError(errno.EROFS, "User setup directory is read-only here", str(parent))


def read_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, 0o600
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular setup file: {path}")
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def replace_file(path, data, mode):
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def backup_file(data_dir, path, original):
    backups = prepare_directory(data_dir / "backups")
    label = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S")
    with tempfile.NamedTemporaryFile(dir=backups, prefix=f"{path.name}.{label}.",
                                     delete=False) as handle:
        handle.write(original)
        handle.flush()
        os.fsync(handle.fileno())
        return Path(handle.name)


def update_file(rollback, path, original, original_mode, updated, updated_mode=None):
    if original == updated:
        return
    if read_file(path) != (original, original_mode):
        raise ValueError(f"Setup file changed during the operation: {path}")
    mode = original_mode if updated_mode is None else updated_mode
    replace_file(path, updated, mode)

    def restore():
        if read_file(path) == (updated, mode if updated is not None else 0o600):
            replace_file(path, original, original_mode)

    rollback.callback(restore)


def marked_present(data, block, markers):
    start = data.find(block)
    return (start >= 0 and (start == 0 or data[start - 1:start] == b"\n")
            and all(data.count(marker.encode()) == 1 for marker in markers))


def with_block(original, block, markers, old_block=None):
    data = original or b""
    if marked_present(data, block, markers):
        return data, b""
    if old_block and marked_present(data, old_block, markers):
        return data.replace(old_block, block, 1), b""
    if any(marker.encode() in data for marker in markers):
        raise ValueError("The managed section was edited. Its contents have been preserved.")
    if not data or data.endswith(b"\n\n"):
        separator = b""
    elif data.endswith(b"\n"):
        separator = b"\n"
    else:
        separator = b"\n\n"
    return data + separator + block, separator


def restore_text(original, record, markers):
    block = record["block"].encode()
    if marked_present(original, block, markers):
        if record.get("restore_block"):
            return original.replace(block, record["restore_block"].encode(), 1)
        addition = record["separator"].encode() + block
        if original.count(addition) != 1:
            addition = block
        before, _, after = original.partition(addition)
        if before and after and not before.endswith(b"\n") and not after.startswith(b"\n"):
            before += b"\n"
        rest = before + after
        return rest if rest or record["backup"] else None
    if any(marker.encode() in original for marker in markers):
        raise ValueError("Managed section was edited")
    return original


@dataclass(frozen=True)
class TextBlock:
    block: bytes
    markers: tuple[str, str]
    previous: bytes | None = None

    def plan(self, original, record):
        old = record["block"].encode() if record else self.previous
        updated, separator = with_block(original, self.block, self.markers, old)
        details = {"block": self.block.decode(), "separator": separator.decode()}
        if old and marked_present(original or b"", old, self.markers):
            if record:
                details["separator"] = record["separator"]
            else:
                details["restore_block"] = old.decode()
        if record and record.get("restore_block"):
            details["restore_block"] = record["restore_block"]
        return updated, details

    def restore(self, original, record):
        return restore_text(original, record, self.markers)


@dataclass(frozen=True)
class SkillFile:
    content: bytes
    known: frozenset[str] = frozenset()

    def plan(self, original, record):
        if original is not None and original != self.content:
            known = self.known | ({record["installed_sha256"]} if record else set())
            if digest(original) not in known:
                raise ValueError("A different or edited Skill file was preserved")
        return self.content, {"installed_sha256": digest(self.content)}

    def restore(self, original, record):
        saved = record["saved"]
        if digest(original) != record["installed_sha256"] and original != saved:
            raise ValueError("Skill was edited")
        return saved


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ManagedFiles:
    def __init__(self, data_dir, name, targets, context):
        self.data_dir = data_dir
        self.path = prepare_directory(data_dir / "state") / f"{name}-install.json"
        self.targets = targets
        self.previous, self.mode = read_file(self.path)
        self.state = json.loads(self.previous) if self.previous is not None else {
            **context, "files": {},
        }
        self.records = self.state["files"]
        if (any(self.state.get(key) != value for key, value in context.items())
                or not self.records.keys() <= targets.keys()):
            raise ValueError(f"This data directory tracks a different {name} configuration location")

    def write_state(self, rollback):
        if self.records:
            encoded = (json.dumps(self.state, indent=2) + "\n").encode()
        else:
            encoded = None
        if encoded != self.previous:
            check_write(self.path)
            update_file(rollback, self.path, self.previous, self.mode, encoded)

    def install(self, editors, validate=lambda: None):
        attempts, backups = [], {}
        for name, editor in editors.items():
            path = self.targets[name]
            original, mode = read_file(path)
            first = self.records.get(name)
            try:
                updated, record = editor.plan(original, first)
            except ValueError as exc:
                raise ValueError(f"{path}: {exc}") from exc
            if original != updated:
                check_write(path)
                attempts.append((name, path, original, mode, updated, record))

        for name, path, original, mode, _, record in attempts:
            backup = backup_file(self.data_dir, path, original) if original is not None else None
            if backup is not None:
                backups[name] = str(backup)
            first = self.records.get(name)
            record["backup"] = first["backup"] if first else (backup.name if backup else None)
            record["mode"] = first["mode"] if first else mode
            self.records[name] = record

        with ExitStack() as rollback:
            if attempts:
                self.write_state(rollback)
            for _, path, original, mode, updated, _ in attempts:
                update_file(rollback, path, original, mode, updated)
            validate()
            rollback.pop_all()
        return backups

    def unregister(self, editors):
        restored, preserved, backups, attempts = {}, [], {}, []
        for name, record in list(self.records.items()):
            path = self.targets[name]
            original, mode = read_file(path)
            if original is None:
                del self.records[name]
                continue
            editor = editors[name]
            try:
                updated = editor.restore(original, {**record, "saved": self.saved(record)}
                                         if isinstance(editor, SkillFile) else record)
            except ValueError:
                preserved.append(str(path))
                continue
            if original != updated:
                check_write(path)
                restored[name] = str(path)
                updated_mode = record["mode"] if isinstance(editor, SkillFile) else mode
                attempts.append((name, path, original, mode, updated, updated_mode))
            del self.records[name]

        with ExitStack() as rollback:
            for name, path, original, mode, updated, updated_mode in attempts:
                backups[name] = str(backup_file(self.data_dir, path, original))
                update_file(rollback, path, original, mode, updated, updated_mode)
            self.write_state(rollback)
            rollback.pop_all()
        return restored, preserved, backups

    def saved(self, record):
        name = record["backup"]
        if name is None:
            return None
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError("Invalid backup file name")
        return (self.data_dir / "backups" / name).read_bytes()
