# 远程构建双接口：git clone 落盘 + archive 打包上传

## 问题陈述

iOS 插件远程构建目前只有一条链：客户端把构建机当成一台「已配好 git checkout 的机器」，POST `/git_sync` 让它 `fetch + reset --hard`，再 POST `/premake`、`/build`。这带来三个问题：

1. **双端 git 管理**：构建机上要先手动 clone 好仓库，客户端 hook 里要硬编码构建机上的项目根路径（`_proj_root_on_build_agent`），两端各管一半状态。
2. **必须走完整 git 流程**：本地改动要先 commit 且 push 到远端分支，构建机才能 reset 到它——想在 Mac 上试构建两行实验代码，也得走完 commit/push 一整套。
3. **`/git_sync` 请求体里的 `root` 是客户端拼好的绝对路径**，无鉴权的 agent 上存在路径注入面。

## 方案

build-agent 升级为「源管理 + 构建」服务，两条获取构建源的接口并存，由客户端自行选择；premake/build 完全复用现有路由。

### git 链（重设计 `/git_sync`）
客户端只传 `{repo_url, branch}`。构建机把仓库 clone 到自己管理的 `<remote-root>/<repo 顶层名>/` 目录（该目录常驻复用、不参与滚动清理）：首次完整 clone，后续同仓库请求只 fetch + checkout + reset --hard。`root` 字段从请求体中移除，响应返回构建机落盘路径。客户端 hook 里的 `_proj_root_on_build_agent` 常量删除。

### archive 链（新增 `/upload` + `wpe upload` 命令）
客户端 `wpe upload` 把本地工作区打成整仓快照 ZIP（排除 `.git/`、`__pycache__/`、`*.tar.xz`、`.wpe/`），multipart POST 到 `/upload`。构建机在 `<remote-root>/` 下自生成 `remote_YYYYMMDD_HHMMSS` 子目录解包，顺带清理超出保留数的旧目录；响应返回该子目录路径。工作区 dirty 不阻止上传，只打印提示。

### 公共下游（零改动）
`/premake {root}`、`/build {root}` 路由不变，`root` 一律取自 `/git_sync` 或 `/upload` 的返回值。产物回收仍走 ssh+scp。

### 选择方式
hook 模板 `pre_full_pack.py` 顶部一个 `_remote_source = 'git' | 'archive'` 常量选链，两条链的完整示例代码并存于模板中，`wpe init` 随新项目生成、随 wpe 升级更新。

## 用户故事

1. 作为一名音频插件开发者，我想要在客户端一条命令触发 iOS 远程构建（premake + 三配置 build），以便不用登 Mac 手动操作。
2. 作为一名音频插件开发者，我想要把未 commit/未 push 的本地改动直接打包上传到构建机，以便改两行实验代码就能在 Mac 上试构建。
3. 作为一名音频插件开发者，我想要构建接口返回构建机上的工程目录，以便后续 premake/build 都引用同一次落盘，不再手填构建机路径。
4. 作为一名构建机管理员，我想要通过启动参数或配置文件指定构建机的远程构建根目录，以便不用改代码就能换盘/换目录。
5. 作为一名构建机管理员，我想要设置归档目录的保留数量，以便上传目录不会无限膨胀，同时还能回看最近几次构建。
6. 作为一名构建机管理员，我想要 git clone 的目录常驻复用、不参与滚动清理，以便后续构建只走增量 fetch，不重复下载整个仓库。
7. 作为一名 wpe 用户，我想要旧 git 远程构建链保持可用（clone 落盘形态），以便存量流程平滑迁移，不被迫立刻切换 archive。
8. 作为一名 wpe 用户，我想要 hook 模板里两条链的完整示例并存、一个常量切换，以便按项目自行选择方案并看懂每条链的写法。
9. 作为一名 wpe 用户，我想要构建目录名按时间戳可排序，以便排查问题时按名字就能看出构建先后。
10. 作为一名 wpe 维护者，我想要构建子目录名由服务端生成（客户端无法指定落盘路径），以便堵死无鉴权 agent 上的路径注入。
11. 作为一名 wpe 维护者，我想要 `/git_sync` 直接改请求格式不带兼容层，以便 agent 端只有一套目录管理逻辑；版本不匹配时报错信息提示升级 build-agent。
12. 作为一名 wpe 维护者，我想要 dirty 工作区上传时打印一句提示，以便知道这次构建的是未提交实验代码。
13. 作为一名 wpe 用户，我想要 `wpe upload` 失败时（agent 不可达、包超限等）有明确报错，以便区分是本地打包失败还是传输/落盘失败。

## 实现决策

