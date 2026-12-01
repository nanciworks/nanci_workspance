"""
日志工具模块（2026-07-30 新增，2026-11 结构化升级）
- 控制台 + 文件双输出；按大小轮转，避免日志文件无限增长
- 单例 Logger + 单例文件 Handler，避免重复 handler
- 支持 contextvars 关联上下文（task_id / instance / ip / request_id），
  让一次任务的全链路日志可按 task_id 聚合
- WALMART_LOG_JSON=1 时输出 JSON 行（便于采集/检索），默认仍是文本

Windows 注意：
- 多个 RotatingFileHandler 各自持有同一日志文件句柄时，轮转 os.rename 会因
  "另一个程序正在使用此文件"(WinError 32) 失败。本模块所有 logger 共用一个
  _SharedFileHandler，确保同一进程内只有一个文件句柄。
- 若仍有其它进程占用该文件（如上一个 main.py 未退出），轮转会被跳过并每 60s
  打一次警告，不再每条日志刷屏；待占用进程退出后自动恢复正常轮转。
"""
import contextvars
import json
import logging
import threading
import time
from logging.handlers import RotatingFileHandler

from config.walmart_config import (
    LOG_FILE,
    LOG_LEVEL,
    LOG_FORMAT,
    LOG_JSON,
    LOG_MAX_BYTES,
    LOG_BACKUP_COUNT,
)

_loggers: dict = {}
_lock = threading.Lock()

_shared_fh = None
_shared_fh_lock = threading.Lock()
_last_rotate_warn_ts = 0.0

# 全链路日志上下文（线程/协程隔离）
_ctx: contextvars.ContextVar[dict] = contextvars.ContextVar("log_ctx", default={})


def set_log_context(**kwargs) -> None:
    """更新当前执行上下文的日志字段（None/空值忽略）。"""
    cur = dict(_ctx.get() or {})
    for k, v in kwargs.items():
        if v is not None and v != "":
            cur[k] = v
    _ctx.set(cur)


def clear_log_context() -> None:
    _ctx.set({})


def current_context() -> dict:
    return dict(_ctx.get() or {})


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        ctx = _ctx.get() or {}
        record.ctx = ctx
        record.ctx_text = "".join(f" [{k}={v}]" for k, v in ctx.items())
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update(getattr(record, "ctx", {}) or {})
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)[:4000]
        return json.dumps(payload, ensure_ascii=False)


class _SharedFileHandler(RotatingFileHandler):
    """所有 logger 共用的轮转文件 handler（单例）。"""

    def doRollover(self):
        try:
            super().doRollover()
        except PermissionError as e:
            global _last_rotate_warn_ts
            now = time.time()
            if now - _last_rotate_warn_ts > 60:
                _last_rotate_warn_ts = now
                try:
                    if self.stream is None:
                        self.stream = self._open()
                except Exception:
                    pass
                print(
                    f"[Logger] 日志轮转被跳过（文件被占用，可能是上一个 main.py 未退出）: {e}",
                    flush=True,
                )
        except Exception as e:
            try:
                if self.stream is None:
                    self.stream = self._open()
            except Exception:
                pass
            print(f"[Logger] 日志轮转异常（已忽略）: {e}", flush=True)


def _build_formatters():
    if LOG_JSON:
        return _JsonFormatter()
    return logging.Formatter(LOG_FORMAT.replace(
        "%(name)s:", "%(name)s%(ctx_text)s:"))


def _get_shared_file_handler() -> "_SharedFileHandler":
    global _shared_fh
    with _shared_fh_lock:
        if _shared_fh is None:
            _shared_fh = _SharedFileHandler(
                LOG_FILE,
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            _shared_fh.setFormatter(_build_formatters())
            _shared_fh.addFilter(_ContextFilter())
        return _shared_fh


def get_logger(name: str) -> logging.Logger:
    """根据 name 获取单例 logger"""
    with _lock:
        if name in _loggers:
            return _loggers[name]
        logger = logging.getLogger(name)
        logger.setLevel(LOG_LEVEL)
        logger.propagate = False

        if not logger.handlers:
            fmt = _build_formatters()
            ctx_filter = _ContextFilter()

            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            sh.addFilter(ctx_filter)
            logger.addHandler(sh)

            try:
                logger.addHandler(_get_shared_file_handler())
            except Exception as e:
                sh.handle(logging.LogRecord(
                    name=name, level=logging.WARNING, pathname="", lineno=0,
                    msg=f"[Logger] 文件日志初始化失败: {e}", args=(), exc_info=None,
                ))

        _loggers[name] = logger
        return logger
