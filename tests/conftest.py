"""WxWorkUID 离线测试公共夹具（全量脱敏虚拟数据）。"""

from __future__ import annotations

import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
CORE_ROOT = PLUGIN_ROOT.parent.parent.parent
SDK_ROOT = CORE_ROOT / "packages" / "gscore-sdk"

for candidate in (TESTS_DIR, PLUGIN_ROOT, CORE_ROOT, SDK_ROOT):
    text = str(candidate)
    if text not in sys.path:
        sys.path.insert(0, text)

TEST_BOT_ID = "aib_test_bot_001"
TEST_SECRET = "test_secret_placeholder_0123456789"
TEST_USER_ID = "user_test_001"
TEST_GROUP_ID = "group_test_001"
