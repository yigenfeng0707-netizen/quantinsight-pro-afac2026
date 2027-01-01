# -*- coding: utf-8 -*-
"""tests/ 共享夹具：把 streamlit_app/ 加入 sys.path。

仓库既有测试（streamlit_app/test_*.py）以 streamlit_app/ 为 cwd 直接 import 顶层模块；
tests/ 子目录下的测试通过本文件保持同样的导入方式（from features... / from auth...）。
"""
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
