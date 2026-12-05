# AGENTS.md

## 公共 CI

- 本仓库运行公共标准 Linux/Windows Worker，以及受保护的调度和状态回写。精确检出产品提交，使用只读 SSH 并设置 `persist-credentials: false`；产品测试不得取得跨仓凭据。
- Source 负责完整源码回归；Web、Designer 打包各按自身适用事件。Runtime BuildOnly 为手动验证。发版前检查与私有 Releases 的上传授权分开，不得把构建通过视为发布授权。
- Capture、A18、Stop、SQLite Failure、SQLite Append、Credit 只用于专项排查，按需手动派发。Display 的测试留在 Source，不单独自动派发。不要为了收集诊断信息在日常提交反复跑完整 pytest。
- 区分手动派发、`workflow_run` 自动结算和定时自动发现；未验过真实事件的路由不能写成已经切换。切换前核对原事件范围、Job 结论、准确产品 SHA 状态以及单路回退。
- 普通日志不公开产品源码归档、凭据或私有安装包。清理前核对活动任务、固定版本和回退依赖，保留历史证据。

- Source 范围选择复用产品的 `scripts/ci_scope.py`。Push 必须使用可信的原生 before 到目标 SHA，PR 使用经过核对的 base 与 merge；无法核实或选择器发生变化时跑完整检查。Designer 打包及冻结验证使用同仓 PR head，状态写回原 PR merge SHA；Web 保持原生目标提交。
