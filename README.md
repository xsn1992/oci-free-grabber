# Oracle Free ARM Grabber

GitHub Actions 云端托管，自动尝试创建 Oracle Cloud 新加坡区（`ap-singapore-1`）免费 ARM 实例。
成功后把 **SSH 私钥 + 公钥 + 实例信息发到指定邮箱**，并**自动停用定时任务**。

## 一句话原理

`Out of host capacity` 是**可用域没空闲宿主机**，不是账号问题，控制台手点成功率接近 0。
唯一有效的办法是高频调用 API 撞空位——这个仓库就是那个"高频调用器"。

## 仓库可见性：public（公开）

选公开不是为了炫，是为了**不限分钟数**。GitHub 官方计费文档原文：

> The following usage remains free independently and does not reduce the included compute usage:
> **Standard GitHub-hosted runners in public repositories.**
> （Larger runners are billed for public repositories.）

也就是说 `runs-on: ubuntu-latest`（标准 runner）在公开仓库里**不消耗每月额度**，
而私人仓库只有 2000 分钟/月，撑不住高频轮询。

公开不等于泄密，因为：

| 敏感项 | 存放位置 | 公开仓库下是否可见 |
| --- | --- | --- |
| OCI API 私钥 / tenancy / user | Actions Secret `OCI_BUNDLE_B64` | ❌ 不可见，日志自动打码 |
| 邮箱授权码 | Actions Secret `MAIL_AUTH_CODE` | ❌ 不可见 |
| 备用固定公钥 | Actions Secret `SSH_PUBKEY_EXTRA` | ❌ 不可见（公钥本身也不敏感） |
| **每轮 SSH 私钥** | **只走邮件**，不进仓库、不进 Artifact | ❌ 不可见 |
| 实例公网 IP / OCID | 只在邮件与甲骨文控制台 | ❌ 不在仓库展示 |

> ⚠️ 关键点：**公开仓库的 Actions Artifact 任何登录用户都能下载**，
> 所以私钥绝不能放 Artifact。本项目已彻底移除 Artifact 上传，改为 SMTP 邮件投递。

## 需要配置的 Secrets（5+1 个）

`Settings → Secrets and variables → Actions → New repository secret`：

| Name | 值 |
| --- | --- |
| `OCI_BUNDLE_B64` | `OCI_BUNDLE_B64.txt` 里那一整行（约 2900 字符，含 OCI 全部凭据） |
| `MAIL_SMTP_SERVER` | `smtp.qq.com` |
| `MAIL_SMTP_PORT` | `465` |
| `MAIL_SENDER` | 发件邮箱 |
| `MAIL_RECEIVER` | 收件邮箱 |
| `MAIL_AUTH_CODE` | 邮箱**授权码**（不是登录密码） |
| `SSH_PUBKEY_EXTRA` | 备用固定公钥一行（如 `ssh-ed25519 AAAA... free-arm`），私钥留在你本地 |

`SSH_PUBKEY_EXTRA` 是**兜底登录通道**：万一邮件没收到，用你本地保存的对应私钥依然能登录。

## 实例参数（严格按控制台截图）

| 项目 | 值 | 说明 |
| --- | --- | --- |
| 操作系统 | Canonical Ubuntu **24.04** | 镜像名必须严格匹配 `Canonical-Ubuntu-24.04-aarch64-YYYY.MM.DD-N` |
| 排除变体 | Minimal / GPU / cloud-init / 任何后缀 | 正则 `^Canonical-Ubuntu-24\.04-aarch64-\d{4}\.\d{2}\.\d{2}-\d+$` 全串锚定，匹配不上就报错退出 |
| 配置 | `VM.Standard.A1.Flex` | 2 OCPU / 12 GB 内存（Always Free 上限） |
| 引导卷 | 50 GB / 120 VPU | = 超高性能档，`boot_volume_vpus_per_gb=120` |
| 网络 | 创建新虚拟云网络 | 专用 VCN `oci-free-vcn`（10.88.0.0/16）+ 公网子网 + IGW + `0.0.0.0/0` 路由 + 放行 22 端口 |
| 公网 IP | 自动分配 | `assign_public_ip=True` |
| 实例名 | `free-arm-1` | 幂等键，已存在则直接跳过，绝不重复开机 |

