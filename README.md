# claude-code-workbuddy

让 **Claude Code** 用上 **WorkBuddy AI（国内版）**，并且**保留你原有的后端**（例如火山方舟 Agent Plan）。

装完之后只有一条命令、一份配置：

```text
claude            # 在 Claude Code 里 /model 就能切 WorkBuddy 或原来的模型
```

Claude Code 一次会话只有一个 `ANTHROPIC_BASE_URL`，而 WorkBuddy 只提供 OpenAI Chat Completions。
本项目是一个**本地路由代理**（监听 `127.0.0.1:4318`），按模型名分流：

```text
                        ┌── model 以 wb/ 开头 ──► 翻译成 /v2/chat/completions ──► WorkBuddy
claude ──/v1/messages──►│
                        └── 其它模型 ───────────► 原样透传 ────────────────────► 你的原后端（方舟等）
```

`wb/` 前缀解决了两家模型重名的问题（`deepseek-v4-flash`、`glm-5.3`、`kimi-k2.8-preview` 在两边都有）。

## /model 里有什么

`wbctl integrate` 会把**你账号目录里的全部模型**追加到 Claude Code 的 `modelPicker`，和你原有的模型并列（当前 31 个）：

| 厂商 | `wb/` 模型 |
| --- | --- |
| DeepSeek | `deepseek-v4.1-flash` · `deepseek-v4-flash` · `deepseek-v4-pro` · `deepseek-v3-2-volc` |
| GLM | `glm-5.4` · `glm-5.3` · `glm-5.3-flash` · `glm-5.2` · `glm-5.1` · `glm-5v-turbo` |
| Kimi | `kimi-k3.1-pro` · `kimi-k3-1` · `kimi-k2.8-preview` · `kimi-k2.7` · `kimi-k2.6` · `kimi-k2.5` |
| MiniMax | `minimax-m4` · `minimax-m3.1-flash` · `minimax-m3` |
| 混元 / 其他 | `hy4std` · `hy4flash` · `hy4flash-free` · `space-bunny` · `step-5` · `mimo-v2.6-pro` · `hunyuan-chat` |
| 路由别名 | `auto` · `fast-model` · `balanced-model` · `deep-model` · `default` |

模型表来自账号的真实目录（`GET /console/enterprises/personal/models`），窗口、输出上限和可用的 effort 等级都以目录为准。账号用不了的 id（`hy3`、`hy4-preview`、GLM 4.x、`minimax-m2.5` 等）不会出现在 `/model` 里，避免选了才报 `model_blocked`。

`/model` 里回车保存的选择会成为新会话默认值；`s` 只对当前会话生效。
`wbctl models --probe` 会逐个真实发请求，验证你的账号能不能用。

> 账号套餐变了（降级、活动结束）时，某些模型可能从目录里消失。重跑 `wbctl models --probe` 找出失效的，`wbctl integrate` 会重新对齐。

## 为什么不是简单的协议翻译

