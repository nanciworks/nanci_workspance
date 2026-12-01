# nanci_workspance

**南惜Yume** 的单仓库多项目作品集工作空间 · 配套静态展示站：[https://lnxforge.cc](https://lnxforge.cc)

## 作品列表

| 项目 | 简介 | 技术栈 | 目录 |
| :--- | :--- | :--- | :--- |
| **pyss_client** | 极简 Python Shadowsocks (AES-256-CFB) 本地 SOCKS5 TCP 客户端，含端点诊断与本地单元测试 | Python 3 · PyCryptodome · SOCKS5 | [projects/pyss_client](./projects/pyss_client) |
| **walmart-store-scraper** | 沃尔玛（Walmart）店铺商品信息采集工具 | Python | [projects/walmart-store-scraper](./projects/walmart-store-scraper) |

## 新增项目规范

将新项目放入 `projects/<项目名>/` 并包含 `README.md`，博客端运行 `pnpm sync:repos` 即可自动拉取并生成静态作品展览页。
