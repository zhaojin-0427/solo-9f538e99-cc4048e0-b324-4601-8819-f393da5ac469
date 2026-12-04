"""pytest 公共夹具：每个用例独立临时 SQLite + TestClient。"""
import importlib
import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_file = os.path.join(tmpdir, "test.db")
    monkeypatch.setenv("RELAY_DB", db_file)

    # 以干净模块状态读取新的 RELAY_DB 默认值
    import app.db as db_mod
    import app.main as main_mod
    importlib.reload(db_mod)
    importlib.reload(main_mod)

    db_mod.init_db(db_mod.connect())
    with TestClient(main_mod.app) as c:
        yield c


# 演示会议：5 节、6 名译员，覆盖直听/串译/连休/缺班
DEMO_CONFERENCE = {
    "name": "多语种年会 2026",
    "sessions": [
        {"title": "开幕", "source": "zh", "targets": ["en", "fr", "de"]},
        {"title": "主旨", "source": "en", "targets": ["zh", "fr", "de"]},
        {"title": "圆桌", "source": "fr", "targets": ["zh", "en", "de"]},
        {"title": "技术", "source": "de", "targets": ["zh", "en", "fr"]},
        {"title": "闭幕", "source": "ja", "targets": ["zh", "en"]},
    ],
    "interpreters": [
        {"name": "甲", "directions": [
            {"source": "zh", "target": "en"}, {"source": "fr", "target": "zh"},
            {"source": "de", "target": "zh"}]},
        {"name": "乙", "directions": [
            {"source": "zh", "target": "fr"}, {"source": "fr", "target": "en"},
            {"source": "de", "target": "fr"}, {"source": "en", "target": "de"}]},
        {"name": "丙", "directions": [
            {"source": "zh", "target": "de"}, {"source": "en", "target": "de"},
            {"source": "de", "target": "en"}]},
        {"name": "丁", "directions": [
            {"source": "en", "target": "zh"}, {"source": "fr", "target": "en"},
            {"source": "de", "target": "en"}, {"source": "en", "target": "de"}]},
        {"name": "戊", "directions": [
            {"source": "en", "target": "fr"}, {"source": "fr", "target": "zh"},
            {"source": "de", "target": "zh"}]},
        {"name": "己", "directions": [
            {"source": "zh", "target": "ja"}]},
    ],
}


def create_demo(client) -> int:
    r = client.post("/conferences", json=DEMO_CONFERENCE)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def interp_ids(client, cid: int) -> dict:
    r = client.get(f"/conferences/{cid}")
    return {p["name"]: p["id"] for p in r.json()["interpreters"]}
