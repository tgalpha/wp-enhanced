Claimed-at: 2026-12-18T09:17:54.351Z
# 05 - hook 模板双链与文档更新

**构建什么.** wpe init 生成的 pre_full_pack.py 顶部以 _remote_source 常量选链，git 链与 archive 链完整示例并存；git 链改用新请求格式并消费返回 root，_proj_root_on_build_agent 删除；README 更新双接口用法与版本配套要求。

**阻塞于.** 02, 03, 04

**状态.** resolved

- [ ] wpe init 生成的 pre_full_pack.py 含 _remote_source 常量与两条链完整示例
- [ ] git 链调用新 {repo_url, branch} 格式并消费返回 root
- [ ] _proj_root_on_build_agent 常量已删除
- [ ] README 更新双接口用法与 agent 版本配套要求
