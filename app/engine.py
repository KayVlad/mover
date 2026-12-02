"""Conservative branch-to-branch moves. Never operate through mergerfs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import stat

COPY_CHUNK = 4 * 1024 * 1024

_IOPRIO_SYSCALL = {
    'x86_64': 251,
    'aarch64': 30,
    'arm64': 30,
    'i386': 289,
    'i686': 289,
    'armv7l': 314,
}


def _advise(fd, advice):
    fn = getattr(os, 'posix_fadvise', None)
    if fn is None or advice is None:
        return
    try:
        fn(fd, 0, 0, advice)
    except OSError:
        pass


def apply_low_io_priority(enabled=True):
    """Best-effort Linux ionice (best-effort lowest priority) for worker I/O."""
    if os.name != 'posix' or platform.system() != 'Linux':
        return False
    syscall_nr = _IOPRIO_SYSCALL.get(platform.machine())
    if syscall_nr is None:
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        # IOPRIO_WHO_PROCESS=1, IOPRIO_CLASS_BE=2; level 7 = lowest, 4 = normal
        ioprio = (2 << 13) | (7 if enabled else 4)
        return libc.syscall(syscall_nr, 1, 0, ioprio) == 0
    except OSError:
        return False


def valid_category(name):
    return (isinstance(name, str) and bool(name) and not name.startswith('.')
            and '/' not in name and '\\' not in name and '\x00' not in name)


class MoveError(Exception):
    pass


def digest(path, cancelled=lambda: False):
    h = hashlib.sha256()
    with ExitStack() as stack:
        fd = path
        if not isinstance(path, int):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MoveError('Cannot hash an unsafe file')
        _advise(fd, getattr(os, 'POSIX_FADV_SEQUENTIAL', None))
        offset = 0
        while True:
            if cancelled():
                raise MoveError('Cancelled; remaining source data kept')
            block = os.pread(fd, COPY_CHUNK, offset)
            if not block:
                break
            h.update(block)
            offset += len(block)
    return h.hexdigest()

def stat_signature(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_mode)

def signature(path):
    return stat_signature(path.lstat())

def copy_metadata(source_fd, destination_fd, preserve_owner=False):
    """Operate only on pinned objects, including their extended attributes."""
    info = os.fstat(source_fd)
    if preserve_owner:
        os.fchown(destination_fd, info.st_uid, info.st_gid)
    try:
        attributes = os.listxattr(source_fd)
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        attributes = []
    for name in attributes:
        os.setxattr(destination_fd, name, os.getxattr(source_fd, name))
    os.fchmod(destination_fd, stat.S_IMODE(info.st_mode))
    os.utime(destination_fd, ns=(info.st_atime_ns, info.st_mtime_ns))

def safe_path(root, category, name=None):
    if not valid_category(category):
        raise MoveError('Invalid category name')
    if name is not None and (not isinstance(name, str) or not name or name in ('.', '..') or '/' in name or '\\' in name or '\x00' in name):
        raise MoveError('Invalid folder name')
    root = Path(root)
    result = root / category
    if name is not None:
        result /= name
    cur = root
    if cur.is_symlink() or not cur.is_dir():
        raise MoveError('Drive root is missing or a symlink')
    device = root.stat().st_dev
    for part in result.relative_to(root).parts:
        cur /= part
        if cur.is_symlink():
            raise MoveError(f'Symlink path refused: {cur}')
        if cur.exists() and not cur.is_dir():
            raise MoveError(f'Expected directory: {cur}')
        if cur.exists() and cur.stat().st_dev != device:
            raise MoveError(f'Nested filesystem refused: {cur}')
    return result

def snapshot(folder):
    """Fail closed on scan errors, symlinks, special files, nested filesystems."""
    files, dirs = {}, {}
    device = folder.stat().st_dev
    def scan(path):
        dirs[str(path.relative_to(folder))] = signature(path)
        with os.scandir(path) as entries:
            for entry in entries:
                p = Path(entry.path)
                s = p.lstat()
                if s.st_dev != device:
                    raise MoveError('Nested filesystem refused')
                if stat.S_ISLNK(s.st_mode):
                    raise MoveError(f'Symlink refused: {p}')
                if stat.S_ISDIR(s.st_mode):
                    scan(p)
                elif stat.S_ISREG(s.st_mode):
                    if s.st_nlink != 1:
                        raise MoveError(f'Hard-linked source file refused: {p}')
                    files[str(p.relative_to(folder))] = signature(p)
                else:
                    raise MoveError(f'Special file refused: {p}')
    if folder.is_symlink() or not folder.is_dir():
        raise MoveError('Source folder missing or unsafe')
    scan(folder)
    return files, dirs

def locked(folder, category_root):
    return os.path.lexists(folder / '.mvlock') or os.path.lexists(category_root / '.mvlock')

class Engine:
    def __init__(self, roots, require_mounts=True, margin=5 * 1024**3, location_roles=None, volume_ids=None, wake_concurrency=1):
        self.roots = {k: Path(v).absolute() for k, v in roots.items()}
        self.require_mounts = require_mounts
        self.location_roles = dict(location_roles or {})
        self.margin = margin
        self.wake_concurrency = wake_concurrency if type(wake_concurrency) is int and 1 <= wake_concurrency <= 32 else 1
        self.identities = {}
        self.volume_ids = dict(volume_ids or {})
        if self.volume_ids and (set(self.volume_ids) != set(self.roots) or any(
                not isinstance(value, str) or not value.isascii() or not value.strip()
                or len(value) > 128 or any(c.isspace() for c in value)
                for value in self.volume_ids.values())):
            raise MoveError('Volume IDs must identify every configured location')
        self.check_drives(initial=True)

    def _wake_one(self, name, progress=None, cancelled=lambda: False):
        if cancelled():
            raise MoveError('Cancelled; remaining source data kept')
        root = self.roots[name]
        if progress is not None:
            progress(phase='waking', current=name, completed_bytes=0, total_bytes=0)
        if root.resolve() != root or root.is_symlink() or not root.is_dir():
            raise MoveError(f'{name}: drive unavailable')
        if self.require_mounts and not os.path.ismount(root):
            raise MoveError(f'{name}: drive is not mounted')
        ident = (root.stat().st_dev, root.stat().st_ino)
        if name in self.identities and self.identities[name] != ident:
            raise MoveError(f'{name}: drive identity changed; restart after checking mounts')
        with ExitStack() as stack:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, root_fd)
            if name in self.identities and stat_signature(os.fstat(root_fd))[:2] != self.identities[name]:
                raise MoveError(f'{name}: drive identity changed; restart after checking mounts')
            os.fstatvfs(root_fd)
            # Perform a gentle, non-destructive read to ensure a spun-down HDD
            # finishes spinning up before the next drive is woken.
            try:
                fd = os.open('.mover-volume-id', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise MoveError(f'{name}: unsafe volume ID marker') from exc
                if exc.errno != errno.ENOENT:
                    raise
                with os.scandir(root) as entries:
                    next(iter(entries), None)
            else:
                stack.callback(os.close, fd)
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    _advise(fd, getattr(os, 'POSIX_FADV_DONTNEED', None))
                    os.pread(fd, 257, 0)

    def wake_drives(self, drives=None, progress=None, cancelled=lambda: False):
        """Wake configured drives in bounded concurrency to avoid PSU spin-up spikes."""
        ordered = []
        for name in (self.roots if drives is None else drives):
            if name in self.roots and name not in ordered:
                ordered.append(name)
        if not ordered:
            return
        limit = max(1, int(self.wake_concurrency or 1))
        if limit == 1 or len(ordered) == 1:
            for name in ordered:
                self._wake_one(name, progress=progress, cancelled=cancelled)
            return
        with ThreadPoolExecutor(max_workers=min(limit, len(ordered))) as pool:
            futures = [pool.submit(self._wake_one, name, progress, cancelled) for name in ordered]
            for fut in futures:
                fut.result()

    def check_drives(self, initial=False, verify_volume=False):
        resolved = []
        for name, root in self.roots.items():
            if root.resolve() != root or root.is_symlink() or not root.is_dir():
                raise MoveError(f'{name}: drive unavailable')
            if self.require_mounts and not os.path.ismount(root):
                raise MoveError(f'{name}: drive is not mounted')
            if self.require_mounts and name not in self.volume_ids:
                raise MoveError(f'{name}: configure MOVER_VOLUME_IDS and a .mover-volume-id on the verified physical volume')
            ident = (root.stat().st_dev, root.stat().st_ino)
            if not initial and self.identities[name] != ident:
                raise MoveError(f'{name}: drive identity changed; restart after checking mounts')
            if (initial or verify_volume) and name in self.volume_ids:
                with ExitStack() as stack:
                    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    stack.callback(os.close, root_fd)
                    if stat_signature(os.fstat(root_fd))[:2] != ident:
                        raise MoveError(f'{name}: drive changed while checking its volume ID')
                    try:
                        fd = os.open('.mover-volume-id', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
                    except OSError as exc:
                        raise MoveError(f'{name}: cannot read .mover-volume-id; verify the physical mount') from exc
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 256:
                        raise MoveError(f'{name}: unsafe volume ID marker')
                    if os.read(fd, 257).strip() != self.volume_ids[name].encode('ascii'):
                        raise MoveError(f'{name}: volume ID mismatch; verify the physical mount')
            if initial:
                self.identities[name] = ident
            resolved.append(root.resolve())
        for i, root in enumerate(resolved):
            for other in resolved[i+1:]:
                if root == other or root in other.parents or other in root.parents:
                    raise MoveError('Drive roots must be separate, non-overlapping directories')

    def folder(self, drive, category, name=None):
        if drive not in self.roots:
            raise MoveError('Unknown drive')
        return safe_path(self.roots[drive], category, name)

    @contextmanager
    def open_directory(self, drive, path, expected=None):
        """Walk from the validated root without following any symlink component."""
        with ExitStack() as stack:
            root = self.roots[drive]
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            if stat_signature(os.fstat(fd))[:2] != self.identities[drive]:
                raise MoveError('Drive identity changed while opening a directory')
            for part in path.relative_to(root).parts:
                try:
                    fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise MoveError('Unsafe or replaced directory in move path') from exc
                    raise
                stack.callback(os.close, fd)
                if os.fstat(fd).st_dev != self.identities[drive][0]:
                    raise MoveError('Nested filesystem refused')
            if expected is not None and stat_signature(os.fstat(fd))[:2] != expected[:2]:
                raise MoveError('Directory identity changed')
            yield fd

    def categories(self):
        self.check_drives(verify_volume=True)
        names = set()
        for root in self.roots.values():
            with os.scandir(root) as entries:
                for entry in entries:
                    if valid_category(entry.name) and entry.is_dir(follow_symlinks=False):
                        names.add(entry.name)
        return sorted(names)

    def inventory(self, categories=None):
        import time
        self.check_drives(verify_volume=True)
        rows = []
        categories = self.categories() if categories is None else categories
        for drive in self.roots:
            for cat in categories:
                base = self.folder(drive, cat)
                if not base.exists():
                    continue
                for child in sorted(base.iterdir()):
                    if not child.is_dir() and not child.is_symlink():
                        continue
                    row = dict(drive=drive, category=cat, name=child.name, locked=locked(child, base),
                               folder_locked=os.path.lexists(child / '.mvlock'),
                               parent_locked=os.path.lexists(base / '.mvlock'))
                    try:
                        files, dirs = snapshot(child)
                        newest = max(s[3] for s in files.values()) if files else None
                        row.update(size=sum(s[2] for s in files.values()), files=len(files),
                                   age=int((time.time_ns()-newest) / (86400*10**9)) if newest is not None else None,
                                   newest_mtime_ns=newest,
                                   error=None)
                    except (OSError, MoveError) as e:
                        row.update(size=None, files=None, age=None, newest_mtime_ns=None, error=str(e))
                    rows.append(row)
        return rows

    def plan(self, request, reserved_bytes=None):
        self.check_drives(verify_volume=True)
        reserved = reserved_bytes or {}
        source = self.folder(request['source'], request['category'], request['name'])
        source_base = self.folder(request['source'], request['category'])
        if locked(source, source_base) and not request.get('override_lock', False):
            raise MoveError('Folder is locked; explicit manual override required')
        files, dirs = snapshot(source)
        category = request.get('destination_category', request['category'])
        target = request.get('target')
        if not isinstance(target, str) or not target or target not in (*self.roots, 'auto'):
            raise MoveError('Choose a destination location or cold-storage policy')
        size = sum(s[2] for s in files.values())
        margin_gb=request.get('margin_gb', self.margin//1024**3)
        if type(margin_gb) is not int or not 0<=margin_gb<=100000:raise MoveError('Invalid free-space margin')
        margin=margin_gb*1024**3
        def free_space(name):
            return shutil.disk_usage(self.roots[name]).free - reserved.get(name, 0)
        if target == 'auto':
            candidates = [name for name in self.roots if name != request['source'] and self.location_roles.get(name) == 'cold']
            if not candidates:
                raise MoveError('No other locations are assigned as cold storage')
            candidates.sort(key=lambda name: free_space(name), reverse=True)
            target = next((name for name in candidates if free_space(name) >= size + margin), None)
            if target is None:
                raise MoveError('No cold storage location has enough free space including margin')
        dest = self.folder(target, category, request['name'])
        if source == dest:
            raise MoveError('Source and destination are the same')
        if free_space(target) < size + margin:
            raise MoveError('Insufficient destination free space including margin')
        # Inspect whole destination: do not follow unsafe pre-existing paths.
        conflicts, other_branches = [], []
        # Mergerfs can hide duplicate file paths on a third branch. Check every
        # physical branch of the destination category, not just the target.
        for drive in self.roots:
            branch = self.folder(drive, category, request['name'])
            if branch == source or not branch.exists():
                continue
            branch_files, branch_dirs = snapshot(branch)
            other_branches.append(dict(drive=drive, category=category, files=len(branch_files)))
            for rel in dirs:
                if rel in branch_files:
                    conflicts.append(f'{drive}/{rel}')
            for rel in files:
                if rel in branch_files or rel in branch_dirs:
                    conflicts.append(f'{drive}/{rel}')
        source_branches = []
        if category != request['category']:
            for drive in self.roots:
                branch = self.folder(drive, request['category'], request['name'])
                if branch != source and branch.exists():
                    branch_files, _ = snapshot(branch)
                    source_branches.append(dict(drive=drive, category=request['category'], files=len(branch_files)))
        if conflicts:
            raise MoveError('Existing destination file or file/directory collision: ' + ', '.join(conflicts[:8]))
        # Review must not accept a source that changed during preflight.
        if snapshot(source) != (files, dirs):
            raise MoveError('Source changed during review')
        return dict(source=request['source'], category=request['category'], name=request['name'],
                    target=target, destination_category=category,margin_gb=margin_gb, override_lock=bool(request.get('override_lock', False)),
                    size=size, files=len(files), merge=dest.exists(), other_branches=other_branches, source_branches=source_branches,
                    destination=str(dest), creates_category=not dest.parent.exists(), _snapshot=(files, dirs))

    def check_other_branches(self, plan, files, dirs):
        """Catch collisions created on other physical branches during copying."""
        self.check_drives()
        source = self.folder(plan['source'], plan['category'], plan['name'])
        for drive in self.roots:
            if drive == plan['target']:
                continue
            branch = self.folder(drive, plan['destination_category'], plan['name'])
            if branch == source or not branch.exists():
                continue
            branch_files, branch_dirs = snapshot(branch)
            collisions = (set(files) & (set(branch_files) | set(branch_dirs))) | (set(dirs) & set(branch_files))
            if collisions:
                raise MoveError('Other branch collision appeared during move: ' + drive + '/' + sorted(collisions)[0])

    @contextmanager
    def branch_locks(self):
        self.check_drives()
        with ExitStack() as stack:
            for drive in sorted(self.roots):
                media = self.roots[drive]
                media.mkdir(parents=True, exist_ok=True)
                fd = os.open(media / '.mover-app.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                stack.callback(os.close, fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise MoveError('Unsafe drive lock file')
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise MoveError('Another mover instance holds a drive lock')
            yield

    def move(self, request, progress=lambda **kw: None, cancelled=lambda: False):
        if cancelled():
            raise MoveError('Cancelled; remaining source data kept')
        ordered = []
        for candidate in (request.get('source'), request.get('target'), *sorted(self.roots)):
            if candidate in self.roots and candidate not in ordered:
                ordered.append(candidate)
        self.wake_drives(ordered, progress=progress, cancelled=cancelled)
        self.plan(request)
        with self.branch_locks():
            return self._move(request, progress, cancelled)

    def _move(self, request, progress=lambda **kw: None, cancelled=lambda: False):
        plan = self.plan(request)
        if request.get('reviewed_snapshot') is not None and json.dumps(plan['_snapshot'], sort_keys=True) != json.dumps(request['reviewed_snapshot'], sort_keys=True):
            raise MoveError('Source changed since review; review again')
        source = self.folder(plan['source'], plan['category'], plan['name'])
        dest = self.folder(plan['target'], plan['destination_category'], plan['name'])
        files, dirs = plan['_snapshot']
        total = plan['size']
        copied = 0
        hashes = {}
        def guard(rel=None, allow_missing=False):
            if cancelled():
                raise MoveError('Cancelled; remaining source data kept')
            self.check_drives()
            self.folder(plan['source'], plan['category'], plan['name'])
            self.folder(plan['target'], plan['destination_category'], plan['name'])
            if signature(source)[:2] != dirs['.'][:2]:
                raise MoveError('Source directory identity changed')
            if rel is not None:
                for base in (source, dest):
                    cur = base
                    device = base.stat().st_dev
                    for part in Path(rel).parts[:-1]:
                        cur /= part
                        if allow_missing and base == dest and not os.path.lexists(cur):
                            continue
                        st = cur.lstat()
                        if not stat.S_ISDIR(st.st_mode) or st.st_dev != device:
                            raise MoveError('Unsafe or replaced directory in move path')
            if locked(source, source.parent) and not plan['override_lock']:
                raise MoveError('Source was locked during move')
        guard()
        created_dirs = [dest] if not dest.exists() else []
        dest.mkdir(parents=True, exist_ok=True)
        destination_dirs = {'.': signature(dest)}
        for rel in sorted(dirs, key=lambda r: len(Path(r).parts)):
            guard(rel + '/__entry', allow_missing=True)
            directory = dest / rel
            if not directory.exists():
                created_dirs.append(directory)
            directory.mkdir(parents=True, exist_ok=True)
            destination_dirs[rel] = signature(directory)
        for rel, expected in files.items():
            guard(rel)
            src, dst = source / rel, dest / rel
            if signature(src) != expected:
                raise MoveError(f'Source changed: {rel}')
            if os.path.lexists(dst):
                raise MoveError(f'Destination file appeared during move: {rel}')
            progress(phase='copying', current=rel, completed_bytes=copied, total_bytes=total)
            guard(rel)
            parent = str(Path(rel).parent)
            with self.open_directory(plan['source'], src.parent, dirs[parent]) as source_parent, \
                    self.open_directory(plan['target'], dst.parent, destination_dirs[parent]) as destination_parent:
                tmp = '.mover-' + secrets.token_hex(16)
                fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=destination_parent)
                tmp_ino = os.fstat(fd).st_ino
                try:
                    with os.fdopen(fd, 'wb') as out, ExitStack() as handles:
                        input_fd = os.open(src.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_parent)
                        handles.callback(os.close, input_fd)
                        if stat_signature(os.fstat(input_fd)) != expected:
                            raise MoveError(f'Source changed: {rel}')
                        _advise(input_fd, getattr(os, 'POSIX_FADV_SEQUENTIAL', None))
                        hasher = hashlib.sha256()
                        offset = 0
                        while True:
                            guard(rel)
                            block = os.pread(input_fd, COPY_CHUNK, offset)
                            if not block:
                                break
                            hasher.update(block)
                            out.write(block)
                            offset += len(block)
                            progress(phase='copying', current=rel, completed_bytes=copied+offset, total_bytes=total)
                        expected_hash = hasher.hexdigest()
                        hashes[rel] = expected_hash
                        out.flush()
                        copy_metadata(input_fd, out.fileno())
                        os.fsync(out.fileno())
                        if (stat_signature(os.fstat(input_fd)) != expected
                                or signature(src) != expected or digest(out.fileno(), cancelled) != expected_hash):
                            raise MoveError(f'Copy verification failed: {rel}')
                        try:
                            cur_tmp = os.stat(tmp, dir_fd=destination_parent, follow_symlinks=False)
                        except FileNotFoundError:
                            raise MoveError('Temporary destination file was replaced')
                        if cur_tmp.st_ino != tmp_ino:
                            raise MoveError('Temporary destination file was replaced')
                        # Both entries are relative to the same pinned directory.
                        os.link(tmp, dst.name, src_dir_fd=destination_parent, dst_dir_fd=destination_parent, follow_symlinks=False)
                        os.fsync(destination_parent)
                finally:
                    try:
                        if os.stat(tmp, dir_fd=destination_parent, follow_symlinks=False).st_ino == tmp_ino:
                            os.unlink(tmp, dir_fd=destination_parent)
                    except FileNotFoundError:
                        pass
            copied += expected[2]
            progress(phase='file_copied',current=rel,completed_bytes=copied,total_bytes=total)
        # Never apply metadata through pathnames that could have become links.
        for directory in reversed(created_dirs):
            rel = str(directory.relative_to(dest))
            guard(rel + '/__entry')
            with self.open_directory(plan['source'], source / rel, dirs[rel]) as source_fd, \
                    self.open_directory(plan['target'], directory, destination_dirs[rel]) as destination_fd:
                copy_metadata(source_fd, destination_fd, preserve_owner=True)
                os.fsync(destination_fd)
        # Persist all directory entries, including empty directories, before
        # permitting any source cleanup.
        for rel in sorted(dirs, key=lambda r: len(Path(r).parts), reverse=True):
            guard(rel + '/__entry')
            dfd = os.open(dest / rel, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        for ancestor in (dest.parent, self.roots[plan['target']]):
            dfd = os.open(ancestor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        guard()
        progress(phase='verifying', completed_bytes=copied, total_bytes=total)
        if snapshot(source) != (files, dirs):
            raise MoveError('Source tree changed; source kept')
        self.check_other_branches(plan, files, dirs)
        for rel, expected in files.items():
            guard(rel)
            dst = dest / rel
            try:
                dst_info = dst.lstat()
            except OSError as exc:
                raise MoveError(f'Final verification failed: {rel}') from exc
            if (not stat.S_ISREG(dst_info.st_mode) or dst_info.st_nlink != 1
                    or dst_info.st_size != expected[2] or signature(source / rel) != expected):
                raise MoveError(f'Final verification failed: {rel}')
            progress(phase='file_verified',current=rel,completed_bytes=copied,total_bytes=total)
        # Never recursively delete. Late additions survive, and failed unlinks
        # are reported. External writers must be paused for guaranteed safety.
        progress(phase='cleaning', completed_bytes=copied, total_bytes=total)
        self.check_other_branches(plan, files, dirs)
        for rel, expected in files.items():
            guard(rel)
            parent = Path(rel).parent
            name = Path(rel).name
            with self.open_directory(plan['source'], source / parent, dirs[str(parent)]) as source_parent, \
                    self.open_directory(plan['target'], dest / parent, destination_dirs[str(parent)]) as destination_parent, \
                    ExitStack() as handles:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                source_fd = os.open(name, flags, dir_fd=source_parent)
                handles.callback(os.close, source_fd)
                destination_fd = os.open(name, flags, dir_fd=destination_parent)
                handles.callback(os.close, destination_fd)
                source_info, destination_info = os.fstat(source_fd), os.fstat(destination_fd)
                destination_signature = stat_signature(destination_info)
                if (stat_signature(source_info) != expected or source_info.st_nlink != 1
                        or not stat.S_ISREG(destination_info.st_mode) or destination_info.st_nlink != 1
                        or digest(source_fd, cancelled) != hashes[rel]
                        or digest(destination_fd, cancelled) != hashes[rel]):
                    raise MoveError(f'File changed before cleanup verification: {rel}')
                # Hashes can take minutes. Revalidate both open files and their
                # directory entries after all I/O, immediately before unlink.
                guard(rel)
                if (stat_signature(os.fstat(source_fd)) != expected
                        or stat_signature(os.fstat(destination_fd)) != destination_signature
                        or stat_signature(os.stat(name, dir_fd=source_parent, follow_symlinks=False)) != expected
                        or stat_signature(os.stat(name, dir_fd=destination_parent, follow_symlinks=False)) != destination_signature):
                    raise MoveError(f'File changed before cleanup: {rel}')
                if cancelled():
                    raise MoveError('Cancelled; remaining source data kept')
                os.unlink(name, dir_fd=source_parent)
            progress(phase='source_removed',current=rel,completed_bytes=copied,total_bytes=total)
        for rel in sorted(dirs, key=lambda r: len(Path(r).parts), reverse=True):
            guard(rel + '/__entry')
            target_dir = source / rel
            parent_dir = target_dir.parent
            expected_parent = dirs[str(Path(rel).parent)] if rel != '.' else None
            try:
                with self.open_directory(plan['source'], parent_dir, expected_parent) as parent_fd:
                    os.rmdir(target_dir.name, dir_fd=parent_fd)
                progress(phase='directory_removed',current=rel,completed_bytes=copied,total_bytes=total)
            except OSError as e:
                raise MoveError(f'Source cleanup incomplete; remaining entries kept: {e}') from e
        progress(phase='completed', completed_bytes=copied, total_bytes=total)
        return {k:v for k,v in plan.items() if not k.startswith('_')}
