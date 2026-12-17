# PE2.0 实车链路耗时报告

一个入口读取一个或多个实车 ROS1 合并 bag，或按 incident ID 自动下载，生成中文离线 HTML 报告。只支持实车合并 bag；不支持台架 IPC/J6 分包，不统计 PnP。

## 使用

在本目录执行：

```sh
./run.sh /path/to/a_mt.bag
./run.sh /path/to/a.bag /path/to/b.bag
./run.sh 19120C_20261117203239536000
./run.sh /path/to/a.bag 19120C_20261117203318268000
./run.sh --input-list incidents.txt -o results/my-test
```

路径带空格时用引号。清单为 UTF-8 文本，每行一个 bag 路径或 incident ID，支持空行及以 `#` 开头的说明。相对输入路径相对于当前命令目录。输出目录必须是新的运行目录；不覆盖已有 manifest。重复路径、相同内容的 bag 和重叠记录按精确身份去重，冲突会报错。

默认结果写入本工具的 `results/<时间戳>/`，入口最后打印报告绝对路径。入口和资源使用文件夹相对位置，整个文件夹可以移到同一已配置环境的其他位置使用。

当前入口为 `/home/hdz2szh/workspace/python_utils/pe2_latency_report/run.sh`。迁移前的缓存、报告和验收记录仍保留在 `/home/hdz2szh/Downloads/pe2-latency-report-20261118/`；需要复用旧下载时传 `--cache /home/hdz2szh/Downloads/pe2-latency-report-20261118/cache`。新目录默认的 `cache/` 和 `results/` 已由 `.gitignore` 排除。

## 输出

- `report.html`：离线中文报告，手机/桌面可读，无 CDN。
- `SUMMARY.txt`：终端结论、分组指标和失败输入清单。
- `summary.json`：分组统计、完整/部分链账本、debug审计、逐包数据。
- `frames.csv`：去重后的 UNOA/LCC 每帧总耗时。
- `manifest.json`：逐项输入结果、下载关联、原包 SHA256、运行模型/包元数据、脚本版本和校验结果。
- `verification.json`：原 bag 二次读取、timing多重集合、debug payload、原始边界和 HTML 数字核对结果。
- `evidence/`：逐 bag 原始提取、时钟/模型/源帧关联、schema、debug和业务记录。

## 统计口径

UNOA：h110 记录的曝光源戳 → J6 PE 轨迹 port 的 sendChunk 返回。
LCC：同源 MOT/Static/OCC 三路全部 sendChunk 返回，以每帧最晚返回为终点。

表格固定 N / mean / max / p95 / p99，单位 ms、三位小数，nearest-rank。每帧先算耗时再聚合，不累加分位数，不裁剪长尾。模型 Run 是调用入口到返回的 wall time，包含运行时同步，不等于纯 GPU kernel time。

默认显示 FCT 激活态：UNOA NOA=4；LCC Lat=3 且 NOA≠4。FCT按过去的 middleware TX 覆盖曝光至返回全过程，最大年龄/间隔200ms。某链无激活但仍执行时，清楚标注运行参考并保留真实激活数0；缺 FCT 时标注未验证激活的运行参考。

不同车辆、运行模型身份和计时契约分组，不把模型替换混入一个均值。只在独立、唯一的 IPC/J6 session 配对内做完整链关联；含多个候选session的bag保留合格J6端点/本机耗时，但不猜配对或生成混合完整链。

如果同一个bag内同名模型记录了多个运行版本且无法逐帧归属，该输入会明确拒绝，避免把模型更换前后混算；不同bag间的模型差异则自动分组展示。

完整分段只使用打点齐备的集合，其 N 可小于总量 N。缺 trajectory.send 诊断不等于业务漏发；有精确 J6 返回仍保留总量。跨机因果倒置、身份不匹配、clock-invalid 影响对应跨机分段，不伪造端点或平移时钟；独立本机elapsed和合格J6总量分别保留。无倒置不代表已验证物理 PTP 精度。

模型身份来自运行时 debug，包版本元数据另存。当前支持 PR57 `model.*.pre/run/post` 及其八路 ROS slot 契约，并按 native MOT 核对各视图源帧ID/时间戳；未知打点版本可能只提供总量/本机耗时，缺口见sidecar。

## 排除指定时间窗

不自动识别或删除“疑似过温”慢帧。明确排除时提供带时区的 ISO8601 起止时间，按源曝光时间 `[START, END)` 分组；被排除的数据仍保留为独立诊断组。

```sh
./run.sh --input-list inputs.txt \
  --exclude-window '2026-11-17T23:00:00+08:00' '2026-11-18T00:00:00+08:00' \
  --exclude-reason 'GPU过温背景，不参与正常性能统计'
```

可以重复 `--exclude-window`。没有显式参数时不会内置23点规则，不自动去掉启动或长尾。

## Incident 下载与缓存

只读访问现有 J6M yinglong COS bucket。优先使用原始 mtmeta tag，按输入 ID 的小数精度匹配；匹配不到且原始 tag 为空时，才选择覆盖该时间的全部录制窗，并标成 `window_coverage_only`。有 tag 却不匹配时不会靠最近时间猜测。

优先下载同一 package 的 mini.bag，必要topic不全时下载同包 mt.bag。下载元数据和 bag 到 `cache/<packageId>/`，记录对象key、大小和SHA256；缓存复用前重新验证，未验证的同名文件不覆盖。失败下载留下 `.part` 供检查；工具不会自动删除用户数据或清空缓存。可用 `--cache /path/to/cache` 指定另一缓存目录。

下载使用当前进程环境中的 `COS_SECRET_ID` / `COS_SECRET_KEY`，不内置密钥、不从其他机器获取凭据、不要求聊天提供密钥。缺凭据时本地 bag 仍可分析，incident 输入明确列为失败。不输出签名 URL 或密钥。

## 环境

默认解释器：`/home/hdz2szh/workspace/anaconda3/envs/ped/bin/python`。
需要现有 Python 3.10+、ROS1 `rosbag`/`genpy`、`lz4`；incident下载另外需要 `cos-python-sdk-v5`、`curl` 和可用的 Bosch 网络/COS环境。共享bag reader已随目录包含，不依赖 Hermes、KB 或 PE Git checkout。

如另一解释器已具备上述依赖，可直接指定：

```sh
PE2_REPORT_PYTHON=/path/to/prepared/python ./run.sh /path/to/a.bag
```

正常生成报告不需要 Chrome、Playwright、websocket 或图形桌面。交付验收另外使用已有 Chromium 做 DOM/layout 检查。

## 返回码与失败处理

- 0：已对列出的全部输入完成受支持范围统计和自校验；报告中仍可能有缺打点、缺debug等数据缺口，需看覆盖说明。
- 1：部分输入失败，成功输入已有报告，失败项保留在manifest和摘要。
- 2：无有效输入或命令参数/输入错误。
- 3：内部执行/一致性校验失败；保留已写入证据，不把它当成通过的报告。

自校验默认执行，不提供绕过身份或时钟门禁的参数。

## 测试

```sh
/home/hdz2szh/workspace/anaconda3/envs/ped/bin/python -m unittest discover -s tests -v
```

真实单包回归可通过 `PE2_ORACLE` 指向交付验证使用的原始17包证据目录；普通单测不依赖这些大bag。原始交付验收见 `/home/hdz2szh/Downloads/pe2-latency-report-20261118/validation/DELIVERY.json`，迁移校验见同目录的 `migration-verification.json`。
