"""Agent 导入包。预览和创建走相同的路径校验，不在宿主机执行包内代码。"""
import base64
import io
import json
import ntpath
import stat
import unicodedata
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

LIMIT = 20_000_000
COUNT = 1000
DEFINITIONS = {"agent.json", "soul.md", "agents.md"}
KNOWN = {"agent.json": "配置", "soul.md": "角色", "agents.md": "工作规范", "memory.md": "初始记忆",
         "mcp.json": "MCP", ".mcp.json": "MCP", "requirements.txt": "Python 依赖", "package.json": "Node.js 依赖"}


def unpack(raw: bytes, is_json: bool) -> tuple[dict, dict[str, bytes], dict]:
    payload = json.loads(raw) if is_json else {}
    if not isinstance(payload, dict):
        raise ValueError
    if is_json and "zip" not in payload:
        items = payload.get("files", [])
        if not isinstance(items, list) or len(items) > COUNT:
            raise ValueError
        entries = [(f["path"], base64.b64decode(f["data"], validate=True)) for f in items]
    else:
        if is_json:
            raw = base64.b64decode(payload["zip"], validate=True)
        if len(raw) > LIMIT:
            raise ValueError
        entries = []
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            info = archive.infolist()
            if len(info) > COUNT * 2 or sum(i.file_size for i in info) > LIMIT:
                raise ValueError
            for i in info:
                if stat.S_ISLNK(i.external_attr >> 16) or i.flag_bits & 1 or i.orig_filename != i.filename:
                    raise ValueError
                if not i.is_dir():
                    if i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise ValueError
                    entries.append((i.filename, archive.read(i)))
    if len(entries) > COUNT or sum(len(b) for _, b in entries) > LIMIT:
        raise ValueError
    paths = []
    for path, data in entries:
        parts = path.replace(chr(92), "/").split("/")
        if len(path.encode("utf8")) > 1024 or len(parts) > 64 or any(not p or ":" in p or p in (".", "..") or ntpath.isreserved(p) for p in parts):
            raise ValueError
        if parts[0] != "__MACOSX" and parts[-1] != ".DS_Store":
            paths.append((parts, data))
    root = paths[0][0][0] if paths and all(len(p) > 1 and p[0] == paths[0][0][0] for p, _ in paths) else ""
    files, recognized, excluded = {}, {}, []
    seen, dirs = set(), set()
    for parts, data in paths:
        name = "/".join(parts[1:] if root else parts)
        key = unicodedata.normalize("NFC", name).casefold()
        bits = key.split("/")
        parents = {"/".join(bits[:i]) for i in range(1, len(bits))}
        if key in seen or key in dirs or parents & seen:
            raise ValueError
        seen.add(key)
        dirs.update(parents)
        leaf = bits[-1]
        if ((set(bits) | {root.casefold()}) & {".git", ".ssh", ".aws", ".gnupg"} or leaf.startswith(".env")
                or leaf in {"id_rsa", "id_ed25519", "credentials.json", ".npmrc", ".netrc"}
                or leaf.endswith((".pem", ".key", ".p12", ".pfx"))):
            excluded.append(name)
            continue
        files[name] = data
        if key in KNOWN:
            recognized[name] = KNOWN[key]
        elif len(bits) == 3 and bits[0] == "skills" and leaf == "skill.md":
            recognized[name] = "技能"
    if not files and ("zip" in payload or "files" in payload):
        raise ValueError
    if "agent" in payload and "memory" in payload:
        memory = payload["memory"]
        if not isinstance(memory, str):
            raise ValueError
        files = {k: v for k, v in files.items() if k.lower() != "memory.md"}
        if memory and "memory.md" in dirs:
            raise ValueError
        if memory:
            files["MEMORY.md"] = memory.encode()
        if len(files) > COUNT or sum(map(len, files.values())) > LIMIT:
            raise ValueError
    if not files:
        raise ValueError
    return payload, files, {"root": root, "files": list(files), "recognized": recognized, "excluded": excluded}


