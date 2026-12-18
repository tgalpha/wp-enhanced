Claimed-at: 2026-12-18T09:17:54.345Z
# 02 - /git_sync 重设计：repo_url + agent 端 clone 落盘

**构建什么.** POST {repo_url, branch} 后构建机首次完整 clone 到 <remote-root>/<repo 顶层名>/，同仓库重复请求只 fetch+checkout+reset，响应 _CommandResult 新增 root 字段返回落盘路径；老格式 body 报错并提示升级。

**阻塞于.** 01

**状态.** resolved

- [ ] POST /git_sync 带 repo_url/branch，老格式 body 报错并提示升级 build-agent
- [ ] 首次请求完整 clone 到 <remote-root>/<repo 顶层名>/
- [ ] 重复请求（URL 带与不带 .git）识别为同一仓库，只 fetch + checkout + reset
- [ ] 响应带 root 字段返回落盘路径，现有路由 /premake、/build 行为不变
