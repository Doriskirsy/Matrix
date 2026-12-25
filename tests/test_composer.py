"""收件人预览与项目会话实际路由的回归测试。"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from matrix.engine import Network
from matrix.runtime import ScriptCall, ScriptedRuntime
from tests.test_users import client, users


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")
def test_session_recipient_preview_matches_delivery(tmp_path):
    runs = []

    def handler(call: ScriptCall) -> str:
        runs.append(call.agent_id)
        return "收到"

    net = Network(ScriptedRuntime(handler), tmp_path, seed=False)
    alice, = users(net, "alice@x.io")
    help_agent = net.create_agent("Help", "", [], [], actor=alice)
    dev = net.create_agent("Dev", "", [], [], actor=alice)
    ops = net.create_agent("DevOps", "", [], [], actor=alice)
    http = client(net, "alice@x.io")
    cases = [
        ([dev.id], None, "进度", [], "仅保存，无人接收"),
        ([dev.id, help_agent.id], dev.id, "进度", [dev.id], "交给 Dev"),
        ([dev.id, ops.id], None, "@DevOps 进度", [ops.id], "交给 DevOps"),
        ([dev.id, ops.id], None, "邮件 a.@Dev @DevOps-2 @DevOps计划 @devops、@DEVOPS", [ops.id], "交给 DevOps"),
    ]

    app = (Path(__file__).resolve().parents[1] / "matrix/static/app.js").read_text(encoding="utf-8")
    # 使用应用的状态、成员查找和 composerHint，只替换它操作的两个 DOM 元素。
    prefix = app[app.index("const $ ="):app.index("const aname =")]
    composer = app[app.index("\nconst members = ()"):app.index("\nfunction insertMention")]
    script = prefix + composer + """
        const { snap, conv, text } = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
        const input = { value: text }, hint = {};
        const document = { querySelector: (s) => ({ "#msg": input, "#msg-hint": hint }[s]) };
        const SEND_HINT = "发送";
        Object.assign(S, { snap, conv });
        composerHint();
        console.log(hint.innerHTML.replace(/<[^>]+>/g, "").split(" · ")[0]);
    """
    script_path = tmp_path / "preview.cjs"
    script_path.write_text(script, encoding="utf-8")

    for member_ids, default, message, recipients, expected_hint in cases:
        project = net.create_project("项目", "", member_ids, actor=alice, default_agent=default)
        session = http.post(f"/api/projects/{project.id}/sessions", json={})
        assert session.status_code == 200
        url = f"/api/conversations/{session.json()['id']}"
        payload = json.dumps({"snap": http.get("/api/network").json(),
                              "conv": http.get(url).json(), "text": message})
        preview = subprocess.run(["node", str(script_path)], input=payload, capture_output=True,
                                 encoding="utf-8", timeout=10)
        assert preview.returncode == 0, preview.stderr
        assert preview.stdout.strip() == expected_hint

        runs.clear()
        response = http.post(f"{url}/messages", json={"text": message})
        assert response.status_code == 200
        sent = response.json()
        net.wait_quiet()
        assert sent["mentions"] == recipients and sent["answers"] is None
        assert runs == recipients
        saved = next(m for m in http.get(url).json()["messages"] if m["id"] == sent["id"])
        assert saved["text"] == message and saved["mentions"] == recipients
