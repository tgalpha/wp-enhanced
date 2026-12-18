Claimed-at: 2026-12-18T09:17:54.349Z
# 04 - wpe upload 客户端命令

**构建什么.** wpe ul 一条命令打整仓快照 ZIP（排除 .git/、__pycache__/、*.tar.xz、.wpe/）POST 到 /upload 并打印返回 root；dirty 工作区打印提示不阻止；报错能区分本地打包失败与传输/落盘失败。

**阻塞于.** 03

**状态.** resolved

- [ ] 快照 ZIP 不含 .git/、__pycache__/、*.tar.xz、.wpe/
- [ ] 上传成功后打印构建机返回的 root
- [ ] dirty 工作区打印提示且不阻止上传
- [ ] agent 不可达或落盘失败时，报错区分本地打包失败与传输/落盘失败
