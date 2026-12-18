Claimed-at: 2026-12-18T09:17:54.343Z
# 01 - build-agent 配置地基：remote-root/keep 参数与 config 键

**构建什么.** wpe config 可管理新键 remote-build-root 与 remote-build-keep；wpe ba 以 --remote-root 与 --keep 启动并按 CLI > config.toml > 默认值解析，未配置时启动报错并提示两种配置途径。

**阻塞于.** 无，可立即开始

**状态.** resolved

- [ ] wpe config 能 get/set/list 新键 remote-build-root 与 remote-build-keep
- [ ] wpe ba 支持 --remote-root 与 --keep 参数，优先级 CLI > config.toml > 默认值
- [ ] --keep 默认 3，--keep 0 表示不清理
- [ ] remote-root 两处都未配置时启动报错，报错信息提示两种配置途径
