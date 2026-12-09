"""改名后纪要顶部人员栏（roster）实时显示验证（临时验证用例）。

全链路 API 级验证：
1. 建档案 → 会议 roster 添加带 id 的条目 → GET 返回档案姓名
2. 档案改名 → PUT /api/speakers/{id} → 再次 GET：roster 条目已回填新名 + 读取侧解析新名
3. 旧格式字符串条目（无 id）：唯一姓名命中补挂 id，改名后同样实时更新
"""
import pytest
from fastapi.testclient import TestClient

from app.server import app
from core.task_store import tasks as task_store


TID = "roster-rename-verify"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _isolate_speakers_file(tmp_path, monkeypatch):
    """隔离 speakers.json / meeting_mappings.json，避免写脏仓库 data/。"""
    import core.speakers as sp

    monkeypatch.setattr(sp, "SPEAKERS_FILE", tmp_path / "speakers.json")
    monkeypatch.setattr(sp, "MAPPINGS_FILE", tmp_path / "mappings.json")
    # 清空历史映射与档案缓存（内存态），保证每例独立
    yield


def _seed_task(roster):
    task_store[TID] = {
        "task_id": TID,
        "status": "completed",
        "progress": 100,
        "message": "完成",
        "title": "验证会议",
        "audio_name": "v.wav",
        "audio_duration": 10,
        "roster": roster,
        "speaker_mapping": {},
        "speaker_uuid_mapping": {},
        "created_at": "2026-12-04T12:00:00",
        "meeting_date": "2026-12-04",
        "dialogue": [],
    }


def _roster_of(client, task_id=TID):
    resp = client.get(f"/api/tasks/{task_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()["roster"]


def test_rename_links_roster_entry(client):
    """带 id 条目：改名后 roster 实时显示新名。"""
    created = client.post("/api/speakers", json={"name": "旧名张三"})
    assert created.status_code == 200, created.text
    uuid = created.json()["speaker_id"]

    _seed_task([{"id": uuid, "name": "旧名张三"}])
    assert _roster_of(client) == [{"id": uuid, "name": "旧名张三"}]

    renamed = client.put(f"/api/speakers/{uuid}", json={"name": "新名李四"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "新名李四"

    # 读取侧：id 命中 → 档案当前姓名 / read side: id resolves to live profile name
    assert _roster_of(client) == [{"id": uuid, "name": "新名李四"}]

    # 列表视图（会议库/悬浮卡片）同样实时解析 / list view resolves too
    listed = client.get("/api/tasks?view=list").json()["tasks"]
    row = next(t for t in listed if t["task_id"] == TID)
    assert row["roster"] == [{"id": uuid, "name": "新名李四"}]

    # 落盘侧：回填联动把条目刷新为 id+新名 / persisted entry relinked with new name
    assert task_store[TID]["roster"] == [{"id": uuid, "name": "新名李四"}]


def test_rename_backfills_legacy_string(client):
    """旧格式纯姓名条目：唯一命中补挂 id，改名后实时更新。"""
    created = client.post("/api/speakers", json={"name": "王五"})
    uuid = created.json()["speaker_id"]

    _seed_task(["王五"])  # 旧存量：纯字符串
    assert _roster_of(client) == [{"id": uuid, "name": "王五"}]

    client.put(f"/api/speakers/{uuid}", json={"name": "赵六"})
    assert _roster_of(client) == [{"id": uuid, "name": "赵六"}]


def test_rename_ambiguous_name_stays_string(client):
    """重名不猜：旧字符串无法确定归属时保持纯姓名条目。"""
    for name in ("张三", "张三"):
        r = client.post("/api/speakers", json={"name": name})
        assert r.status_code == 200

    _seed_task(["张三"])
    roster = _roster_of(client)
    assert roster == [{"id": "", "name": "张三"}]
