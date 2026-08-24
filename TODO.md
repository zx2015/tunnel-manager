# TODO

## 进行中

（无）

## 待办

- [ ] 验证 GitHub 仓库渲染正常（README、config.example.yaml 语法） — 优先级：低

## 已完成

- [x] 代码安全性审计与脱敏 — 2026-08-24
- [x] 创建 `config.example.yaml` 并加入 git — 2026-08-24
- [x] 完善 `.gitignore` 规则（支持 `config.yaml` / `tunnel_manager.log*` / `.claude/`） — 2026-08-24
- [x] 用 `git-filter-repo` 重写全部历史 commit 清理泄漏的真实 IP、私钥路径、用户名 — 2026-08-24
- [x] 改写 origin remote 为 `https://github.com/zx2015/tunnel-manager` — 2026-08-24
- [x] 强制推送到 GitHub 远端 (`git push --force-with-lease origin main`) — 2026-08-24
- [x] 沉淀脱敏经验到 `.learnings/experience/git-history-scrubbing.md` — 2026-08-24
- [x] 应用第 2 轮代码 review 的关键改进（`_probe_tunnel_health`
      异常引发孤儿 SSH 进程 → `_probe_after_connect` 包装层兜底；
      `time.time()` 两次调用产生的 gap → 统一为单次 `reconnected_at`
      时间戳） — commit `cbe3c70` — 2026-08-24
- [x] 重构 `_redact_ssh_command_for_log`：原实现事后扫描已构造好的 argv
      列表、靠"看到 -i/-o 就打码下一个 token"的状态机推断敏感值，在
      `port`/`IdentityFile` 恰好取值为 `'-i'`/`'-o'` 这类未做强类型校验的
      字段上可被绕过导致真实私钥路径泄露（已用对抗性输入实测复现并确认修复
      有效）。改为 `build_ssh_command(..., redact=True)`，在构造命令的同时
      直接替换敏感值，不再依赖事后按位置推断。
      注：原条目里"未脱敏 host/port/forwarding 目标"是有意为之，不是遗漏——
      这些值本来就在 `config.yaml` 里明文存在，脱敏它们不会减少信息泄露面，
      反而会让 INFO 日志失去排障价值（看不出具体是哪个转发/端口的问题），
      故未做为需求实现，如后续有合规/审计层面的强制要求可重新评估。
      — commit `49af402` — 2026-08-24
- [x] 修复测试套件 `test_run_loop.py` 对新退避表逻辑的断言 — 2026-08-24
