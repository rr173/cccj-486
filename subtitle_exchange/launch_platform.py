#!/usr/bin/env python3
"""平台 HTTP 后端薄启动器：把参数原样交给 subtitle_exchange.cli。

即使以 ``python -I``（隔离模式，隐含 -P）启动，也显式把本脚本所在目录
加入 sys.path，确保能导入同目录下的 subtitle_exchange 包。

用法：
    python launch_platform.py serve-platform --db ... --public-root ... --port ...
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from subtitle_exchange.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
