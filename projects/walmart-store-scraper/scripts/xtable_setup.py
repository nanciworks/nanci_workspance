#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""建表 + 注册 xtable 平台元数据 + 生成分享链接（幂等，可重复执行）。

结构：
  all_walmart_shop_image_task   任务表：销售填 seller_id，看状态/计数（一行一店）
  all_walmart_store_image_link  明细表：一行一条图片链接，导出 Excel 用

分享地址固定：
  http://xtable.cc:9090/share/walmart-store-image-pool    任务（销售填 ID）
  http://xtable.cc:9090/share/walmart-store-image-links   链接明细（导出）

用法：
    python scripts/xtable_setup.py
"""
from __future__ import annotations

import json
import os
import sys

import pymysql

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_PATH = os.path.join(ROOT, "config", "yingdao_db.json")
SHARE_BASE = "http://xtable.cc:9090/share/"

TASK_TABLE = "all_walmart_shop_image_task"
LINK_TABLE = "all_walmart_store_image_link"

TASK_DDL = """
CREATE TABLE IF NOT EXISTS all_walmart_shop_image_task (
  id               INT AUTO_INCREMENT PRIMARY KEY,
  seller_id        VARCHAR(32)  NOT NULL COMMENT '店铺ID，提交方填',
  status           VARCHAR(16) NOT NULL DEFAULT '待处理' COMMENT '待处理/采集中/成功/失败/跳过',
  product_count    INT NOT NULL DEFAULT 0 COMMENT '商品数',
  image_count      INT NOT NULL DEFAULT 0 COMMENT '图片链接数',
  image_urls       MEDIUMTEXT NULL COMMENT '整店图片链接（内部留档，不对外导出）',
  error_message    VARCHAR(1024) NULL COMMENT '失败原因',
  retry_count      INT NOT NULL DEFAULT 0 COMMENT '内部：重试次数',
  create_time      DATETIME DEFAULT CURRENT_TIMESTAMP,
  last_update_date DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY idx_status (status, id),
  KEY idx_seller (seller_id, status)
) COMMENT='沃尔玛店铺图片下载池'
"""

LINK_DDL = """
CREATE TABLE IF NOT EXISTS all_walmart_store_image_link (
  id           INT AUTO_INCREMENT PRIMARY KEY,
  task_id      INT NOT NULL COMMENT '任务行 id',
  seller_id    VARCHAR(32) NOT NULL COMMENT '店铺ID',
  image_url    VARCHAR(1024) NOT NULL COMMENT '图片链接',
  product_url  VARCHAR(1024) NULL COMMENT '商品链接',
  create_time  DATETIME DEFAULT CURRENT_TIMESTAMP,
  KEY idx_task (task_id),
  KEY idx_seller (seller_id)
) COMMENT='沃尔玛店铺图片链接明细'
"""

RECORD_PERMISSION = {
    "canBeRecordOper": [],
    "recordScope": "all",
    "conditionScope": "and",
    "specificConditionOptions": [
        {"key": "creator", "condition": "contain", "value": "访问者本人"}
    ],
}


def connect() -> pymysql.Connection:
    with open(CFG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    return pymysql.connect(
        host=cfg["host"],
        user=cfg["user"],
        password=cfg["password"],
        database=cfg["database"],
        charset=cfg.get("charset", "utf8mb4"),
        connect_timeout=8,
        autocommit=True,
    )


def upsert_xtable(cur, table: str, name: str) -> int:
    cur.execute("SELECT table_id FROM t_xtable WHERE introspected_table=%s", (table,))
    row = cur.fetchone()
    if row:
        table_id = row[0]
        cur.execute("UPDATE t_xtable SET table_name=%s WHERE table_id=%s", (name, table_id))
    else:
        cur.execute(
            "INSERT INTO t_xtable (table_name, introspected_catalog, introspected_table) "
            "VALUES (%s, 'yingdao', %s)",
            (name, table),
        )
        table_id = cur.lastrowid
    return table_id


def reset_fields(cur, table_id: int, fields, data_format: dict | None = None) -> None:
    data_format = data_format or {}
    cur.execute("DELETE FROM t_xtable_field WHERE table_id=%s", (table_id,))
    for key, fname, ftype, jtype, pk, nullable, required, hide, batch, order in fields:
        cur.execute(
            "INSERT INTO t_xtable_field "
            "(table_id, field_key, field_name, field_type, jdbc_type, primary_key, nullable, "
            " required, hide, batch_input, display_order, data_format) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (table_id, key, fname, ftype, jtype, pk, nullable, required, hide, batch, order,
             data_format.get(key)),
        )


def field_permissions(fields, addable, editable, internal) -> str:
    items = []
    for idx, (key, *_rest) in enumerate(fields, start=1):
        items.append(
            {
                "fieldName": key,
                "fieldKey": key,
                "canBeRead": key not in internal,
                "canBeAdd": key in addable,
                "canBeEdit": key in editable,
                "primaryKey": key == "id",
                "_X_ROW_KEY": "row_%d" % idx,
            }
        )
    return json.dumps(items, ensure_ascii=False)


def ensure_share(cur, table_id: int, name: str, token: str, perms: str) -> str:
    cur.execute("SELECT share_id FROM t_share WHERE table_id=%s LIMIT 1", (table_id,))
    row = cur.fetchone()
    if row:
        cur.execute(
            "UPDATE t_share SET share_name=%s, share_url=%s, field_permission_details=%s "
            "WHERE share_id=%s",
            (name, token, perms, row[0]),
        )
    else:
        cur.execute(
            "INSERT INTO t_share "
            "(table_id, share_name, share_url, permission_type, table_permission_type, "
            " record_permission_details, field_permission_details, status, remark) "
            "VALUES (%s,%s,%s,NULL,'only_can_be_read',%s,%s,NULL,%s)",
            (
                table_id,
                name,
                token,
                json.dumps(RECORD_PERMISSION, ensure_ascii=False),
                perms,
                "销售填 seller_id，结果自动写回",
            ),
        )
    return token


# ---------------- 任务表 ----------------
TASK_FIELDS = [
    ("id", "编号", 1, 4, 1, 0, None, None, None, 1),
    ("seller_id", "店铺ID", 1, 12, None, 0, 1, None, 1, 2),
    ("status", "状态", 1, 12, None, 0, None, None, None, 3),
    ("product_count", "商品数", 1, 4, None, 0, None, None, None, 4),
    ("image_count", "图片数", 1, 4, None, 0, None, None, None, 5),
    ("download_url", "下载", 6, 12, None, 1, None, None, None, 6),
    ("create_time", "提交时间", 1, 93, None, 1, None, None, None, 7),
    ("error_message", "备注", 1, 12, None, 1, None, None, None, 8),
    ("image_urls", "image_urls", 1, -1, None, 1, None, 1, None, 9),
    ("retry_count", "retry_count", 1, 4, None, 0, None, 1, None, 10),
    ("force_rerun", "force_rerun", 1, -6, None, 0, None, 1, None, 11),
    ("last_update_date", "last_update_date", 1, 93, None, 1, None, 1, None, 12),
]
TASK_ADDABLE = {"id", "seller_id"}
TASK_EDITABLE = {"seller_id"}
TASK_INTERNAL = {"image_urls", "retry_count", "force_rerun", "last_update_date"}
TASK_DATA_FORMAT = {"download_url": "http://files.hitb.pro:20008/d/{seller_id}"}

# ---------------- 链接明细表 ----------------
LINK_FIELDS = [
    ("id", "编号", 1, 4, 1, 0, None, None, None, 1),
    ("seller_id", "店铺ID", 1, 12, None, 0, None, None, None, 2),
    ("image_url", "图片链接", 1, 12, None, 0, None, None, None, 3),
    ("product_url", "商品链接", 1, 12, None, 1, None, None, None, 4),
    ("create_time", "提交时间", 1, 93, None, 1, None, None, None, 5),
    ("task_id", "task_id", 1, 4, None, 0, None, 1, None, 6),
]


def ensure_column(cur, table: str, column: str, ddl: str) -> None:
    cur.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (table, column),
    )
    if cur.fetchone()[0] == 0:
        cur.execute("ALTER TABLE %s ADD COLUMN %s" % (table, ddl))


def main() -> int:
    conn = connect()
    cur = conn.cursor()

    cur.execute(TASK_DDL)
    ensure_column(cur, TASK_TABLE, "download_url",
                  "download_url VARCHAR(512) NULL COMMENT 'Excel下载链接' AFTER image_count")
    task_id = upsert_xtable(cur, TASK_TABLE, "沃尔玛店铺图片下载池")
    reset_fields(cur, task_id, TASK_FIELDS, TASK_DATA_FORMAT)
    ensure_share(
        cur, task_id, "沃尔玛店铺图片下载池", "walmart-store-image-pool",
        field_permissions(TASK_FIELDS, TASK_ADDABLE, TASK_EDITABLE, TASK_INTERNAL),
    )

    cur.execute(LINK_DDL)
    link_id = upsert_xtable(cur, LINK_TABLE, "沃尔玛店铺图片链接明细（内部）")
    reset_fields(cur, link_id, LINK_FIELDS)
    # 明细表不再对外分享（导出改为任务行的下载链接），清掉历史分享
    cur.execute("DELETE FROM t_share WHERE table_id=%s", (link_id,))

    print("task_table_id :", task_id)
    print("task_share    :", SHARE_BASE + "walmart-store-image-pool")
    print("link_table_id :", link_id, "（内部表，不对外）")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
