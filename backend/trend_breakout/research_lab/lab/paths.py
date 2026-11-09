"""定位研究实验室自己的目录，避免依赖当前工作目录。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

LAB_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("research_lab_local_config", LAB_ROOT / "config.py")
if _SPEC is None or _SPEC.loader is None:
    raise ImportError("无法加载 research_lab/config.py")
_CONFIG = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CONFIG)

DATA_DIR = _CONFIG.DATA_DIR
RESULTS_DIR = _CONFIG.RESULTS_DIR
EXPERIMENTS_DIR = _CONFIG.EXPERIMENTS_DIR
ST_STATUS_FILE = _CONFIG.ST_STATUS_FILE
DELIST_FILE = _CONFIG.DELIST_FILE
SUSPEND_FILE = _CONFIG.SUSPEND_FILE
FINANCIAL_CALENDAR_FILE = _CONFIG.FINANCIAL_CALENDAR_FILE
INDUSTRY_HISTORY_FILE = _CONFIG.INDUSTRY_HISTORY_FILE
CORPORATE_ACTIONS_FILE = _CONFIG.CORPORATE_ACTIONS_FILE
PRECHECK_FILE = RESULTS_DIR / "precheck.json"
REGISTRY_FILE = DATA_DIR / "lab_registry.sqlite"

CODE_FILES = (
    LAB_ROOT / "execution_loop.py",
    LAB_ROOT / "trading_rules_provider.py",
    LAB_ROOT / "scoring_engine.py",
    Path(__file__).resolve().parent / "catalog.py",
    Path(__file__).resolve().parent / "runner.py",
)
