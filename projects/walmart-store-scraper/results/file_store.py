"""文件结果存储（单机默认）：data/results/{task_id}.json，tmp + os.replace 原子写。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from results.base import ResultStore


class FileResultStore(ResultStore):
    def __init__(self, directory: Optional[Path] = None):
        if directory is None:
            from config.walmart_config import RESULTS_DIR
            directory = RESULTS_DIR
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id: int) -> Path:
        return self.dir / f"{int(task_id)}.json"

    def put(self, task_id: int, result: Dict[str, Any]) -> str:
        path = self._path(task_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(path))
        return f"file:{int(task_id)}"

    def get(self, ref: str) -> Optional[Dict[str, Any]]:
        tid = ref.rsplit(":", 1)[-1]
        try:
            path = self._path(int(tid))
            if not path.exists():
                return None
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def delete(self, ref: str) -> None:
        tid = ref.rsplit(":", 1)[-1]
        try:
            self._path(int(tid)).unlink(missing_ok=True)
        except Exception:
            pass
