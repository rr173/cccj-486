"""双语字幕交换平台 —— 核心包。

仅依赖 Python 标准库（Python >= 3.10）。

模块划分：
- timecode:   精确有理数时间换算、声明式舍入、SRT/WebVTT 时间码
- parsers:    三种输入的解析器（帧率交换文件 / SRT / WebVTT），彼此独立
- writers:    SRT / WebVTT 规范序列化（确定性、可重复）
- manifest:  可重新导入的伴随清单（含“仅清单可无损保留字段”声明）
- visibility: 译者授权 + 版本优先级 + 声明作用域撤回 的判定引擎
- repository: SQLite 持久化与检索索引
- sync:       站点 -> 平台 批量同步、冲突保留、审核锁定与旧回放拒绝
- publish:    可见范围视图 -> 真实文件 + 清单 + 检索索引 的原子发布
- site_server / platform_server: 两个相互独立的 HTTP 后端
"""

__version__ = "1.1.0"
SCHEMA_VERSION = 2
