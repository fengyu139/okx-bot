# -*- coding: utf-8 -*-
"""
统一存储后端：MongoDB 优先，不可用时自动降级为本地文件。

职责：
- 建立并校验 MongoDB 连接（启动时 ping 一次）
- 运行状态（单文档 bot_state）与交易流水（trade_logs 集合）的读写
- 任何运行期异常都会关闭 MongoDB 并降级，绝不抛到主流程

集合设计（库名默认 ai-news）：
- bot_state:  单文档，_id 固定为 "current"，内容即 BotState.to_dict()
- trade_logs: 每条流水一个文档（ts / event / symbol / message / data）
"""
from typing import Any, Dict, List, Optional

from . import config
from .logging_setup import log

STATE_COLLECTION = "bot_state"
LOG_COLLECTION = "trade_logs"
STATE_DOC_ID = "current"


class MongoBackend:
    """MongoDB 后端；enabled 为 False 时调用方应回退到本地文件。"""

    def __init__(
        self,
        uri: Optional[str] = None,
        db_name: Optional[str] = None,
        timeout_ms: Optional[int] = None,
    ):
        self.enabled = False
        self.client = None
        self.db = None
        uri = config.MONGODB_URI if uri is None else uri
        db_name = config.MONGODB_DB if db_name is None else db_name
        timeout_ms = config.MONGODB_TIMEOUT_MS if timeout_ms is None else timeout_ms

        if not uri:
            log("未配置 MONGODB_URI，使用本地文件存储")
            return

        try:
            from pymongo import MongoClient
        except ImportError:
            log("未安装 pymongo，使用本地文件存储（pip install pymongo 后可启用 MongoDB）")
            return

        try:
            self.client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms, tz_aware=True)
            # 真正探测一次连接，避免首次读写时才暴露配置错误
            self.client.admin.command("ping")
            self.db = self.client[db_name]
            self._ensure_indexes()
            self.enabled = True
            log(f"MongoDB 已连接：{db_name}（{self._mask_uri(uri)}）")
        except Exception as e:
            self._disable(f"连接失败: {e}")

    # ---------------- 内部 ----------------
    @staticmethod
    def _mask_uri(uri: str) -> str:
        """隐藏连接串中的密码，避免写进日志。"""
        try:
            if "@" in uri and "//" in uri:
                head, tail = uri.split("@", 1)
                scheme, cred = head.rsplit("//", 1)
                if ":" in cred:
                    user = cred.split(":", 1)[0]
                    return f"{scheme}//{user}:***@{tail}"
        except Exception:
            pass
        return "mongodb"

    def _ensure_indexes(self):
        """流水按时间倒序读取、按事件筛选，建立对应索引。"""
        try:
            self.db[LOG_COLLECTION].create_index([("ts", -1)])
            self.db[LOG_COLLECTION].create_index("event")
        except Exception as e:
            log(f"MongoDB 建立索引失败(可忽略): {e}")

    def _disable(self, reason: str):
        """关闭 MongoDB 并标记降级。"""
        self.enabled = False
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = None
        self.db = None
        log(f"MongoDB 不可用，降级为本地文件存储: {reason}")

    # ---------------- 状态 ----------------
    def load_state(self) -> Optional[Dict[str, Any]]:
        """读取状态文档；无文档返回 None。异常时降级并返回 None。"""
        if not self.enabled:
            return None
        try:
            doc = self.db[STATE_COLLECTION].find_one({"_id": STATE_DOC_ID})
            if not doc:
                return None
            doc.pop("_id", None)
            return doc
        except Exception as e:
            self._disable(f"读取状态失败: {e}")
            return None

    def save_state(self, data: Dict[str, Any]) -> bool:
        """覆盖写入状态单文档；成功返回 True，失败降级并返回 False。"""
        if not self.enabled:
            return False
        try:
            payload = dict(data)
            payload.pop("_id", None)
            self.db[STATE_COLLECTION].replace_one(
                {"_id": STATE_DOC_ID}, payload, upsert=True
            )
            return True
        except Exception as e:
            self._disable(f"写入状态失败: {e}")
            return False

    # ---------------- 交易流水 ----------------
    def append_log(self, entry: Dict[str, Any]) -> bool:
        """追加一条流水；成功返回 True，失败降级并返回 False。"""
        if not self.enabled:
            return False
        try:
            self.db[LOG_COLLECTION].insert_one(dict(entry))
            return True
        except Exception as e:
            self._disable(f"写入流水失败: {e}")
            return False

    def load_logs(self, limit: int = 0) -> Optional[List[Dict[str, Any]]]:
        """
        读取流水（按时间升序）。

        limit > 0 时只取最近 limit 条（先倒序取，再反转成升序）。
        异常时降级并返回 None。
        """
        if not self.enabled:
            return None
        try:
            coll = self.db[LOG_COLLECTION]
            if limit and limit > 0:
                docs = list(coll.find({}).sort("ts", -1).limit(limit))
                docs.reverse()
            else:
                docs = list(coll.find({}).sort("ts", 1))
            for d in docs:
                d.pop("_id", None)
            return docs
        except Exception as e:
            self._disable(f"读取流水失败: {e}")
            return None
