# 公共 CI

Source 手动交付使用 suite=full、layout=auto。默认对支持的产品使用七组，旧版和 layout=legacy6 保留六组。仅手动 full 可按产品声明选择 layout=weighted11 试跑 Windows 七组和 Linux 四组，或用 layout=balanced7 退回七组。切换布局须另开完整运行并保留原始结果。

开发反馈可手动传 suite=quick 和 base_sha，缺基线走原 full。禁止用快速结果、单例复验、计时附件或 Web 输入预检替代正式报告。修改矩阵时同步核对产品脚本声明、固定分组、实际作业和覆盖审计。

本仓保留 `ci-source.yml`、`ci-web.yml`、`ci-package.yml` 三个入口，验证由人手动触发。Source 与验包填写产品 SHA。Web 单填 web_sha 跑 Linux 和 Windows full，追加 product_sha 联验 Windows 软件 Runtime。单填产品提交按配对或完整旧版配方执行。
独立组使用仅限 main 的 emo-web-source-direct-readonly 环境。Web 和 SDK 标签共用 Web 私仓只读部署 Key，联合组在产品只读环境按仓使用对应 Key。检出不保留凭据，校验锁定摘要后离线同步。禁止上传私有包、未处理的原始输出或整个工作目录。

公开失败诊断允许显示真实测试名和参数、相对路径、错误行、断言差异、相关调用栈、阶段、工具版本和复验命令。只处理本次测试所需内容，排除凭据、私钥和现场数据。source-diagnostics-* 仅用于定位，不能进入匿名 source-shard-* 覆盖审计。手动运行前按实际输入核对在跑与等效的成功结果，记录产品和工作流 SHA、链接、尝试号及实跑或沿用的来源。

正式派发只在受保护 main 和受信账号下处理。Source 先核对产品范围脚本的测试，再按原 Push 或 PR 事件决定是否需重型回归。Web 验 Push 目标或 PR merge；Designer 验 PR head。单独 summary 只读作业结果，在受保护环境中使用既有 CI 服务凭据，仅调用状态接口写回 Push 目标或 PR merge。手动或取消的运行不得写正式状态。

Source 补跑前先保存失败证据并确认原因。相同候选和工作流优先在同一 run ID 使用 Re-run failed jobs。只接受同一套件各组最近一次真实执行的报告，不能用旧成功替代新失败或缺件。工作流或产品变更后按新提交手动运行。跳过、未触发与实际通过分开记录。
