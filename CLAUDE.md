# wp-enhanced agent notes

## Git 约定

- `.scratch/<feature>/` 下的 ticket 状态改动（`Claimed-at`/`状态` 行）是 matt-flow tracker 后端写的元数据：**先提交再合并**，不算业务改动。合并/切分支前看到这类未提交改动，直接提交，别停。
- 提交信息不加任何 Co-authored-by/Attribution 尾注。
- 开工前（新任务/建分支/合并前）：`git fetch` 后用 `git status` 或 `git log HEAD..origin/<branch>` 检查远端是否有新提交，有就先 `git pull --rebase` 同步，避免事后多余的 merge。
- 门禁：`.pre-commit-config.yaml`（py_compile 全量 python 文件）已装 git hook，改动 `src/wpe/` 后 commit 时自动跑。
