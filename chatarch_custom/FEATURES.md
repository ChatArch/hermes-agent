# ChatArch 功能兼容清单

本清单用于每次社区同步、相关代码审查、发版和运行更新。维护目标是**社区当前架构 + 必要的 ChatArch 行为差异**，不是保住旧 fork 的每个文件或历史提交。

机器可读定义：[feature_contracts.json](feature_contracts.json)。每项有稳定 ID、真实入口、必须保持的行为以及源码和测试锚点。`fork_paths` / `tests` 是迁移定位线索；移动或拆分实现时必须同步更新。文件存在、符号存在、编译通过均不等于功能验收通过。

## 必须逐项检查

| ID | 能力或策略 | 不允许静默退化的行为 |
| --- | --- | --- |
| `CA-SSH-WORKSPACE` | SSH Mode 远程工作台 | Local/SSH 统一选机与授权；授权累加；终端、文件、代码执行、浏览器和读图遵循同一后端；cwd/env/进程隔离；过期绑定拒绝执行；控制面状态不随 SSH 上传 |
| `CA-SESSION-ISOLATION` | 会话与话题隔离 | 不同 topic、bot、profile 不串线；后台完成/定时/恢复事件保留原话题和回复锚点；未知目标不回退父聊天；旧 worker 不破坏新轮次 |
| `CA-FEISHU-INTERACTIONS` | 飞书原生交互 | 卡片、工具审批、SSH 授权与按钮回调走真实平台路径；保持 app、用户、会话和线程权限；文本回退不能冒称卡片成功 |
| `CA-MEDIA-DELIVERY` | 后端素材与原生媒体 | 明确文件归属，真实取回当前 SSH 目标资源；不偷读同名控制机文件；失败即明确拒绝；图文留在原线程，正文不重复，seed/preview/final 顺序正确 |
| `CA-GATEWAY-WORKFLOW` | 网关工作流命令 | `/t`、`/thread`、`/tpl`、`/template`、`/interrupt`、只读 cron 查看；既有线程重置确认；busy/drain 与普通/活动轮次分发正确 |
| `CA-LOCAL-RESCUE` | 无模型压缩救援 | 仅 `/compress-local`；不调用摘要模型；保留历史/归档/持久化；第三方压缩器未明确支持时拒绝；不改变普通 `/compress` 的意图 |
| `CA-ROUTE-POLICY` | 模型路由策略 | 显式上下文配置优先；保留约定的 Codex 默认和 fallback 节奏；不静默改账户、付费路线或额度边界；配置值不等于后端能力保证 |
| `CA-OPS-DATA` | 数据与服务生命周期 | 备份、原会话/账号保留、holder/supervisor 识别；源码更新与进程重启分开验收；最终版本、PID、渠道与真实入口可核验 |
| `CA-RELEASE` | 发布与安装产物 | ChatArch 发布坐标与官方 canary 分离；使用约定的 tag 发布流程；分别验证 tag、Release、registry 和各平台可下载产物；不混淆 desktop/CLI/最低 OS 支持 |

前六项是产品能力；后三项是产品、运维和分发策略。凭据安全、权限拒绝路径、故障诊断不泄露敏感载荷是横切要求。

## 社区优先的集成方法

1. 固定 fork、社区和候选提交，确认现有 PR 与脏工作归属。
2. 对每个 ID 判断：社区已等价覆盖、需要移植最小差异、需要新的实现边界，还是已获明确授权移除。
3. 优先采用社区的 persistence、profile scope、dispatcher、缓存和进程生命周期架构，再移植用户可见行为。已被等价覆盖的旧实现不重复保留。
4. 平台从核心移到外部插件时，检查锁定版本插件、注册与自动迁移路径。旧 adapter 被删除不代表需求被删除；保留一个不再加载的旧文件也不算兼容。
5. 逐 hunk 处理冲突，不对 gateway/tool/platform/runtime 整文件选择 ours/theirs；保留真实 fork 与社区祖先，不伪造无差异 merge 来掩盖冲突。
6. 历史 CI 过渡豁免、旧架构导入/计数修补、过期 runner 诊断和个人部署配置不自动移植。向社区贡献时按能力拆小 PR，先查已有同主题 PR。

## 验收记录格式

每次同步在 PR 中附下面的逐项记录；源清单保持稳定，具体运行证据属于该候选。

| Feature ID | 社区实现归属 / 移植差异 | 测试命令与实际结果 | 运行验收 | 结论 |
| --- | --- | --- | --- | --- |
| `CA-…` | 模块或锁定插件，必要的行为差异 | exact head/tree、完整文件、通过/失败/跳过 | 必要时平台/服务读回；未做则写明 | 保留 / 已复用社区 / 未验证 / 阻塞 / 经授权变更 |

- **不得将“未验证”写成“保留”。** 缺依赖、平台不匹配、读取失败和运行超时均保留原证据。
- JSON 中的测试是现有回归种子，不保证穷尽每项行为。变更涉及新的入口或生命周期时，补相应行为测试，而不是只更新文件名。
- 高风险项至少经真实 typed command、工具 dispatcher 或平台 adapter 边界验证；内部 helper 测试和 compile-only 不够。
- PR CI 以最终 exact head 为准。源码、GitHub CI、正式发布与线上入口分别验收；一个绿色检查不能代替其他层。
- 不放宽安全/功能检查来制造绿色，不自动缩短完整测试文件或删断言。

## 运行现有回归种子

在已准备好的、与候选匹配的测试环境中，从仓库根执行：

```python
import json
from pathlib import Path
import subprocess

manifest = json.loads(Path("chatarch_custom/feature_contracts.json").read_text())
files = sorted({path for feature in manifest["features"] for path in feature["tests"]})
missing = [path for path in files if not Path(path).is_file()]
if missing:
    raise SystemExit(f"Test ownership moved; update the feature mapping first: {missing}")
subprocess.run(["bash", "scripts/run_tests.sh", "-j", "2", *files], check=True)
```

使用仓库的 canonical runner，不直接把裸 pytest 结果当成完整门禁。若显式设置 `HERMES_PYTHON`，该解释器必须已有 pytest，子进程 `PATH` 也应指向同一工具环境；测试 home/runtime 应与生产隔离。并行 per-file pytest 不能共享一个显式 `--basetemp`。跨平台语义必须由对应原生平台结果支持，平台跳过不能冒称通过。

## 上线前最后检查

- 本次涉及的所有 ID 均有结论，失败/未知项已明确处理。
- PR、合版、发版和部署各自具备当前授权；新版本未复用旧候选的测试或审批。
- 原数据和配置有可用回退点，更新通过原生管理工具和真实 supervisor 完成。
- 新进程实际运行目标版本，渠道恢复并完成用户入口验收；仅 `active` 或一次 HTTP 200 不足以证明业务正常。
