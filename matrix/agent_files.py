"""Agent 文件的只读预览。私有目录、运行产物和导入时的资料分别读取。"""
import ntpath
import os
import stat
import zipfile
from pathlib import Path

from . import workdir

MAX_TEXT = 256 * 1024
MAX_ENTRIES = 3000
OUTPUT_EXCLUDED = {s.casefold() for s in workdir.TOP_SKIP | workdir.RUNTIME_FILES}


def allowed(name: str, output: bool = False) -> bool:
    if not workdir.safe_rel(name) or "\\" in name or len(name) > 4096:
        return False
    if any(0xD800 <= ord(c) <= 0xDFFF for c in name):
        return False
    parts = name.casefold().split("/")
    if len(parts) > 64 or any(not p or p in (".", "..") or ntpath.isreserved(p) for p in parts):
        return False
    if parts[0] in {".dsh-authority.yml", "dsh-events.jsonl"}:
        return False
    for key in parts:
        if (key in {".git", ".ssh", ".aws", ".gnupg", ".dsh", "id_rsa", "id_ed25519", "credentials.json",
                    ".npmrc", ".netrc", "vault.key"} or key.startswith(".env")
                or key.endswith((".pem", ".key", ".p12", ".pfx"))):
            return False
    return not output or (parts[0] not in OUTPUT_EXCLUDED
                          and not set(parts) & workdir.ANY_SKIP)


def preview(data: bytes) -> dict:
    if len(data) > MAX_TEXT:
        return {"reason": "large"}
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {"reason": "binary"}
    if any(ord(c) < 32 and c not in "\n\t\r" for c in text):
        return {"reason": "binary"}
    return {"text": text}


def regular(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not path.is_junction()


def checked(root: Path, file: Path) -> Path:
    """每层拒绝链接和 Windows 目录联接，不能通过链接访问另一个 Agent。"""
    at = root
    for part in file.relative_to(root).parts:
        at /= part
        if part == ".." or at.is_symlink() or at.is_junction():
            raise ValueError
    if not at.resolve().is_relative_to(root.resolve()):
        raise ValueError
    return at


def read_text(root: Path, file: Path) -> dict:
    file = checked(root, file)
    if not regular(file):
        raise ValueError
    before = file.lstat()
    if before.st_size > MAX_TEXT:
        return {"reason": "large"}
    with file.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or opened.st_nlink != 1:
            raise ValueError
        checked(root, file)
        return preview(stream.read(MAX_TEXT + 1))


def directory(root: Path, folder: Path, name: str, output: bool = False) -> dict:
    checked(root, folder)
    if name:
        if not allowed(name, output):
            raise ValueError
        return read_text(root, folder / name)
    entries = []
    if not folder.exists():
        return {"entries": []}

    def visit(parent: Path) -> bool:
        with os.scandir(checked(root, parent)) as items:
            for item in items:
                if len(entries) >= MAX_ENTRIES:
                    return False
                file = Path(item.path)
                rel = file.relative_to(folder).as_posix()
                if not allowed(rel, output) or item.is_symlink() or file.is_junction():
                    continue
                if item.is_dir(follow_symlinks=False):
                    entries.append({"path": rel, "directory": True})
                    if not visit(file):
                        return False
                elif regular(file):
                    entries.append({"path": rel, "size": item.stat(follow_symlinks=False).st_size})
        return True

    complete = visit(folder)
    return {"entries": entries, "truncated": not complete}


def imported(root: Path, archive: Path, name: str) -> dict:
    checked(root, archive)
    if not archive.exists() and not name:
        return {"entries": []}
    if not regular(archive):
        raise ValueError
    with zipfile.ZipFile(archive) as package:
        if not name:
            return {"entries": [{"path": i.filename, "size": i.file_size} for i in package.infolist()
                                if not i.is_dir() and allowed(i.filename)]}
        if not allowed(name):
            raise ValueError
        if package.getinfo(name).file_size > MAX_TEXT:
            return {"reason": "large"}
        with package.open(name) as stream:
            return preview(stream.read(MAX_TEXT + 1))
