"""Agent 导入包。预览和创建走相同的路径校验，不在宿主机执行包内代码。"""
import base64
import io
import json
import ntpath
import shutil
import stat
import unicodedata
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from . import agent_files as browser

LIMIT = 20_000_000
COUNT = 1000
DEFINITIONS = {"agent.json", "soul.md", "agents.md"}
KNOWN = {"agent.json": "配置", "soul.md": "角色", "agents.md": "工作规范", "memory.md": "初始记忆",
         "mcp.json": "MCP", ".mcp.json": "MCP", "requirements.txt": "Python 依赖", "package.json": "Node.js 依赖"}


class AmbiguousRoot(ValueError):
    """有多个独立定义目录，需用户选择其中之一。"""


def content_root(paths: list[tuple[list[str], bytes]], folder: str | None, legacy: bool) -> list[str]:
    """只沿所有文件共有的目录链查找定义。不得把单独的 skills/ 当作包装层。"""
    if not paths:
        return []
    common = paths[0][0][:-1]
    for parts, _ in paths:
        while common and parts[:len(common)] != common:
            common.pop()
    if folder is not None and (not common or common[0] != folder):
        raise ValueError
    start = int(folder is not None)
    candidates = set()
    for parts, _ in paths:
        if parts[-1].casefold() not in DEFINITIONS:
            continue
        parents = parts[start:-1]
        if any(p.casefold() in {"skills", ".git", ".ssh", ".aws", ".gnupg"} for p in parents):
            continue
        if len(parts) - 1 == len(common):
            return common
        candidates.add(tuple(parents))
    # 定义下方的同名文档属于内部资料，不构成另一个候选根。
    roots = [p for p in candidates if not any(p[:i] in candidates for i in range(len(p)))]
    if len(roots) > 1:
        raise AmbiguousRoot
    # 旧版 files 请求没有浏览器选择目录字段。保留其单层目录约定。
    if legacy and common and common[0].casefold() != "skills":
        return common[:1]
    return common[:start]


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
    folder = payload.get("folderRoot")
    if folder is not None and ("zip" in payload or not isinstance(folder, str) or not folder):
        raise ValueError
    prefix = content_root(paths, folder, "files" in payload and "zip" not in payload and folder is None)
    root = prefix[-1] if prefix else ""
    files, recognized, excluded = {}, {}, []
    seen, dirs = set(), set()
    for parts, data in paths:
        name = "/".join(parts[len(prefix):])
        key = unicodedata.normalize("NFC", name).casefold()
        bits = key.split("/")
        parents = {"/".join(bits[:i]) for i in range(1, len(bits))}
        if key in seen or key in dirs or parents & seen:
            raise ValueError
        seen.add(key)
        dirs.update(parents)
        leaf = bits[-1]
        if ((set(bits) | {p.casefold() for p in prefix}) & {".git", ".ssh", ".aws", ".gnupg"} or leaf.startswith(".env")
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
        return top.get(key, b"").decode("utf-8-sig")

    meta = json.loads(read("agent.json").strip() or "{}")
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


RULES = {"soul": "SOUL.md", "instructions": "AGENTS.md"}


def rule_files(profile: dict, keys=None) -> dict[str, bytes]:
    return {name: profile.get(key, "").encode() for key, name in RULES.items()
            if (key in keys if keys is not None else profile.get(key))}


def target(home: Path, name: str) -> Path:
    if not browser.allowed(name):
        raise ValueError
    path = browser.checked(home.parent.parent, home / name)
    if path.exists() and not browser.regular(path):
        raise ValueError
    return path


def current(home: Path, paths: list[str]) -> dict[str, bytes]:
    files = {}
    remaining = LIMIT
    for name in paths:
        file = target(home, name)
        if file.exists():
            data = browser.read_bytes(home.parent.parent, file, remaining)
            if data is None:
                raise ValueError
            files[name] = data
            remaining -= len(data)
    return files


def export_zip(files: dict[str, bytes], meta: dict, profile: dict[str, str]) -> bytes:
    files = dict(files)
    for key in ("watches", "does", "reports"):
        if profile.get(key):
            meta[key] = profile[key]
    files["agent.json"] = json.dumps(meta, ensure_ascii=False, indent=2).encode()
    files.update(rule_files(profile))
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


def conflicts(home: Path, files: dict[str, bytes]) -> list[str]:
    return [name for name in attachments(files) if target(home, name).exists()]


@contextmanager
def merge_files(home: Path, files: dict[str, bytes]):
    """只替换提交的文件，保存失败时逆序还原。"""
    if not files:
        yield
        return
    with TemporaryDirectory(dir=home.parent.parent, ignore_cleanup_errors=True) as tmp:
        stage = Path(tmp)
        targets = [(stage / "files" / k, target(home, k)) for k in files]
        install(stage / "files", files)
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


def migrate(root: Path, agent) -> bool:
    """旧规则以卡片为准，差异原件备份到挂载范围外。旧 ZIP 只补缺。"""
    if agent.remote or agent.device_runtime:
        return False
    home = root / "agents" / agent.id
    if agent.package_paths is not None:
        # 重启时从持久目录重建提示词缓存。
        profile = dict(agent.profile)
        for key, name in RULES.items():
            file = target(home, name)
            if file.exists():
                value = browser.read_text(root, file).get("text")
                if value is None or len(value) > 16000:
                    raise ValueError
                profile[key] = value
        agent.profile = profile
        return False
    source = browser.checked(root, snapshot_path(root, agent.id))
    old = {}
    if source.exists():
        if not browser.regular(source):
            raise ValueError
        with zipfile.ZipFile(source) as archive:
            if len(archive.filelist) > COUNT or sum(i.file_size for i in archive.filelist) > LIMIT:
                raise ValueError
            old = {n: archive.read(n) for n in archive.namelist() if browser.allowed(n)}
    changes = {n: data for n, data in attachments(old).items() if not target(home, n).exists()}
    for key, name in RULES.items():
        file = target(home, name)
        if not file.exists():
            if agent.profile.get(key):
                changes[name] = agent.profile[key].encode()
            continue
        # 无对应卡片字段时也不能把运行文件自动提升为全局指令。
        value = agent.profile.get(key, "")
        if browser.read_bytes(root, file, browser.MAX_TEXT) != value.encode():
            backup = browser.checked(root, source.with_suffix(".legacy") / name)
            backup.parent.mkdir(parents=True, exist_ok=True)
            if not backup.exists():
                with file.open("rb") as src, backup.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
            elif not browser.regular(backup) or backup.read_bytes() != file.read_bytes():
                raise ValueError
            changes[name] = value.encode()
    with merge_files(home, changes):
        agent.package_paths = sorted(attachments(old))
    return True