## SSH 密钥策略（每轮新生成 + 邮件投递）

- 每一轮运行都**现场生成一对全新 Ed25519 密钥**，与控制台「为我生成密钥对」一致
- **没抢到** → 立刻删除本轮密钥，下一轮重新生成，不留垃圾
- **抢到了** → 私钥 + 公钥（正文内联 + 附件双份）立即发到 `MAIL_RECEIVER`
- 同时把 `SSH_PUBKEY_EXTRA` 一起注入实例，形成双保险
- 仓库与 Artifact 里始终没有任何私钥

登录：

```bash
chmod 600 ssh-key-xxx.key
ssh -i ssh-key-xxx.key ubuntu@<公网IP>
```

## 运行参数

| 项目 | 值 |
| --- | --- |
| 定时 | `4-54/10 * * * *`（UTC，每 10 分钟，偏移到 :04/:14/… 避开整点调度高峰） |
| 每轮尝试 | 最多 9 次，间隔 65 秒（带 ±15% 随机抖动） |
| 单轮耗时 | 抓机上限 540 秒，整体约 10 分钟（作业超时 12 分钟） |
| 覆盖率 | 9/10 = 90%+，约 1150 次有效 `LaunchInstance`/天 |
| 计费 | 公开仓库标准 runner，**0 分钟额度消耗** |
| 成功后 | 自动 `gh workflow disable` 停用，不再重复创建 |

> 间隔为什么是 65 秒而不是 30 秒：实测甲骨文对 `LaunchInstance` 的限流约 **1 次/分钟**。
> 间隔 30 秒时一轮 14 次尝试里有 8 次被 429 挡掉（日志实测），等于一半请求白费；
> 间隔 65 秒后每次基本都是有效请求，同样的时间能问到更多次真实容量。

## 退出码含义

| 码 | 含义 | 工作流表现 |
| --- | --- | --- |
| 0 | 创建成功，或实例已存在（跳过） | 绿色 |
| 2 | 配置错误（凭据/镜像/子网） | 红色，需排查 |
| 3 | 配额不足（免费额度已用） | 红色，需排查 |
| 4 | 本轮容量不足 | 绿色（正常结果） |

## 限流与封禁风险

- 每 30 秒一次 `LaunchInstance`，约 **2 次/分钟**
- 请求全部走官方 SDK + 请求签名，属正常 API 调用，不是爬虫
- 遇到 HTTP 429 会**温和退避**（30→45→60 秒封顶），绝不硬刷；实测确实会触发 429，属正常节流
- GitHub Actions 出口 IP 是共享且轮换的，不会因为这点频率被针对

结论：**会被节流（429），但不会被封 IP**。收到 429 时脚本自动减速，不会升级为封禁。

## 防「突然停止」

1. 公开仓库不限分钟数，不存在"月中额度用尽被掐断"
2. 仓库连续 60 天无活动，GitHub 会自动停用定时任务 → 内置心跳提交（每 30 天一次）规避
3. 抢到后**主动**停用（这是预期行为，不是异常）
4. 任何失败都不会自我停用，只有成功才停
5. `concurrency` 串行化，上一轮没跑完下一轮排队，不会互相打断

## 部署与验证

1. 推送本目录全部文件（含 `.github/workflows/grab.yml`）
2. 配置上表 7 个 Secrets
3. 仓库设为 public
4. `Actions` → `Oracle Free ARM Grabber` → `Run workflow` 手动跑一次
5. 日志里应出现：`镜像：Canonical-Ubuntu-24.04-aarch64-...`、`已附加备用固定公钥`、`脚本退出码：4`
