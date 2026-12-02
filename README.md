# Oracle Free ARM Grabber

GitHub Actions 云端托管，每 5 分钟自动尝试创建 Oracle Cloud 新加坡区（`ap-singapore-1`）免费 ARM 实例，
成功后自动发邮件到你的 QQ 邮箱。全程不需要你的电脑开机。

## 一句话原理

`Out of host capacity` 是**可用域没空闲宿主机**，不是账号问题，控制台手点成功率接近 0。
唯一有效的办法是高频调用 API 撞空位——这个仓库就是那个"高频调用器"。

## 仓库文件

| 文件 | 作用 |
| --- | --- |
| `.github/workflows/grab.yml` | 定时工作流（每 5 分钟一轮） |
| `oci_launch_retry.py` | 抢机主脚本，含幂等、锁、分级退出码、成功邮件 |
| `setup_creds.py` | 把**一个** Secret 还原成 OCI 配置 + API 私钥 + 邮箱配置 |
| `bootstrap_vcn.py` | 没有公网子网时自动建 VCN + 网关 + 子网 |
| `keys/free-arm.pub` | **公钥**（可以公开，提交进仓库） |

## 只需配置 1 个 Secret

仓库 `Settings → Secrets and variables → Actions → New repository secret`：

- **Name**：`OCI_BUNDLE_B64`
- **Secret**：粘贴 `OCI_BUNDLE_B64.txt` 里那一整行字符串（约 2900 字符，一次性粘贴即可）

这一行里已经打包了 OCI 的 user / fingerprint / tenancy / region / API 私钥，以及 QQ 邮箱的
SMTP 服务器、端口、发件人、收件人、授权码。**不需要再配 9 个 Secret。**

## SSH 密钥说明（重要）

工作流**复用一把固定密钥**，不再每次生成新的：

- 公钥：`keys/free-arm.pub`，已提交进仓库（公钥不敏感）
- 私钥：`keys/free-arm.key`，**只在你本地**，绝不上传（`.gitignore` 已屏蔽）

这样即使邮件丢了、GitHub 挂了，你手里始终有能登录的私钥。
抢到实例后用：

```bash
chmod 600 keys/free-arm.key
ssh -i keys/free-arm.key ubuntu@<公网IP>
```

## 运行参数

| 项目 | 值 |
| --- | --- |
| 定时 | `*/5 * * * *`（UTC，每 5 分钟） |
| 每轮尝试 | 6 次，间隔 38 秒（约 4.5 分钟，刚好卡在 5 分钟窗口内，不堆积排队） |
| 规格 | `VM.Standard.A1.Flex`，2 OCPU / 12 GB |
| 系统 | Canonical Ubuntu 24.04 |
| 引导卷 | 50 GB / 120 VPU（超高性能） |
| 网络 | 没有公网子网时自动新建 VCN |

## 退出码含义

| 码 | 含义 | 工作流表现 |
| --- | --- | --- |
| 0 | 创建成功，或实例已存在（跳过） | 绿色 |
| 2 | 配置错误（凭据/镜像/子网） | 红色，需排查 |
| 3 | 配额不足（免费额度已用） | 红色，需排查 |
| 4 | 本轮容量不足 | 绿色（正常结果） |

## 部署步骤

1. 新建 **public** 仓库（public 的 Actions 分钟数不限；private 每月仅 2000 分钟，撑不住每 5 分钟一轮）。
2. 推送本目录全部文件，包含 `.github/workflows/grab.yml`。
3. 添加唯一一个 Secret `OCI_BUNDLE_B64`。
4. 打开 `Actions` 标签页，点 `Oracle Free ARM Grabber` → `Run workflow` 手动跑一次，确认日志里出现
   `凭据自检通过` 和 `脚本退出码：4`。之后它会自己每 5 分钟跑。

## 注意事项

1. 公开仓库是安全的：仓库里没有任何密钥，只有公钥和脚本。
2. 日志与 `GITHUB_STEP_SUMMARY` 只输出实例 OCID / 公网 IP，**不输出任何私钥内容**。
3. GitHub 的 `schedule` 在整点附近可能延迟 5–15 分钟，属平台正常现象。
4. 仓库连续 60 天无活动，GitHub 会自动停用定时任务。工作流内置了心跳提交（每 30 天一次）来规避。
5. 120 VPU/GB 可能超出 Always Free 免费档位；若账单异常，把工作流里的 `--boot-vpu 120` 改成 `--boot-vpu 10`。
6. 抢到后建议把工作流停用（Actions 页面右上角 `Disable workflow`），避免继续空跑。
