Claimed-at: 2026-12-18T09:17:54.348Z
# 03 - /upload 路由：multipart ZIP 落盘与滚动清理

**构建什么.** multipart POST ZIP 后 agent 在 <remote-root>/remote_时间戳/ 子目录解包并返回其路径；upload 时顺带清理超出保留数的最旧 archive 目录，git 目录（无 remote_ 前缀）不参与清理。

**阻塞于.** 02

**状态.** resolved


