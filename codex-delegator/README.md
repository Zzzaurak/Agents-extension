# Codex Delegator

Antigravity 插件。通过 PATH 中本机的官方 `codex` CLI 委派编码或只读审查，用中文契约、编号验收和独立复验交付结果。

## 安装

安装 Python 3.10+ 和本机官方 Codex CLI，登录 Codex。桥当前需要支持 `fcntl.flock` 和 POSIX 进程组的环境（macOS、Linux）。用 `npx github:Zzzaurak/Agents-extension install codex-delegator` 安装到 `~/.gemini/config/plugins/`，或用 Antigravity 的 `agy plugin install ./codex-delegator`。可用 `agy plugin validate --strict ./codex-delegator` 验证目标版本的发现状态。npm 安装器支持 `--antigravity-home <path>`、`--dry-run` 和使用同一目标路径的 `uninstall codex-delegator`。

## 会话和工作区

委派前先执行 `status --cwd <项目绝对路径>`。桥读取 `CODEX_HOME`（默认 `~/.codex`）中最新版本的原生 SQLite 及会话名称索引，索引不可用时读取近期 rollout 元数据。用 `read-session --session-id <ID>` 或 `read-session --cwd <项目绝对路径> --latest` 查看最近消息摘录。确认是同一任务后按 ID 续聊，另一个主题开新会话。桥不会使用 `--ephemeral` 或注入代理，用户配置与环境仍能影响目标端点。CLI 版本、登录及各子命令能力由 `status` 动态探测。

默认直接使用现有主工作区。若已经检出项目默认的 `main`，直接在那里工作。显式指定 `--branch <name>` 才会切换，需要新建时再传 `--create-branch`。切换失败会保留用户改动。新的可写任务可显式用 `--worktree`，不能和分支切换或续接一起传。无法识别实际 worktree 时，Git 证据明确标记为不可用。

用 `codex resume <SESSION_ID>` 回到原生会话。CLI 支持时也可用 `codex resume --include-non-interactive` 从列表选择，桌面端可从同一会话存储查看，或由支持的 TUI `/app` 命令打开。

## 权限和证据

`run` 默认 `full`，允许访问当前用户可访问的资源。只读审查使用 `--readonly-task`，提示明确禁止写入，并检查 Git 增量。有硬性沙箱要求时追加 `--sandbox read-only`。事后 Git 检查覆盖 Git 可见变更，不能证明未改动忽略文件、外部目录或已恢复的状态。原生 `review` 使用只读沙箱。续接默认继承桥接记录的沙箱和只读任务标记。直接调用时可指定 `--sandbox`，变更权限前应与任务授权一致。

桥接器会把提示、事件、stderr、补丁和汇报存到 `CODEX_DELEGATOR_STATE_DIR`，默认是 `${XDG_CACHE_HOME:-~/.cache}/codex-delegator`。缓存保留最近 50 次运行，并清理超过 14 天且不在最近 50 次中的已结束运行。卸载不删除缓存或 Codex 原生会话。缓存和原生历史可含项目内容。使用 `--add-dir` 时须另外验收这些目录。Git 对比描述观察范围内的前后差异，并行用户编辑可能混入结果。

[Skill 工作流](skills/codex-delegator/SKILL.md) · [Antigravity 路由](rules/AGENTS.md)
