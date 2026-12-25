"""执行实际侧栏渲染函数，检查私聊分组与选中状态。"""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="需要 node")
def test_dm_sidebar():
    app = (Path(__file__).parents[1] / "matrix/static/app.js").read_text(encoding="utf8")
    start = app.index("function renderConvList()")
    end = app.index("\n", app.index("const homeConv =", start))
    script = app[start:end] + r"""
const assert = require("node:assert/strict");
const dom = {};
const $ = id => dom[id] ??= {setAttribute() {}};
const agent = id => ({name:id}), aname = id => id, avatar = () => "", esc = String;
const chatShown = () => true, unread = () => false;
const dm = (agent_id, id, primary, updated_at, message_count = 1) =>
  ({kind:"dm", agent_id, id, title:id, primary, updated_at, message_count});
const conversations = [
  dm("a","a1",false,2), dm("b","b",true,1), dm("a","a",true,1,0),
  dm("b","b1",false,3), dm("a","a2",false,4),
  {...dm("a","old",false,10), archived:true},
];
const S = {me:{assistant_id:"a"}, snap:{projects:[], conversations}};
function rows(id) {
  S.convId = id;
  renderConvList();
  const html = $("#dm-list").innerHTML;
  return Array.from(html.matchAll(/<li class="([^"]*)"><a href="#([^"]+)"([^>]*)>/g),
    ([,cls,href,attrs]) => (cls.includes("nested") ? "-" : "") + href +
      (attrs.includes('aria-current="page"') ? "*" : ""));
}
assert.deepEqual(rows("a2"), ["a","-a2*","-a1","b","-b1"]);
const lists = Array.from($("#dm-list").innerHTML.matchAll(/<ul [^>]*>(.*?)<\/ul>/gs));
assert.deepEqual(lists.map(m => Array.from(m[1].matchAll(/href="#([^"]+)"/g), a => a[1])),
  [["a2","a1"],["b1"]]);
conversations.push(dm("b","new",false,5,0));
assert.deepEqual(rows("new"), ["b","-new*","-b1","a","-a2","-a1"]);
assert.deepEqual(rows("b"), ["a","-a2","-a1","b*","-b1"]);
S.snap = structuredClone(S.snap);
S.me.assistant_id = "b";
assert.deepEqual(rows("b1"), ["a","-a2","-a1","b","-b1*"]);
S.snap.conversations = [dm("b","legacy",false,1)];
assert.deepEqual(rows("legacy"), ["dm-b","-legacy*"]);
"""
    subprocess.run(["node"], input=script.encode(), check=True)
