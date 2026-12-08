# -*- coding: utf-8 -*-
"""pytest 公共夹具：每个用例使用独立临时 SQLite 库。"""
import importlib
import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

# 确保项目根目录在 sys.path 上
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_app.db"
    monkeypatch.setenv("APP_DB_PATH", str(db_file))

    # 重新导入 app 包，使模块级 DB_PATH 指向临时库
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]

    from app import database  # noqa: E402
    from app.main import app  # noqa: E402

    importlib.reload(database)
    database.init_db()

    with TestClient(app) as c:
        c.db_path = str(db_file)
        yield c
