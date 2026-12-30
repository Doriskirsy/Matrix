"""HTTP API 冒烟测试（ScriptedRuntime）+ MCP 服务经真实 HTTP 回调网络。"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn
from fastapi.testclient import TestClient

from matrix.engine import ExecContext, Network
from matrix.runtime import MCP_SERVER_SCRIPT, ScriptedRuntime
from matrix.scripted import scenario_handler
from matrix.server import MatrixServer, create_app


def test_event_stream_resume_after_restart():
    """事件序号不持久化：服务重启后旧页面带着更大的 since 重连，必须从头补发，而不是一直沉默。"""
    from matrix.server import resume_seq
    assert resume_seq(since=4, last_event_id=None, last_seq=10) == 4
    assert resume_seq(since=4, last_event_id="7", last_seq=10) == 7   # 浏览器自动重连带 Last-Event-ID
    assert resume_seq(since=300, last_event_id=None, last_seq=2) == 0  # 服务已重启
    assert resume_seq(since=4, last_event_id="300", last_seq=2) == 0
    assert resume_seq(since=0, last_event_id="x", last_seq=2) == 0


def test_event_stream_closes_on_shutdown(tmp_path: Path):
    """停服务时事件流必须立刻断开：否则进程挂着不退出，浏览器也一直以为连接正常，不会重连。"""
    import urllib.request

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # 优雅关闭超时设得很长：事件流必须因退出信号立即断开，而不是等超时强切
    # 优雅关闭超时设得很长：事件流必须因退出信号立即断开，而不是等超时强切
    server = MatrixServer(uvicorn.Config(create_app(net), host="127.0.0.1", port=port, log_level="warning",
                                           timeout_graceful_shutdown=30), net)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.05)

    ended: dict[str, float] = {}

    from matrix import auth
    _, token, _ = auth.register(net.store, "owner@example.com", "password-123")
    opened = threading.Event()

    def read() -> None:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/events",
                                         headers={"Cookie": f"{auth.COOKIE}={token}"})
            with urllib.request.urlopen(req, timeout=20) as r:
                opened.set()
                for _ in r:
                    pass
        except Exception:  # noqa: BLE001 —— 断开方式不重要，重要的是断开
            pass
        ended["t"] = time.time()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    assert opened.wait(5), "事件流没有建立（登录态没生效？）"
    time.sleep(0.3)
    t0 = time.time()
    server.handle_exit(signal.SIGTERM, None)
    th.join(10)
    reader.join(10)
    assert not th.is_alive(), "服务没有退出"
    assert "t" in ended and ended["t"] - t0 < 3, "事件流没有随服务关闭而断开"


def login(c: TestClient, email: str = "owner@example.com", password: str = "password-123") -> dict:
    """注册（已注册则登录）；TestClient 自动带上 cookie。"""
    r = c.post("/api/auth/register", json={"email": email, "password": password})
    if r.status_code == 400 and "注册过" in r.text:
        r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def test_api_flow(tmp_path: Path):
    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))

    assert c.get("/").status_code == 200
    assert c.get("/static/app.js").status_code == 200
    assert "Matrix" in c.get("/about").text  # 简介页不需要登录
    assert c.get("/api/info").json()["runtime"] == "scripted"
    assert c.get("/api/network").status_code == 401  # 没登录
    me = login(c)
    assert me["claimed_existing"] is True  # 第一个用户认领种子数据
    snap = c.get("/api/network").json()
    assert len(snap["agents"]) == 5 and len(snap["projects"]) == 1
    names = {a["name"]: a["id"] for a in snap["agents"]}
    group = snap["projects"][0]

    # Agent 管理
    new = c.post("/api/agents", json={"name": "Finance Agent", "description": "财务测算",
                                      "capabilities": ["finance"], "authority": ["web.research"]}).json()
    assert c.post("/api/agents", json={"name": "Finance Agent", "description": "dup"}).status_code == 409
    assert c.post("/api/agents", json={"name": "Bad Agent", "description": "xx", "authority": ["root"]}).status_code == 409
    assert c.post("/api/agents", json={"name": "Long Agent", "description": "长" * 2001}).status_code == 422
    assert c.patch(f"/api/agents/{new['id']}", json={"description": "长" * 2000}).status_code == 200
    assert c.patch(f"/api/agents/{new['id']}", json={"authority": ["web.research", "file.write"]}).json()["authority"] \
        == ["web.research", "file.write"]
    m = {"provider": "hi-code-claude", "model": "claude-opus-5-5"}
    assert c.patch(f"/api/agents/{new['id']}", json={"model": m}).json()["model"] == m
    assert c.patch(f"/api/agents/{new['id']}", json={"description": "财务测算与预算"}).json()["model"] == m
    assert c.patch(f"/api/agents/{new['id']}", json={"model": None}).json()["model"] is None
    # 每轮超时与委托次数上限是 Agent 设置，默认不限制（null）；设成 null 改回不限制
    assert new["timeout_s"] is None and new["max_delegations"] is None
    lim = c.patch(f"/api/agents/{new['id']}", json={"timeout_s": 600, "max_delegations": 5}).json()
    assert lim["timeout_s"] == 600 and lim["max_delegations"] == 5
    assert c.patch(f"/api/agents/{new['id']}", json={"description": "财务"}).json()["max_delegations"] == 5
    assert c.patch(f"/api/agents/{new['id']}", json={"max_delegations": 0}).status_code == 422
    lim = c.patch(f"/api/agents/{new['id']}", json={"timeout_s": None, "max_delegations": None}).json()
    assert lim["timeout_s"] is None and lim["max_delegations"] is None

    # 项目管理
    g2 = c.post("/api/projects", json={"name": "财务组", "member_ids": [names["Product Strategy Agent"], new["id"]]}).json()
    assert c.patch(f"/api/projects/{g2['id']}", json={"member_ids": [new["id"]]}).status_code == 200  # 助理和别的成员一样能移出
    assert c.patch(f"/api/projects/{g2['id']}", json={"member_ids": [names["Product Strategy Agent"]]}).json()["member_ids"] \
        == [names["Product Strategy Agent"]]
    assert c.post("/api/projects", json={"name": "x", "member_ids": ["agent-nope"]}).status_code == 404

    # 群聊：@ 谁谁接
    conv = c.post("/api/conversations", json={"project_id": group["id"]}).json()
    assert conv["kind"] == "project" and conv["seats"] == {}
    lead = names["Product Strategy Agent"]
    r = c.post(f"/api/conversations/{conv['id']}/messages", json={"text": "研究 AI 产品机会", "mentions": [lead]})
    assert r.status_code == 200 and r.json()["mentions"] == [lead]
    net.wait_idle(conv["id"], timeout=10)
    d = c.get(f"/api/conversations/{conv['id']}").json()
    msgs = [m for m in d["messages"] if m["role"] != "event"]  # 任务登记 / 交付是 event
    roles = [m["role"] for m in msgs]
    assert roles[0] == "user" and set(roles[1:]) == {"agent"} and len(roles) >= 3  # 委托回报唤醒后续回合
    assert {m["agent_id"] for m in msgs[1:]} == {lead}
    assert [r["status"] for r in c.get("/api/board").json()["requests"]] == ["in_review"]
    assert "机会成立" in d["messages"][-1]["text"] and d["status"] == "idle"
    assert set(d["members"]) == set(group["member_ids"]) and list(d["seats"]) == [lead]
    assert "inbox" not in d["seats"][lead] and d["seats"][lead]["pending"] == 0
    assert len(d["tasks"]) == 5
    t = next(t for t in d["tasks"] if t["status"] == "completed")
    full = c.get(f"/api/tasks/{t['id']}").json()
    assert full["stoppable"] is False  # 没在跑：不能停
    assert c.post(f"/api/tasks/{t['id']}/stop").status_code == 409
    assert c.post(f"/api/conversations/{conv['id']}/seats/{lead}/stop").status_code == 409
    assert c.post(f"/api/tasks/task-nope/stop").status_code == 404
    assert full["result"]["report"] and c.get(f"/api/knowledge/{full['result']['knowledge_key']}").json()["content"]
    assert c.get("/api/network").json()["relations"]
    # 没 @ 任何人：发出但不唤醒
    before = len(d["messages"])
    c.post(f"/api/conversations/{conv['id']}/messages", json={"text": "收到，谢谢"})
    net.wait_idle(conv["id"], timeout=10)
    assert len(c.get(f"/api/conversations/{conv['id']}").json()["messages"]) == before + 1
    # 只能 @ 项目成员
    assert c.post(f"/api/conversations/{conv['id']}/messages",
                  json={"text": "x", "mentions": [new["id"]]}).status_code == 409
    # 私聊
    dm = c.post("/api/conversations", json={"agent_id": new["id"]}).json()
    assert dm["kind"] == "dm" and dm["agent_id"] == new["id"]
    assert c.post("/api/conversations", json={}).status_code == 409
    assert c.get("/api/tasks/nope").status_code == 404
    assert c.post(f"/api/conversations/{conv['id']}/messages", json={"text": ""}).status_code == 422
    assert c.post("/internal/tools", json={"token": "x", "tool": "list_members"}).json()["is_error"] is True
    assert c.post(f"/api/conversations/{conv['id']}/resume", json={}).status_code == 409  # 没有中断
    assert c.post(f"/api/tasks/{t['id']}/retry", json={}).status_code == 409             # 不是失败任务
    assert c.delete(f"/api/agents/{new['id']}").json()["ok"]
    assert new["id"] not in c.get("/api/network").json()["projects"][1]["member_ids"]


def test_api_proposal_review(tmp_path: Path):
    """人在 API 上审核 Agent 的提议：批准时可改字段，权限不能超出提议者。"""
    from matrix.runtime import ScriptCall

    def handler(call: ScriptCall) -> str:
        if call.can_delegate and call.turn == 1:
            call.tool("propose_agent", name="Legal Agent", description="合规", reason="缺人", authority=["web.research"])
        return "ok"

    net = Network(ScriptedRuntime(handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    lead = net.store.agent_by_name("Product Strategy Agent")
    group = next(iter(net.store.projects.values()))
    conv = net.create_conversation(group.id)
    net.send_message(conv.id, f"@{lead.name} 需要合规", background=False)
    props = c.get("/api/network").json()["proposals"]
    assert len(props) == 1 and props[0]["status"] == "pending"
    pid = props[0]["id"]
    assert c.post(f"/api/proposals/{pid}/approve", json={"authority": ["shell.exec"]}).status_code == 409
    a = c.post(f"/api/proposals/{pid}/approve", json={"description": "合规与隐私", "note": "ok"}).json()
    assert a["description"] == "合规与隐私" and a["authority"] == ["web.research"]
    assert a["id"] in c.get("/api/network").json()["projects"][0]["member_ids"]
    assert c.post(f"/api/proposals/{pid}/reject", json={}).status_code == 409
    assert c.post("/api/proposals/nope/approve", json={}).status_code == 404


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_mcp_server_calls_back_into_network(tmp_path: Path):
    """不变量 10。"""
    port = _free_port()
    net = Network(ScriptedRuntime(scenario_handler), tmp_path, tool_url=f"http://127.0.0.1:{port}/internal/tools")
    server = uvicorn.Server(uvicorn.Config(create_app(net), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    try:
        lead = net.store.agent_by_name("Product Strategy Agent")
        group = next(iter(net.store.projects.values()))
        conv = net.create_conversation(group.id)
        with net.store.lock:
            net._seat(conv, lead.id)  # 委托方的席位：交付通知会送到这里
        net._contexts["tok"] = ExecContext(kind="seat", id=f"{conv.id}/{lead.id}", agent_id=lead.id,
                                           conversation_id=conv.id, project_id=group.id, authority=lead.authority,
                                           constraints=[], depth=0, chain=[lead.id])
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_members", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "delegate", "arguments": {
                "agent": "Market Research Agent", "mission": "看市场", "expected_outcome": "摘要"}}},
        ]
        out = subprocess.run([sys.executable, str(MCP_SERVER_SCRIPT)], input="\n".join(json.dumps(m) for m in msgs),
                             capture_output=True, text=True, timeout=30,
                             env={**os.environ, "MATRIX_TOOL_URL": net.tool_url, "MATRIX_TOKEN": "tok"}, encoding="utf-8").stdout
        res = {r["id"]: r["result"] for r in map(json.loads, out.splitlines())}
        assert "Market Research Agent" in res[2]["content"][0]["text"] and not res[2]["isError"]
        assert "已受理" in res[3]["content"][0]["text"] and not res[3]["isError"]  # 异步：立即返回
        net.wait_quiet()
        # 交付唤醒对话 Agent 的下一轮，由它验收
        assert len(net.store.tasks) == 1 and next(iter(net.store.tasks.values())).status.value == "completed"
    finally:
        server.should_exit = True


def test_agent_profile_import(tmp_path):
    import base64
    import io
    import zipfile
    from matrix.protocol import _identity

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    url = "/api/agents/upload"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("demo/SOUL.md", "整理交付风险")
        z.writestr("demo/agent.json", json.dumps({"name": "交付助手", "reports": "列出阻塞", "authority": ["web.research"]}))
    draft = c.post(url, content=buf.getvalue()).json()
    assert "authority" not in draft
    assert draft.pop("manifest")["files"] == ["SOUL.md", "agent.json"]
    a = c.post("/api/agents/import", json={"agent": draft, "zip": base64.b64encode(buf.getvalue()).decode()}).json()
    node = net.store.agents[a["id"]]
    assert (net.agent_home(node.id) / "SOUL.md").read_text(encoding="utf8") == "整理交付风险"
    assert not node.authority and "profile" not in node.to_dict()
    assert "列出阻塞" in " ".join(_identity(node))
    assert a["profile"]["soul"] == "整理交付风险"
    data = base64.b64encode("检查进度".encode()).decode()
    entry = {"path": "demo/SOUL.md", "data": data}
    assert c.post(url, json={"files": [entry]}).json()["description"] == "检查进度"
    for files in ([entry, entry], [dict(entry, path="../SOUL.md")], []):
        assert c.post(url, json={"files": files}).status_code == 400
    assert c.patch("/api/agents/" + node.id, json={"profile": {}}).is_success
    assert "列出阻塞" not in " ".join(_identity(node))



def test_free_agent_files(tmp_path):
    import base64

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)

    def entry(path, content=b"data"):
        return {"path": "sample/" + path, "data": base64.b64encode(content).decode()}

    files = [entry("docs/SOUL.md"), entry("data/raw.bin", bytes(range(256)))]
    draft = c.post("/api/agents/upload", json={"files": files}).json()
    assert draft["name"] == "sample" and not draft["description"]
    assert not draft["profile"]["soul"]
    files.extend([entry("AGENTS.md", b"Check tests"), entry("MEMORY.md"), entry("skills/check/SKILL.md"),
                  entry("mcp.json"), entry("requirements.txt"), entry("run.py"), entry(".env")])
    draft = c.post("/api/agents/upload", json={"files": files}).json()
    manifest = draft.pop("manifest")
    assert manifest["excluded"] == [".env"]
    assert manifest["recognized"]["skills/check/SKILL.md"] == "技能"
    assert manifest["recognized"]["mcp.json"] == "MCP"
    assert draft["profile"]["instructions"] == "Check tests"
    draft["description"] = "用户补充"
    before = len(net.store.agents)
    for bad in ("../evil", "/root", "a:bad", "CON", "raw/../../x", "docs/soul.md", "data"):
        assert c.post("/api/agents/import", json={"agent": draft, "files": files + [entry(bad)]}).status_code == 400
    assert len(net.store.agents) == before
    a = c.post("/api/agents/import", json={"agent": draft, "files": files}).json()
    home = net.agent_home(a["id"])
    assert not (home / ".env").exists()
    assert (home / "data/raw.bin").read_bytes() == bytes(range(256))
    assert (home / "docs/SOUL.md").is_file()
    assert not a["authority"]



def test_agent_export_roundtrip(tmp_path):
    import base64
    import io
    import zipfile

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    body = {"agent": {"name": "文档助手", "description": "整理资料", "authority": ["web.research"]},
            "files": [{"path": path, "data": base64.b64encode(data).decode()} for path, data in (
                ("skills/a/SKILL.md", b"skill"), ("mcp.json", b"{}"), ("MEMORY.md", b"old"),
                ("agent.json", b'{"owner_id":"bad"}'), ("docs/notes", b"original"))],
            "memory": "初始偏好"}
    a = c.post("/api/agents/import", json=body).raise_for_status().json()
    url = "/api/agents/" + a["id"]
    home = net.agent_home(a["id"])
    assert (home / "MEMORY.md").read_text(encoding="utf8") == "初始偏好"
    (home / "MEMORY.md").write_text("运行中的记忆", encoding="utf8")
    (home / "private.txt").write_bytes(b"private")
    c.patch(url, json={"profile": {"soul": "新角色", "instructions": "新规范"}}).raise_for_status()
    other = TestClient(create_app(net))
    login(other, "other@example.com")
    assert other.get(url + "/export").status_code in (403, 404, 409)
    data = c.get(url + "/export").raise_for_status().content
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert "private.txt" not in z.namelist()
        assert z.read("MEMORY.md").decode() == "运行中的记忆"
        assert z.read("docs/notes") == b"original"
        assert "authority" not in json.loads(z.read("agent.json"))
        assert "owner_id" not in json.loads(z.read("agent.json"))
    draft = c.post("/api/agents/upload", content=data).raise_for_status().json()
    assert draft["profile"]["soul"] == "新角色" and draft["profile"]["instructions"] == "新规范"
    assert draft["manifest"]["recognized"]["mcp.json"] == "MCP"
    assert draft["manifest"]["recognized"]["skills/a/SKILL.md"] == "技能"
    assert draft["memory"] == "运行中的记忆"
    body = {"agent": {"name": "新助手", "description": "工作助手"}, "memory": "新偏好"}
    new = c.post("/api/agents/import", json=body).raise_for_status().json()
    assert (net.agent_home(new["id"]) / "MEMORY.md").read_text(encoding="utf8") == "新偏好"


def test_import_into_existing_agent(tmp_path, monkeypatch):
    import base64
    import io
    import zipfile

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    a = c.post("/api/agents", json={"name": "原助手", "description": "原描述", "authority": ["web.research"],
                                    "profile": {"soul": "保留角色"}}).raise_for_status().json()
    url = "/api/agents/" + a["id"]
    home = net.agent_home(a["id"])
    (home / "MEMORY.md").write_bytes(b"runtime")
    (home / "private").write_bytes(b"secret")
    files = [{"path": k, "data": base64.b64encode(v).decode()} for k, v in
             (("AGENTS.md", b"new"), ("MEMORY.md", b"initial"), ("docs/file", b"doc"), (".env", b"secret"))]
    body = {"files": files, "patch": {"profile": {"instructions": "new"}}, "selected": ["docs/file"]}
    other = TestClient(create_app(net))
    login(other, "other@example.org")
    for op in ("/upload", "/import"):
        assert other.post(url + op, json=body).status_code in (403, 404, 409)
    assert c.post(url + "/upload", json=body).json()["manifest"]["conflicts"] == ["MEMORY.md"]
    assert not (home / "docs").exists()
    for bad in ({"files": []}, {"files": [dict(files[0], path="../bad")]}, {"selected": [".env"]},
                {"selected": ["MEMORY.md"]}, {"patch": {"authority": []}}, {"zip": "AAAA"}):
        assert 400 <= c.post(url + "/import", json=body | bad).status_code < 500
    assert not (home / "docs").exists()
    count = len(net.store.agents)
    result = c.post(url + "/import", json=body).raise_for_status().json()
    assert result["id"] == a["id"] and len(net.store.agents) == count
    assert result["authority"] == a["authority"] and result["description"] == a["description"]
    assert result["profile"]["instructions"] == "new" and result["profile"]["soul"] == "保留角色"
    assert (home / "MEMORY.md").read_bytes() == b"runtime"
    assert (home / "docs/file").read_bytes() == b"doc"
    assert (home / "AGENTS.md").read_bytes() == b"new"
    assert (home / "SOUL.md").read_bytes() == "保留角色".encode()
    c.put(url + "/files", json={"path": "docs/file", "original": "doc", "text": "edited"}).raise_for_status()
    assert c.post(url + "/import", json=body).is_error
    data = c.get(url + "/export").raise_for_status().content
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert set(archive.namelist()) == {"docs/file", "agent.json", "AGENTS.md", "SOUL.md"}
        assert archive.read("AGENTS.md") == b"new"
    repeat = {"zip": base64.b64encode(data).decode(), "selected": ["docs/file"], "overwrite": ["docs/file"]}
    assert c.post(url + "/import", json=repeat).raise_for_status().json()["id"] == a["id"]
    replace = body | {"selected": ["MEMORY.md"], "overwrite": ["MEMORY.md"], "patch": {"name": "新名称"}}
    with monkeypatch.context() as m:
        def fail():
            raise OSError("disk full")
        m.setattr(net.store, "save", fail)
        assert c.post(url + "/import", json=replace).is_error
    assert net.store.agents[a["id"]].name == "原助手"
    assert (home / "MEMORY.md").read_bytes() == b"runtime"
    with zipfile.ZipFile(io.BytesIO(c.get(url + "/export").content)) as archive:
        assert "MEMORY.md" not in archive.namelist()
    assert c.post(url + "/import", json=replace).is_success
    assert (home / "MEMORY.md").read_bytes() == b"initial"
    assert (home / "private").read_bytes() == b"secret"
    with zipfile.ZipFile(io.BytesIO(c.get(url + "/export").content)) as archive:
        assert archive.read("MEMORY.md") == b"initial" and archive.read("docs/file") == b"edited"


def test_create_agent_with_selected_attachments(tmp_path):
    import base64
    import io
    import zipfile

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    files = [{"path": path, "data": base64.b64encode(b"source").decode()}
             for path in ("AGENTS.md", "MEMORY.md", "docs/keep", "docs/drop", ".env")]
    body = {"files": files, "agent": {"name": "资料助手", "description": "整理资料"}, "memory": "表单记忆"}
    for invalid in ("docs/keep", ["missing"], [".env"], ["AGENTS.md"], ["MEMORY.md"], [{}]):
        assert c.post("/api/agents/import", json=body | {"selected": invalid}).status_code == 422
    result = c.post("/api/agents/import", json=body | {"selected": ["docs/keep"]}).raise_for_status().json()
    home = net.agent_home(result["id"])
    assert (home / "docs/keep").read_bytes() == b"source"
    assert (home / "MEMORY.md").read_text(encoding="utf8") == "表单记忆"
    assert not (home / "docs/drop").exists() and not (home / "AGENTS.md").exists()
    with zipfile.ZipFile(io.BytesIO(c.get("/api/agents/" + result["id"] + "/export").content)) as archive:
        assert set(archive.namelist()) == {"docs/keep", "MEMORY.md", "agent.json"}


def test_agent_file_browser(tmp_path):
    """不变量 13、22、27：每次查看按所有者与会话权限核对，私有目录为唯一文件来源。"""
    import base64

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    files = [{"path": name, "data": base64.b64encode(value).decode()} for name, value in
             (("MEMORY.md", b"original"), ("docs/中文.txt", b"<img onerror=alert(1)>"))]
    a = c.post("/api/agents/import", json={"agent": {"name": "浏览助手", "description": "资料浏览",
             "profile": {"instructions": "保存的规则"}}, "files": files}).raise_for_status().json()
    aid = a["id"]
    url = f"/api/agents/{aid}/files"
    home = net.agent_home(aid)
    (home / "MEMORY.md").write_bytes(b"runtime")
    (home / "empty").mkdir()
    (home / "zero").touch()
    (home / ".env").write_bytes(b"token")
    (home / "big").write_bytes(b"x" * 300000)
    (home / "raw").write_bytes(b"abc\0def")
    # 会话挂载会跟随链接复制私有目录，链接目标不能包含挂载目的地。
    external = tmp_path / "external"
    external.mkdir()
    outside = external / "outside"
    outside.write_bytes(b"secret")
    (home / "hardlink").hardlink_to(outside)
    try:
        (home / "link").symlink_to(outside)
        (home / "redirect").symlink_to(external, target_is_directory=True)
    except OSError:
        pass  # Windows 未开启开发者模式

    def get(source, path=""):
        return c.get(url, params={"source": source, "path": path})

    assert get("home", "AGENTS.md").json()["text"] == "保存的规则"
    assert get("home", "MEMORY.md").json()["text"] == "runtime"
    assert get("import", "MEMORY.md").status_code == 404
    assert get("home", "docs/中文.txt").json()["text"] == "<img onerror=alert(1)>"
    assert get("home", "zero").json()["text"] == ""
    assert get("home", "big").json()["reason"] == "large"
    assert get("home", "raw").json()["reason"] == "binary"
    listing = get("home").raise_for_status().json()
    names = {x["path"] for x in listing["entries"]}
    assert {"docs/中文.txt", "empty"} <= names and not names & {"hardlink", ".env", "link", "redirect"}
    for path in ("../outside", "/outside", "C:outside", "docs\\..\\outside", "MEMORY.md:ads",
                 "hardlink", ".env", "link", "redirect/outside", "missing", "empty"):
        r = get("home", path)
        assert r.status_code == 404 and str(tmp_path) not in r.text
    for link in ("link", "redirect"):
        (home / link).unlink(missing_ok=True)
    other = TestClient(create_app(net))
    login(other, "observer@example.org")
    for source in ("", "home", "rules", "import"):
        assert other.get(url, params={"source": source}).status_code == 404
        assert other.get(url, params={"source": source, "path": "MEMORY.md"}).status_code == 404
    node = net.store.agents[aid]
    conv = net.create_conversation(agent_id=aid, actor=node.owner_id)
    net.send_message(conv.id, "hello", actor=node.owner_id, background=False)
    root = net.store.root / conv.seats[aid].workdir
    (root / "result.txt").write_bytes(b"report")
    assert get("seat:" + conv.id, "result.txt").json()["text"] == "report"
    assert get("seat:" + conv.id, "agent-home/MEMORY.md").status_code == 404
    assert get("seat:" + conv.id, "AGENT-HOME/MEMORY.md").status_code == 404
    assert get("seat:" + conv.id, "DELEGATION.json").status_code == 404
    assert get("home").headers["cache-control"] == "private, no-store"
    assert get("seat:another").status_code == 404
    node.device_runtime = "device"
    assert get("home").status_code == 404 and get("seat:" + conv.id).status_code == 404
    assert "设备" in c.get(url).json()["notice"]
    node.device_runtime = None
    node.remote = {"platform": "sample"}
    assert "外部平台" in c.get(url).json()["notice"] and get("home").status_code == 404


def test_private_file_edits(tmp_path):
    import io
    import zipfile
    from matrix.protocol import _identity

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    a = c.post("/api/agents", json={"name": "双向", "description": "编辑",
               "profile": {"soul": "初版", "instructions": "规范"}}).raise_for_status().json()
    aid = a["id"]
    url = "/api/agents/" + aid
    home = net.agent_home(aid)
    edit = {"path": "SOUL.md", "original": "初版", "text": "文件编辑"}
    other = TestClient(create_app(net))
    login(other, "other@example.org")
    assert other.put(url + "/files", json=edit).is_error
    assert c.put(url + "/files", json=edit).raise_for_status().json()["profile"]["soul"] == "文件编辑"
    assert c.put(url + "/files", json=edit).is_error
    assert any("文件编辑" in line for line in _identity(net.store.agents[aid]))
    assert c.patch(url, json={"profile": {"soul": "冲突"}, "profile_base": {"soul": "初版"}}).is_error
    c.patch(url, json={"profile": {"instructions": "卡片编辑"}, "profile_base": {"instructions": "规范"}}).raise_for_status()
    assert (home / "AGENTS.md").read_bytes() == "卡片编辑".encode()
    assert "soul" not in net.store.agents[aid].persist()["profile"]
    assert "package_paths" not in net.store.agents[aid].to_dict()
    (home / "raw").write_bytes(b"a\0b")
    (home / "hard").hardlink_to(home / "raw")
    for path in ("../x", "hard", ".env", "missing", "raw"):
        assert c.put(url + "/files", json=dict(edit, path=path)).is_error
    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    with zipfile.ZipFile(io.BytesIO(c.get(url + "/export").raise_for_status().content)) as z:
        assert z.read("SOUL.md").decode() == "文件编辑"
        assert z.read("AGENTS.md").decode() == "卡片编辑"
    node = net.store.agents[aid]
    node.device_runtime = "device"
    assert c.put(url + "/files", json=dict(edit, original="文件编辑")).is_error


def test_legacy_private_files(tmp_path):
    import zipfile

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    aid = c.post("/api/agents", json={"name": "迁移", "description": "保留旧版",
                 "profile": {"soul": "卡片新版", "instructions": "仅卡片"}}).raise_for_status().json()["id"]
    home = net.agent_home(aid)
    (home / "SOUL.md").write_bytes(b"legacy")
    (home / "AGENTS.md").unlink()
    (home / "note").write_bytes(b"edited")
    archive = tmp_path / "agent-packages" / (aid + ".zip")
    archive.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("note", b"old")
        z.writestr("missing", b"recover")
    net.store.agents[aid].package_paths = None
    net.store.save()
    for _ in range(2):
        net = Network(ScriptedRuntime(scenario_handler), tmp_path)
        assert (home / "SOUL.md").read_bytes() == "卡片新版".encode()
        assert (home / "AGENTS.md").read_bytes() == "仅卡片".encode()
        assert (archive.with_suffix(".legacy") / "SOUL.md").read_bytes() == b"legacy"
        assert (home / "note").read_bytes() == b"edited"
        assert (home / "missing").read_bytes() == b"recover"
        assert net.store.agents[aid].package_paths == ["missing", "note"]


def test_agent_package_roots(tmp_path):
    """ZIP 和目录在预览、保存、追加、覆盖和再导出时共享内容根。"""
    import base64
    import io
    import zipfile

    net = Network(ScriptedRuntime(scenario_handler), tmp_path)
    c = TestClient(create_app(net))
    login(c)
    api = "/api/agents"

    def payload(folder, files):
        if folder:
            return {"folderRoot": "选择目录", "files": [
                {"path": "选择目录/" + k, "data": base64.b64encode(v.encode()).decode()} for k, v in files.items()]}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for k, v in files.items():
                z.writestr(k, v)
        return {"zip": base64.b64encode(buf.getvalue()).decode()}

    for folder in (False, True):
        for prefix in ("", "智能体/", "外包/内包/智能体/"):
            files = {prefix + "SOUL.md": "角色", prefix + "skills/示例.md": "技能"}
            draft = c.post(api + "/upload", json=payload(folder, files)).raise_for_status().json()
            assert draft["profile"]["soul"] == "角色"
            assert draft["manifest"]["files"] == ["SOUL.md", "skills/示例.md"]
            if prefix:
                assert draft["name"] == "智能体"
        for invalid in ({"甲/SOUL.md": "一", "乙/AGENTS.md": "二"},
                        {"外包/.ssh/智能体/SOUL.md": "拒绝"}, {"外包/../SOUL.md": "拒绝"}):
            assert c.post(api + "/upload", json=payload(folder, invalid)).status_code == 400
        just_skill = payload(folder, {"skills/示例.md": "技能"})
        assert c.post(api + "/upload", json=just_skill).json()["manifest"]["files"] == ["skills/示例.md"]
        package = payload(folder, {"智能体/SOUL.md": "初始规则", "智能体/skills/示例.md": "技能"})
        draft = c.post(api + "/upload", json=package).json()
        draft["name"] = "目录助手" if folder else "压缩助手"
        node = c.post(api + "/import", json=package | {"agent": draft, "selected": ["skills/示例.md"]}).raise_for_status().json()
        url = api + "/" + node["id"]
        home = net.agent_home(node["id"])
        assert not (home / "智能体").exists()
        assert (home / "SOUL.md").read_bytes() == "初始规则".encode()
        update = payload(folder, {"甲/智能体/SOUL.md": "新规则", "甲/智能体/skills/示例.md": "覆盖",
                                  "甲/智能体/参考/笔记.md": "追加"})
        assert c.post(url + "/upload", json=update).json()["manifest"]["conflicts"] == ["skills/示例.md"]
        c.post(url + "/import", json=update | {"selected": ["参考/笔记.md"]}).raise_for_status()
        assert (home / "skills/示例.md").read_bytes() == "技能".encode()
        c.post(url + "/import", json=update | {"selected": ["skills/示例.md"], "overwrite": ["skills/示例.md"],
               "patch": {"profile": {"soul": "新规则"}}}).raise_for_status()
        assert (home / "SOUL.md").read_bytes() == "新规则".encode()
        c.patch(url, json={"profile": {"soul": "卡片"}}).raise_for_status()
        with zipfile.ZipFile(io.BytesIO(c.get(url + "/export").raise_for_status().content)) as z:
            assert set(z.namelist()) == {"agent.json", "SOUL.md", "skills/示例.md", "参考/笔记.md"}
            assert z.read("SOUL.md").decode() == "卡片"
            assert z.read("skills/示例.md").decode() == "覆盖"
            assert z.read("参考/笔记.md").decode() == "追加"