- **build-agent（构建机端服务）**：新增 `/upload` 路由（multipart/form-data，单文件 ZIP 字段）；`/git_sync` 路由请求体改为 `{repo_url, branch}`，实现 clone-or-fetch：按规范化 repo URL（去 `.git` 后缀等）识别同仓库，命中即 fetch + checkout `<branch>` + reset --hard origin/<branch>，未命中则完整 clone 到 `<remote-root>/<repo 顶层名>/`；两条路由响应统一在 `_CommandResult` 上新增 `root` 字段（默认 None，现有 `/premake`、`/build` 不填）。首次 clone 用完整 clone（非 shallow），保证后续可任意切分支。
- **落盘与清理**：`remote-root` 根目录下两种子目录——git 目录（repo 顶层名，常驻不清理）与 archive 目录（`remote_` + 时间戳前缀，upload 时顺带清理：目录名排序后删最旧、超出保留数的）。git 与 archive 子目录靠命名规则（`remote_` 前缀）区分，不混入对方清理逻辑。
- **配置**：build-agent 新增 CLI 参数 `--remote-root`、`--keep`；`GlobalConfig._DEFAULT_CONFIG` 新增键 `remote-build-root`（str）、`remote-build-keep`（int），`wpe config` 子命令免费获得 set/get/list。优先级：CLI 参数 > config.toml > 默认值。`--keep` 默认 3，`--keep 0` 约定为不清理。解析后的 `remote-root` 未设置时报错并提示两处配置途径。
- **客户端 `wpe upload`（别名 `wpe ul`）子命令**：在 wpe 核心新增（非 hook 模板），职责为打整仓快照 ZIP（排除 `.git/`、`__pycache__/`、`*.tar.xz`、`.wpe/`）→ multipart POST 到 agent `/upload` → 打印返回的 root。对 agent 的 HTTP 调用与 `requests` 传输层可打桩。dirty 工作区（`git status --porcelain` 非空）打印提示、不阻止。
- **hook 模板**：`pre_full_pack.py` 顶部新增 `_remote_source` 常量；git 链改为调 `{repo_url, branch}` 新格式并使用返回 root；archive 链为 `wpe upload`（或直接 POST）+ 返回 root；两条链下游一致：root → `/premake` → 循环 `/build` → ssh+scp 回收（回收逻辑不变）。删除 `_proj_root_on_build_agent` 常量。模板随 `wpe init` 生成/升级。
- **兼容性**：`/git_sync` 请求格式直接 break（不兼容老 `{root, branch}` body）；消费方只有 hook 模板，随 wpe 升级走。README 注明客户端模板与 agent 需配套升级；收到老 body 的报错信息带「请升级 build-agent」提示。
- **传输协议**：`/upload` 用 multipart/form-data 传输 ZIP（Flask `request.files` 原生支持），不引入 tar.gz 流式或分块上传；快照排除 `.git/` 后体积通常远低于需要分块的量级。
- **命名**：`_CommandResult` 新字段名 `root`；archive 子目录名格式 `remote_YYYYMMDD_HHMMSS`（本地时间，可按字典序排序即时间序）。

## 测试决策

- **Seam A —— build-agent HTTP API**（agent 端唯一 seam）：Flask test client 打 `/git_sync` 与 `/upload`，断言外部行为：落盘目录布局（git 目录名、archive 时间戳子目录名）、滚动清理只删 archive 超量目录、git 目录不参与清理、响应 `root` 指向落盘目录、同 repo URL 两种写法（带/不带 `.git`）识别为同一仓库。clone/fetch 打桩，不真连远端。
- **Seam B —— `wpe upload` CLI**（客户端唯一 seam）：子命令入口打桩 HTTP 传输，断言快照 ZIP 的排除清单生效、请求形状（multipart、目标 endpoint）、对返回 root 的呈现、dirty 提示文案。不真起 agent。
- **什么是好测试**：只断言目录布局、响应字段、请求形状等外部可观察行为；不断言内部函数调用次序或实现细节。
- **测试先例**：本仓库无 pytest 单测先例（`tests/` 为集成的 fixture 工程），此 seam 定义为测试挂点与判据基线；按当前用户指示，测试实现不在本 feature 交付范围内。

## 范围外

- 产物回传通道改造（仍走 ssh+scp，不走 HTTP）。
- build-agent 鉴权机制（维持现状：无鉴权，README 已声明）。
- `wpe b` 底层 wp.py 在 Mac/iOS 上的 Xcode 调用方式（Wwise SDK 内部，仓库外）。
- 存量用户项目里已被手改过的 hook 模板自动迁移（模板以用户项目内为准，升级 diff 需人工合并）。
- 分块上传、断点续传、包体积限制。
- archive 子目录的远期清理策略（定时线程等，当前只做 upload 时顺带清理）。
- `--keep 0` 之外的保留策略变体（按天数、按总大小）。

## 补充说明

- git 链目录名 = repo URL 顶层名（如 `https://github.com/foo/bar.git` → `bar/`）；同一 remote-root 下 git 目录与 archive 目录靠 `remote_` 前缀区分，天然不冲突。
- `/git_sync` 的 branch 语义沿用现状 reset 语义：每次请求后工作区必定是 `origin/<branch>` 的干净状态，未 push 的构建机本地改动（理论上不会发生，构建机不在此目录开发）会被覆盖。
- 完整 clone 是一次性成本决策：目录常驻复用后，后续每次只走增量 fetch，正符合「减少下载时间」诉求。
- 探索发现的现状事实（非决策）：build-agent 当前无配置文件、无任何文件上传路由；`GlobalConfig` 为带类型默认值的扁平 dict（`wpe/config.toml`），新增键自动获得类型转换与 `wpe config` 管理。
