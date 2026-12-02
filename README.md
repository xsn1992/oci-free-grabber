# Oracle Free ARM Grabber

GitHub Actions 云端托管，自动尝试创建 Oracle Cloud 新加坡区（`ap-singapore-1`）免费 ARM 实例，
成功后自动发邮件 + 上传 SSH 密钥 Artifact，并**自动停用定时任务**。

## 一句话原理

`Out of host capacity` 是**可用域没空闲宿主机**，不是账号问题，控制台手点成功率接近 0。
唯一有效的办法是高频调用 API 撞空位——这个仓库就是那个"高频调用器"。

## 仓库可见性

**私人（private）**。仓库里本来就没有任何密钥（只有公钥和脚本），
所有凭据放在 Actions Secret `OCI_BUNDLE_B64` 里。

> ⚠️ 额度提示：私人仓库的 Actions 免费额度是 **2000 分钟/月**（公开仓库不限）。
> 因此定时频率按额度设计为**每 2 小时一轮**，每月约 1440 分钟，留出余量。
> 若要恢复「每 5 分钟一轮」的高命中率，必须把仓库改回 public。

## 只需配置 1 个 Secret

`Settings → Secrets and variables → Actions → New repository secret`：

- **Name**：`OCI_BUNDLE_B64`
- **Secret**：`OCI_BUNDLE_B64.txt` 里那一整行（约 2900 字符）

内含 OCI 的 user / fingerprint / tenancy / region / API 私钥，以及 QQ 邮箱 SMTP 五项配置。

## 实例参数（严格按控制台截图）

| 项目 | 值 | 说明 |
| --- | --- | --- |
| 操作系统 | Canonical Ubuntu **24.04** | 镜像名必须严格匹配 `Canonical-Ubuntu-24.04-aarch64-YYYY.MM.DD-N` |
| 排除变体 | Minimal / GPU / cloud-init | 代码里显式过滤，匹配不上就报错退出，绝不将就 |
| 配置 | `VM.Standard.A1.Flex` | 2 核心 OCPU / 12 GB 内存 / 2 Gbps 网络（Always Free） |
| 引导卷 | 50 GB / 120 VPU | = 11250 IOPS、90 MB/s、超高性能 |
| 网络 | 创建新虚拟云网络 | 专用 VCN `oci-free-vcn`（10.88.0.0/16）+ 公网子网 + IGW + 默认路由 + SSH 放行 |
| 实例名 | `free-arm-1` | 幂等键，已存在则直接跳过，绝不重复开机 |

## SSH 密钥策略（每轮新生成）

- 每一轮运行都**现场生成一对全新 Ed25519 密钥**，与控制台「为我生成密钥对」一致
- **没抢到** → 立刻删除本轮密钥，下一轮重新生成，不留垃圾
- **抢到了** → 私钥/公钥打包成 Artifact `free-arm-ssh-key`（保留 90 天），同时随成功邮件发送
- 仓库里始终没有任何私钥

登录：

```bash
chmod 600 ssh-key-*.key
ssh -i ssh-key-*.key ubuntu@<公网IP>
```

## 运行参数

| 项目 | 值 |
| --- | --- |
| 定时 | `17 */2 * * *`（UTC，每 2 小时，偏移到 :17 避开整点高峰） |
| 每轮尝试 | 最多 6 次，间隔 38 秒（带 ±15% 随机抖动） |
| 单轮耗时 | 抓机上限 140 秒，整体约 3.5 分钟（作业超时 8 分钟） |
| 月度用量 | 约 1440 / 2000 分钟 |
| 成功后 | 自动 `gh workflow disable` 停用，不再消耗额度 |

## 退出码含义

| 码 | 含义 | 工作流表现 |
| --- | --- | --- |
| 0 | 创建成功，或实例已存在（跳过） | 绿色 |
| 2 | 配置错误（凭据/镜像/子网） | 红色，需排查 |
| 3 | 配额不足（免费额度已用） | 红色，需排查 |
| 4 | 本轮容量不足 | 绿色（正常结果） |

## 限流与封禁风险

- 每 38 秒一次 `LaunchInstance`，约 **1.6 次/分钟**
- 请求全部走官方 SDK + 签名，属正常 API 调用
- 遇到 HTTP 429 会**温和退避**（30→45→60 秒封顶），绝不硬刷；实测确实会触发 429，属正常节流
- GitHub Actions 出口 IP 是共享且轮换的，不会因为这点频率被针对

结论：**会被节流（429），但不会被封 IP**。收到 429 时脚本自动减速，不会升级为封禁。

## 防「突然停止」

1. 私人仓库额度已按 1440/2000 留足余量，不会月中被掐断
2. 仓库连续 60 天无活动，GitHub 会自动停用定时任务 → 内置心跳提交（每 30 天一次）规避
3. 抢到后**主动**停用（这是预期行为，不是异常）
4. 任何失败都不会自我停用，只有成功才停

## 部署与验证

1. 推送本目录全部文件（含 `.github/workflows/grab.yml`）
2. 添加唯一 Secret `OCI_BUNDLE_B64`
3. `Actions` → `Oracle Free ARM Grabber` → `Run workflow` 手动跑一次
4. 日志里应出现：`镜像：Canonical-Ubuntu-24.04-aarch64-...`、`安全列表已放行 22 端口`、`脚本退出码：4`
