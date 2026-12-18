# 公共 CI

本仓只保留 `ci-source.yml`、`ci-web.yml`、`ci-package.yml`。固定产品仓、明确产品 SHA；测试仅按名使用只读部署 Key，检出不保留凭据。不发布、也不上传私有包及密文。

正式派发只在受保护 main 和受信账号下处理。Source 先核对产品范围脚本的测试，再按原 Push 或 PR 事件决定是否需重型回归。Web 验 Push 目标或 PR merge；Designer 验 PR head。单独 summary 只读作业结果，在受保护环境中使用既有 CI 服务凭据，仅调用状态接口写回 Push 目标或 PR merge。手动或取消的运行不得写正式状态。

Source 失败优先对同一 run ID 使用 Re-run failed jobs，只复用同一候选和套件的最近有效分片结果。旧标签和正式记录保留供追溯，不是新链路的常驻调度工具。不要把跳过、未触发或手动运行报成自动测试成功。