直接转发会被网关按指纹拦掉（`11128 Illegal API invocation from an unapproved channel`）。本项目把 opencode 插件 [opencode-workbuddy-connect](https://github.com/leezone/opencode-workbuddy-connect) 里踩过的坑都移植过来了：

| 能力 | 说明 |
| --- | --- |
| 指纹清洗 | Claude Code 系统提示里带 `x-anthropic-billing-header: cc_version=…`、`github.com/anthropics/…` 等固定串，网关按字节黑名单拦截。逐句改写一个词即可放行，指令语义不变 |
| 中立提示兜底 | 万一仍被拦，自动改用中立系统提示重试一次 |
| 工具调用修复 | DeepSeek 系后端会把工具调用吐成 `<｜｜DSML｜｜ calls>` 文本，代理还原成标准 `tool_use`，否则工具永远不会执行 |
| 模型映射 | `--model opus` 这类 Claude 名字自动映射到可用的 WorkBuddy 模型，不再报 `model not allowed` |
| max_tokens 截断 | flash 系列按官方客户端上限截到 16k，避免输出死循环和 400 |
| 思考强度 | Claude Code 的 `thinking.budget_tokens` → 后端的 `reasoning_effort` |
| 图片 | Anthropic `image` 块转成 `image_url`，不再丢图 |
| usage / count_tokens | 回写真实 token 用量；WorkBuddy 模型本地估算，其它模型转发给原后端 |
| 错误映射 | 上游 11102/11128/11140/6004/6021/11115/11101 等映射成 Anthropic 标准错误类型，429/529 让 Claude Code 自己退避重试 |

## 安装

### 方式一：安装脚本（任意 Linux）

```bash
git clone https://github.com/chengdh/claude-code-workbuddy
cd claude-code-workbuddy
./install.sh              # 装到 ~/.local + systemd 用户服务 + 集成进 claude
```

`install.sh` 会：

1. 安装 `wbctl`、`claude-wb` 和代理本体；
2. 备份 `~/.claude/settings.json`；
3. 把原来的 `ANTHROPIC_BASE_URL` / token 收进 `upstream.json`，把 `ANTHROPIC_BASE_URL` 指向本地代理；
4. 往 `modelPicker` 追加 `wb/` 模型；
5. 注册并 `enable --now` systemd 用户服务。

选项：

```bash
./install.sh --no-service    # 只装文件，不碰 systemd
./install.sh --start         # 装完立刻启动
./install.sh --profile-only  # 不碰 ~/.claude，只生成独立 profile（老的 claude-wb 用法）
PREFIX=/usr sudo ./install.sh  # 系统级安装
```

### 方式二：Arch Linux 包

```bash
cd claude-code-workbuddy
makepkg -si
wbctl integrate
```

依赖：`python >= 3.9`、`claude`（claude-code）。仅用标准库，不需要 pip 包。

## 登录

WorkBuddy 没有公开的 API Key，凭据来自浏览器扫码/登录：

```bash
wbctl login
```

它会打印一个 URL，在**任意设备**的浏览器里打开并确认即可。凭据保存在
`~/.config/claude-code-workbuddy/workbuddy-bridge-auth.json`（权限 600），
过期前会自动用 refresh token 续期。

## 使用

```bash
claude                      # 默认模型 = 你原来的默认（方舟），/model 切 WorkBuddy
claude --model wb/glm-5.3   # 直接指定 WorkBuddy 模型
claude --model glm-5.3      # 同名模型 → 走原来的方舟
```

`claude-wb` 仍然可用：集成安装后它等价于 `claude`；`--profile-only` 安装后它走独立 profile。

## 服务管理

```bash
wbctl status          # 凭据、服务、代理、集成状态
wbctl start|stop|restart
wbctl service install # 生成 systemd 用户单元
wbctl service enable  # 开机自启
wbctl service disable
wbctl integrate       # 重写 ~/.claude/settings.json（幂等，arkcli 覆盖后重跑即可）
wbctl deintegrate     # 还原原来的 base URL / token / 模型列表
wbctl doctor          # 一键排障
wbctl models          # /model 里的模型 + 全部可翻译模型
wbctl models --probe  # 逐个发小请求验证账号可用性
wbctl logout
```

没有 systemd 的环境下，`wbctl start/stop` 会退化成 pid 文件方式。

## 配置项

| 环境变量 | 默认 | 作用 |
| --- | --- | --- |
| `WORKBUDDY_BRIDGE_PORT` | `4318` | 本地监听端口 |
| `WORKBUDDY_DEFAULT_MODEL` | `deepseek-v4-flash` | `wb/` 未知模型名的兜底 |
| `WORKBUDDY_MODEL` | 空 | 强制所有 WorkBuddy 请求使用该模型 |
| `WORKBUDDY_REASONING_EFFORT` | 空 | 覆盖 `low/medium/high/xhigh/max` |
| `WORKBUDDY_DEVICE_TOKEN` | 空 | 透传 TuringShield 设备 token（一般不需要） |
| `WORKBUDDY_CONFIG_DIR` | `~/.config/claude-code-workbuddy` | 配置/凭据目录 |
| `WORKBUDDY_NO_SANITIZE` | 空 | `1` 关闭指纹清洗（排障用） |

文件：

| 路径 | 内容 |
| --- | --- |
| `workbuddy-bridge-auth.json` | WorkBuddy 登录凭据 |
| `upstream.json` | 原后端的 base URL + token（透传用），600 |
| `claude-integration.json` | 集成前的原始配置快照，`deintegrate` 用来还原 |

## 排障

**`/model` 里看不到 WorkBuddy 模型** — 配置被别的工具覆盖了：`wbctl integrate`（幂等），然后重启 `claude`。

**`wbctl status` 说 bridge unreachable** — 服务没起：`wbctl service enable` 或 `wbctl start`。

**`not_logged_in`** — `wbctl login`。

**方舟模型报 401/404** — `upstream.json` 里的 token 过期或被换掉；`wbctl deintegrate` 恢复原配置后重新 `wbctl integrate`。

**`channel_refused` / `11128`** — 请求里仍有未清洗的客户端指纹；先 `wbctl doctor`，再考虑 `WORKBUDDY_NO_SANITIZE=0`（默认就是开）。

**`model_blocked` / `11102`** — 该账号没有这个模型；`wbctl models --probe` 看哪些可用。

**`session_dead` / `12153`** — 登录态失效：`wbctl login` 重新登录。

**`prompt_too_long` / `11115`** — 会话超出模型窗口，让 Claude Code compact（`/compact`）或换大窗口模型。

## 安全说明

- 代理只监听 `127.0.0.1`，不对外暴露。
- 凭据和上游 token 存在本机（600），仓库里不含任何凭据。
- 不收集遥测；日志只写 stderr（systemd 下进 journal）。
- 这是把**你自己的 WorkBuddy 账号**接到**你自己的 Claude Code**，计费、限流都按该账号的规则走。

## 卸载

```bash
./uninstall.sh           # 先 deintegrate 还原 ~/.claude，再删文件，保留凭据
./uninstall.sh --purge   # 连凭据一起删
```

Arch 包：`sudo pacman -Rns claude-code-workbuddy`。

## 许可

MIT。协议细节来自 [opencode-workbuddy-connect](https://github.com/leezone/opencode-workbuddy-connect)（MIT），同样以 MIT 发布。
