"""测试隔离：绝不写生产数据文件。

pytest 在服务运行时执行时，曾把 data/proxy_state.json 覆盖成测试夹具
（导致 55 个真实验证码冷却在重启后丢失）并把伪事件写进 data/events.db。
本文件在收集前把相关路径重定向到临时目录。
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="wmt_test_")
os.environ.setdefault("WALMART_PROXY_STATE_FILE",
                      os.path.join(_TMP, "proxy_state.json"))
os.environ.setdefault("WALMART_EVENTS_DB", os.path.join(_TMP, "events.db"))