def definition(files: dict[str, bytes], root: str) -> dict:
    top = {k.lower(): v for k, v in files.items() if "/" not in k}

    def read(key):
        return top.get(key, b"").decode("utf-8-sig").strip()

    meta = json.loads(read("agent.json") or "{}")
    if not isinstance(meta, dict):
        raise ValueError
    soul = read("soul.md") or meta.get("soul", "")
    desc = meta.get("description") or meta.get("purpose") or next(
        (line.strip("# ") for line in soul.splitlines() if line.strip("# ")), "")
    return {"memory": top.get("memory.md", b"").decode("utf-8-sig"),
            "name": meta.get("name", root or "新助手"), "description": desc,
            "capabilities": meta.get("capabilities", []),
            "profile": {"soul": soul, "instructions": read("agents.md"),
                        **{k: meta.get(k, "") for k in ("watches", "does", "reports")}}}


def install(home: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        path = home / name
        if not path.resolve().is_relative_to(home.resolve()):
            raise ValueError
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)



def snapshot_path(root: Path, agent_id: str) -> Path:
    return root / "agent-packages" / (agent_id + ".zip")


def save_source(path: Path, files: dict[str, bytes]) -> None:
    """仅保存导入时的附带文件，隔离运行时写回的私有内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as target:
        try:
            with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, data in files.items():
                    if name.lower() not in DEFINITIONS:
                        archive.writestr(name, data)
        except OSError:
            target.close()
            path.unlink(missing_ok=True)
            raise


def export_zip(source: Path, meta: dict, profile: dict[str, str]) -> bytes:
    files = {}
    if source.exists():
        with zipfile.ZipFile(source) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
    for key in ("watches", "does", "reports"):
        if profile.get(key):
            meta[key] = profile[key]
    files["agent.json"] = json.dumps(meta, ensure_ascii=False, indent=2).encode()
    for key, name in (("soul", "SOUL.md"), ("instructions", "AGENTS.md")):
        if profile.get(key):
            files[name] = profile[key].encode()
    if len(files) > COUNT or sum(map(len, files.values())) > LIMIT:
        raise ValueError("导出包超过导入上限")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    if buf.tell() > LIMIT:
        raise ValueError("压缩后超过导入上限")
    return buf.getvalue()

def attachments(files: dict[str, bytes]) -> dict[str, bytes]:
    return {k: v for k, v in files.items() if k.lower() not in DEFINITIONS}


def conflicts(home: Path, source: Path, files: dict[str, bytes]) -> list[str]:
    """只比较包内路径，不公开私有内容。"""
    if any(p.is_symlink() or p.is_junction() for p in (home.parent, home, source.parent, source)):
        raise ValueError
    existing = set()
    if source.exists():
        with zipfile.ZipFile(source) as archive:
            existing.update(archive.namelist())
    result = []
    for name in attachments(files):
        path = home
        for part in name.split("/"):
            path = path / part
            if path.is_symlink() or path.is_junction():
                raise ValueError
        if path.exists() or name in existing:
            result.append(name)
    return result


@contextmanager
def merge_files(home: Path, source: Path, files: dict[str, bytes], overwrite: set[str], meta: dict, profile: dict):
    """暂存附件与快照，状态保存失败时逆序还原。"""
    if set(conflicts(home, source, files)) - overwrite:
        raise ValueError
    merged = {}
    if source.exists():
        with zipfile.ZipFile(source) as archive:
            merged = {k: archive.read(k) for k in archive.namelist()}
    merged.update(files)
    with TemporaryDirectory(dir=source.parent.parent, ignore_cleanup_errors=True) as tmp:
        stage = Path(tmp)
        install(stage / "files", files)
        snapshot = stage / "source.zip"
        save_source(snapshot, merged)
        # 确保合并后仍可重新导入。
        unpack(export_zip(snapshot, meta, profile), False)
        targets = [(stage / "files" / k, home / k) for k in files]
        targets.append((snapshot, source))
        with ExitStack() as undo:
            for i, (new, dest) in enumerate(targets):
                missing = []
                parent = dest.parent
                while not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                for directory in reversed(missing):
                    directory.mkdir()
                    undo.callback(directory.rmdir)
                if dest.exists():
                    if not dest.is_file():
                        raise ValueError
                    backup = stage / str(i)
                    dest.replace(backup)
                    undo.callback(backup.replace, dest)
                new.replace(dest)
                undo.callback(dest.unlink)
            yield
            undo.pop_all()
