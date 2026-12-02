#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Oracle Cloud 免费实例「抢机」脚本（定时任务版）
------------------------------------------------------------------
原理：调用官方 OCI SDK 的 LaunchInstance，碰到 "Out of host capacity"
     就隔一段时间重试，抢到容量立刻创建并退出。

特性：
  * 幂等：同 display_name 的实例已存在则直接跳过，不会重复创建烧掉额度
  * 限次：--attempts 控制单次运行最多尝试几次，适合被定时任务反复唤起
  * 留痕：日志追加写入 logs/launch-YYYY-MM-DD.log
  * 每次运行自动生成一把全新的 Ed25519 SSH 密钥，成功后私钥落到工作区
  * 引导卷按 50GB / 120 VPU（超高性能）创建
  * 退出码：0=成功或已存在 / 4=仍然容量不足 / 2=配置或权限错误 / 3=额度用尽

常用命令
  自检（不创建）：
    python oci_launch_retry.py --dry-run
  手动长时间抢：
    python oci_launch_retry.py --attempts 0 --interval 60
  定时任务调用（单次运行约 30 分钟）：
    python oci_launch_retry.py --scheduled
  只要 AMD 微型机（几乎不用抢）：
    python oci_launch_retry.py --shape VM.Standard.E2.1.Micro --no-shape-config
"""

import argparse
import json
import os
import random
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
RESULT_FILE = os.path.join(HERE, "launch_result.json")
LOCK_FILE = os.path.join(HERE, ".launch.lock")
EMAIL_CONFIG_FILE = os.path.join(HERE, "email_config.json")

# 严格匹配「Canonical Ubuntu 24.04」标准镜像，形如：
#   Canonical-Ubuntu-24.04-aarch64-2026.11.05-0
# 刻意排除 -Minimal-、-GPU-、-aarch64-Minimal- 等带后缀的变体。
IMAGE_NAME_RE = re.compile(
    r"^Canonical-Ubuntu-24\.04-aarch64-\d{4}\.\d{2}\.\d{2}-\d+$", re.IGNORECASE
)

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_QUOTA = 3
EXIT_CAPACITY = 4

try:
    import oci
    from oci.core.models import (
        CreateVnicDetails,
        InstanceSourceViaImageDetails,
        LaunchInstanceDetails,
        LaunchInstanceShapeConfigDetails,
    )
    from oci.exceptions import RequestException, ServiceError
except ImportError:
    print("[X] 缺少 oci 库，请先执行：pip install oci")
    sys.exit(2)


def _log_file():
    os.makedirs(LOG_DIR, exist_ok=True)
    return os.path.join(LOG_DIR, "launch-{}.log".format(datetime.now().strftime("%Y-%m-%d")))


def log(msg):
    line = "[{}] {}".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(_log_file(), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def is_capacity_error(err):
    msg = (getattr(err, "message", "") or "").lower()
    code = (getattr(err, "code", "") or "").lower()
    status = getattr(err, "status", 0) or 0
    if "out of host capacity" in msg:
        return True
    if "capacity" in msg and status in (500, 503):
        return True
    if code in ("internalerror", "toomanyrequests") and status in (429, 500, 502, 503, 504):
        return True
    return False


def prepare_ssh_key(args):
    """指定 --ssh-key 时复用固定公钥（推荐，云端跑就靠它）；
    不指定则每轮现场生成一把新密钥。
    """
    if args.ssh_key:
        path = os.path.expanduser(args.ssh_key)
        if not os.path.exists(path):
            log("[X] 找不到指定的公钥：{}".format(path))
            return None, None, None
        with open(path, "r", encoding="utf-8") as fh:
            pub = fh.read().strip()
        # 公钥文件旁边通常就是同名私钥（xxx.pub -> xxx），用来回填邮件/结果
        priv = path[:-4] if path.endswith(".pub") else path
        priv = os.path.abspath(priv) if os.path.exists(priv) else None
        log("[OK] 复用固定公钥：{}".format(os.path.abspath(path)))
        return pub, priv, os.path.abspath(path)

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError:
        log("[X] 缺少 cryptography 库，无法生成 SSH 密钥；请 pip install cryptography")
        return None, None, None

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    priv_path = os.path.join(HERE, "ssh-key-{}.key".format(stamp))
    pub_path = priv_path + ".pub"

    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_ssh = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    )
    with open(priv_path, "wb") as fh:
        fh.write(private_pem)
    with open(pub_path, "wb") as fh:
        fh.write(public_ssh + b"\n")
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass
    log("已生成本轮新 SSH 密钥对：私钥 {} / 公钥 {}".format(
        os.path.basename(priv_path), os.path.basename(pub_path)))
    return public_ssh.decode("utf-8").strip(), priv_path, pub_path


def discover(cfg, args):
    tenancy = cfg["tenancy"]
    compartment = args.compartment_id or tenancy
    identity = oci.identity.IdentityClient(cfg)
    compute = oci.core.ComputeClient(cfg)
    vnet = oci.core.VirtualNetworkClient(cfg)

    ads = [ad.name for ad in identity.list_availability_domains(tenancy).data]
    if not ads:
        raise RuntimeError("该区域没有可用的可用性域")
    ad = args.availability_domain or ads[0]
    if ad not in ads:
        raise RuntimeError("可用性域 {} 不存在，可选：{}".format(ad, ads))
    log("可用性域：{}（本区共 {} 个）".format(ad, len(ads)))

    image_id = args.image_id
    image_name = ""
    if not image_id:
        kwargs = {
            "compartment_id": compartment,
            "shape": args.shape,
            "sort_by": "TIMECREATED",
            "sort_order": "DESC",
        }
        if args.os:
            kwargs["operating_system"] = args.os
        images = compute.list_images(**kwargs).data
        if not images:
            raise RuntimeError("找不到任何 {} 镜像".format(args.os or ""))

        # 与控制台一致：按「操作系统 + 版本」选镜像，不手敲带构建日期的镜像全名。
        # list_images 已按 shape=VM.Standard.A1.Flex 过滤，返回的都是 ARM 可用镜像。
        wanted = (args.os_version or "24.04").strip()
        exact = [
            i for i in images
            if (i.operating_system_version or "").strip() == wanted
            and not re.search(r"minimal|gpu|cloud-init", (i.display_name or ""), re.I)
        ]
        # aarch64 是 CPU 架构标识，不是系统变体。免费 ARM 机型只能用 aarch64 镜像；
        # 不带 aarch64 的 x86 镜像根本不会出现在 A1.Flex 的 list_images 结果里。
        if "A1.Flex" in (args.shape or "") or "aarch64" in (args.shape or "").lower():
            arm = [i for i in exact if "aarch64" in (i.display_name or "").lower()]
            if arm:
                exact = arm
        if not exact:
            sample = ", ".join(i.display_name for i in images[:6])
            raise RuntimeError(
                "找不到标准 {} {} 镜像（已排除 Minimal/GPU/cloud-init 变体）。"
                "候选示例：{}".format(args.os or "Canonical Ubuntu", wanted, sample)
            )
        chosen = exact[0]  # list_images 已按 TIMECREATED 倒序，取最新的标准镜像
        image_id = chosen.id
        image_name = chosen.display_name
        log("镜像选择：操作系统 {} / 版本 {}（与控制台选项一致）".format(
            chosen.operating_system, chosen.operating_system_version))
        log("API 构建名：{}（aarch64=ARM 架构，末尾日期=构建版本，不是系统变体）".format(
            chosen.display_name))
        # 最后一道安全校验：绝不能混入 Minimal/GPU 变体
        if re.search(r"minimal|gpu|cloud-init", chosen.display_name or "", re.I):
            raise RuntimeError("镜像含被排除的变体：{}".format(chosen.display_name))

    subnet_id = args.subnet_id
    if not subnet_id:
        candidates = []
        for vcn in vnet.list_vcns(compartment).data:
            for sn in vnet.list_subnets(compartment, vcn_id=vcn.id).data:
                candidates.append(sn)
        if not candidates:
            raise RuntimeError("账号里没有子网，请先创建 VCN，或用 --subnet-id 指定")
        public = [s for s in candidates if not s.prohibit_public_ip_on_vnic]
        pool = public or candidates
        pool.sort(key=lambda s: (s.availability_domain not in (None, "", ad),))
        subnet_id = pool[0].id
        log("子网：{}（{}）".format(pool[0].display_name, "公网" if public else "私有，无公网 IP"))
    else:
        try:
            sn = vnet.get_subnet(subnet_id).data
            log("子网：{}（{}，由工作流指定）".format(sn.display_name, sn.cidr_block))
        except Exception as exc:  # noqa: BLE001
            log("[!] 查询指定子网信息失败（忽略）：{}".format(exc))

    return {
        "compartment_id": compartment,
        "availability_domain": ad,
        "image_id": image_id,
        "image_name": image_name,
        "subnet_id": subnet_id,
    }


def find_existing(compute, compartment, display_name):
    try:
        items = compute.list_instances(compartment, display_name=display_name).data
    except ServiceError as err:
        log("[!] 查询已有实例失败（忽略）：{}".format(err.message))
        return None
    for inst in items:
        if inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst
    return None


def resolve_extra_key(args):
    """备用固定公钥：邮件投递失败时的兜底登录通道。

    来源优先级：--ssh-key-extra 参数 > 环境变量 SSH_PUBKEY_EXTRA。
    参数值既可以是公钥文本本身，也可以是公钥文件路径。
    """
    raw = (getattr(args, "ssh_key_extra", None) or os.environ.get("SSH_PUBKEY_EXTRA") or "").strip()
    if not raw:
        return ""
    if "\n" not in raw and os.path.exists(os.path.expanduser(raw)):
        raw = open(os.path.expanduser(raw), "r", encoding="utf-8").read().strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    valid = [ln for ln in lines if ln.startswith(("ssh-", "ecdsa-", "sk-"))]
    if not valid:
        log("[!] 备用公钥格式无法识别，已忽略")
        return ""
    log("[OK] 已附加备用固定公钥（{} 个），即使邮件失败也能用本地私钥登录".format(len(valid)))
    return "\n".join(valid)


def build_details(args, info, ssh_pub):
    # 甲骨文 ssh_authorized_keys 支持多行多把公钥，用换行分隔
    # 备用公钥在 main() 里只解析一次，挂在 args 上，避免每次尝试重复打印日志
    keys = [k for k in (ssh_pub, getattr(args, "_extra_key", "")) if k]
    details = dict(
        compartment_id=info["compartment_id"],
        availability_domain=info["availability_domain"],
        display_name=args.display_name,
        shape=args.shape,
        source_details=InstanceSourceViaImageDetails(
            image_id=info["image_id"],
            boot_volume_size_in_gbs=args.boot_volume_gb,
            boot_volume_vpus_per_gb=args.boot_vpu,
        ),
        create_vnic_details=CreateVnicDetails(
            subnet_id=info["subnet_id"],
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": "\n".join(keys)},
    )
    if not args.no_shape_config:
        details["shape_config"] = LaunchInstanceShapeConfigDetails(
            ocpus=args.ocpus,
            memory_in_gbs=args.memory,
        )
    return LaunchInstanceDetails(**details)


def load_previous_result():
    if not os.path.exists(RESULT_FILE):
        return {}
    try:
        with open(RESULT_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def report(compute, vnet, cfg, instance, args, ssh_priv_path=None, ssh_pub_path=None,
           reused=False, info=None):
    if reused and not ssh_priv_path:
        previous = load_previous_result()
        ssh_priv_path = previous.get("ssh_private_key")
        ssh_pub_path = previous.get("ssh_public_key")
    public_ip = ""
    try:
        for att in compute.list_vnic_attachments(cfg["tenancy"], instance_id=instance.id).data:
            vnic = vnet.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                public_ip = vnic.public_ip
                break
    except Exception as exc:  # noqa: BLE001
        log("[!] 查询公网 IP 失败：{}".format(exc))

    log("=" * 62)
    log("{}：{}".format("实例已存在（跳过创建）" if reused else "创建成功", instance.display_name))
    # 公开仓库日志所有人可见：OCID / 公网 IP 只写进结果文件与邮件，不在日志展示
    oid = instance.id or ""
    log("OCID：{}".format("{}…{}".format(oid[:18], oid[-6:]) if len(oid) > 26 else oid))
    log("状态：{}".format(instance.lifecycle_state))
    if public_ip:
        log("公网 IP：已写入结果文件并通过邮件发送（公开日志不展示）")
    if ssh_priv_path:
        log("SSH 私钥：{}".format(ssh_priv_path))
        log("SSH 公钥：{}".format(ssh_pub_path))
        log("登录：ssh -i \"{}\" ubuntu@<公网IP>".format(ssh_priv_path))
    elif public_ip:
        log("登录：ssh -i <本轮生成的私钥> ubuntu@{}".format(public_ip))
    log("=" * 62)

    with open(RESULT_FILE, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "display_name": instance.display_name,
                "id": instance.id,
                "public_ip": public_ip,
                "shape": args.shape,
                "ocpus": None if args.no_shape_config else args.ocpus,
                "memory_gb": None if args.no_shape_config else args.memory,
                "boot_volume_gb": args.boot_volume_gb,
                "boot_volume_vpus_per_gb": args.boot_vpu,
                "region": cfg.get("region"),
                "availability_domain": (info or {}).get("availability_domain"),
                "image_id": (info or {}).get("image_id"),
                "image_name": (info or {}).get("image_name"),
                "subnet_id": (info or {}).get("subnet_id"),
                "ssh_private_key": ssh_priv_path,
                "ssh_public_key": ssh_pub_path,
                "recorded_at": datetime.now().isoformat(timespec="seconds"),
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )
    log("结果已写入 {}".format(RESULT_FILE))

    send_success_email(instance, cfg, public_ip, ssh_priv_path, ssh_pub_path, args, reused=reused)


def load_email_config():
    required = ["EMAIL_SMTP_SERVER", "EMAIL_SMTP_PORT", "EMAIL_SENDER",
                "EMAIL_RECEIVER", "EMAIL_AUTH_CODE"]
    env_cfg = {key: os.environ.get(key) for key in required}
    if all(env_cfg.values()):
        return env_cfg
    if not os.path.exists(EMAIL_CONFIG_FILE):
        return None
    try:
        with open(EMAIL_CONFIG_FILE, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        if all(k in cfg for k in required):
            return cfg
    except Exception as err:  # noqa: BLE001
        log("[!] 读取邮箱配置失败：{}".format(err))
    return None


def send_success_email(instance, cfg, public_ip, ssh_priv_path, ssh_pub_path, args, reused=False):
    config = load_email_config()
    if not config:
        log("[!] 未找到有效的 email_config.json，跳过邮件通知")
        return

    def read_key(path):
        if not path or not os.path.exists(path):
            return "(无)"
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read()
        except Exception as err:  # noqa: BLE001
            return "(读取失败：{})".format(err)

    subject = "{} - {}".format(
        "甲骨文实例已存在" if reused else "甲骨文免费实例抢机成功",
        instance.display_name,
    )
    body = """甲骨文免费实例{}，登录信息如下。

实例名称：{}
实例 OCID：{}
区域：ap-singapore-1
状态：{}
公网 IP：{}
规格：{}{}
引导卷：{} GB / {} VPU
记录时间：{}""".format(
        "已存在" if reused else "创建成功",
        instance.display_name,
        instance.id,
        instance.lifecycle_state,
        public_ip or "(尚未分配到)",
        args.shape,
        "" if args.no_shape_config else " {}C/{}G".format(args.ocpus, args.memory),
        args.boot_volume_gb,
        args.boot_vpu,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    ) + """

私钥路径：{}
{}

登录命令：
ssh -i "<私钥路径>" ubuntu@<公网 IP>

================ 私钥（完整内容） ================
私钥文件：{}
{}

================ 公钥（完整内容） ================
公钥文件：{}
{}

注意：私钥请勿外传。只有与该实例匹配的一对密钥可用于登录。
""".format(
        ssh_priv_path or "(无)",
        read_key(ssh_priv_path),
        ssh_pub_path or "(无)",
        read_key(ssh_pub_path),
    )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config["EMAIL_SENDER"]
    msg["To"] = config["EMAIL_RECEIVER"]
    msg.set_content(body)

    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(
            config["EMAIL_SMTP_SERVER"],
            int(config["EMAIL_SMTP_PORT"]),
            context=context,
            timeout=20,
        ) as smtp:
            smtp.login(config["EMAIL_SENDER"], config["EMAIL_AUTH_CODE"])
            smtp.send_message(msg)
        log("[OK] 成功邮件已发送至 {}".format(config["EMAIL_RECEIVER"]))
    except Exception as err:  # noqa: BLE001
        log("[!] 邮件发送失败（不影响实例创建）：{}".format(err))


def acquire_lock():
    if os.path.exists(LOCK_FILE):
        try:
            age = time.time() - os.path.getmtime(LOCK_FILE)
        except OSError:
            age = 0
        if age < 3600:
            log("[!] 另一个抢机进程正在运行（锁文件 {} 分钟前），本次退出".format(int(age // 60)))
            return False
        log("[!] 锁文件已过期，接管")
    with open(LOCK_FILE, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    return True


def release_lock():
    try:
        os.remove(LOCK_FILE)
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser(description="Oracle 免费实例抢机脚本")
    ap.add_argument("--config", default="~/.oci/config")
    ap.add_argument("--profile", default="DEFAULT")
    ap.add_argument("--shape", default="VM.Standard.A1.Flex")
    ap.add_argument("--ocpus", type=float, default=2)
    ap.add_argument("--memory", type=float, default=12)
    ap.add_argument("--no-shape-config", action="store_true", help="固定规格机型（E2.1.Micro 等）必须加")
    ap.add_argument("--boot-volume-gb", type=int, default=50)
    ap.add_argument("--boot-vpu", type=int, default=120, help="引导卷每 GB 的 VPU 数，默认 120（超高性能）")
    ap.add_argument("--display-name", default="free-arm-1")
    ap.add_argument("--os", default="Canonical Ubuntu")
    ap.add_argument("--os-version", default="24.04")
    ap.add_argument("--ssh-key", default=None, help="指定公钥；不传则每轮自动生成一把新密钥")
    ap.add_argument("--ssh-key-extra", default=None,
                    help="额外注入的固定公钥（文本或文件路径），作为邮件投递失败时的兜底登录通道")
    ap.add_argument("--compartment-id", default=None)
    ap.add_argument("--availability-domain", default=None)
    ap.add_argument("--subnet-id", default=None)
    ap.add_argument("--image-id", default=None)
    ap.add_argument("--interval", type=int, default=60, help="重试间隔秒数")
    ap.add_argument("--attempts", type=int, default=0, help="本次运行最多尝试次数，0=不限")
    ap.add_argument("--max-runtime", type=int, default=0,
                    help="本次运行最长秒数，0=不限；到点以退出码 4 干净退出")
    ap.add_argument("--max-attempts", type=int, default=None, help="同 --attempts（旧参数）")
    ap.add_argument("--scheduled", action="store_true", help="定时任务预设：30 次 x 60 秒")
    ap.add_argument("--dry-run", action="store_true", help="只解析参数，不创建")
    args = ap.parse_args()

    if args.scheduled and not args.attempts:
        args.attempts = 30
    if args.max_attempts is not None:
        args.attempts = args.max_attempts

    config_path = os.path.expanduser(args.config)
    if not os.path.exists(config_path):
        log("[X] 找不到 OCI 配置文件：{}".format(config_path))
        log("    请按方案文档第四节第 2 步生成 API 密钥后再运行")
        return EXIT_CONFIG
    try:
        cfg = oci.config.from_file(config_path, args.profile)
        oci.config.validate_config(cfg)
    except Exception as err:  # noqa: BLE001
        log("[X] 读取 OCI 配置失败：{}".format(err))
        return EXIT_CONFIG

    compute = oci.core.ComputeClient(cfg)
    vnet = oci.core.VirtualNetworkClient(cfg)

    log("区域 {} | 规格 {} | {}C/{}G | 引导卷 {}GB/{}VPU | 名称 {}".format(
        cfg.get("region"),
        args.shape,
        "-" if args.no_shape_config else args.ocpus,
        "-" if args.no_shape_config else args.memory,
        args.boot_volume_gb,
        args.boot_vpu,
        args.display_name,
    ))

    try:
        info = discover(cfg, args)
    except (ServiceError, RuntimeError) as err:
        log("[X] 资源探测失败：{}".format(getattr(err, "message", err)))
        return EXIT_CONFIG

    existing = find_existing(compute, info["compartment_id"], args.display_name)
    if existing:
        report(compute, vnet, cfg, existing, args, reused=True, info=info)
        return EXIT_OK

    if args.dry_run:
        log("干跑结束，参数正常。去掉 --dry-run 即开始抢机。")
        return EXIT_OK

    ssh_pub, ssh_priv_path, ssh_pub_path = prepare_ssh_key(args)
    if not ssh_pub:
        return EXIT_CONFIG

    # 备用固定公钥只解析一次，供后续每次尝试复用
    args._extra_key = resolve_extra_key(args)

    if not acquire_lock():
        return EXIT_OK
    try:
        attempt = 0
        started = time.time()
        deadline = started + args.max_runtime if args.max_runtime else None
        throttled = 0  # 连续被限流（429）的次数，用来温和退避
        while True:
            # 到点就干净退出，保证后续清理步骤（删密钥/发通知）还能执行
            if deadline and time.time() >= deadline:
                log("已达本轮时间上限 {} 秒，本轮结束，等下一轮定时任务".format(args.max_runtime))
                return EXIT_CAPACITY
            attempt += 1
            try:
                resp = compute.launch_instance(build_details(args, info, ssh_pub))
                report(compute, vnet, cfg, resp.data, args,
                       ssh_priv_path=ssh_priv_path, ssh_pub_path=ssh_pub_path, info=info)
                return EXIT_OK
            except ServiceError as err:
                status = getattr(err, "status", 0) or 0
                if status == 429:
                    # 触到 OCI 限流：温和退避（30/45/60 秒封顶），不硬刷也不空耗窗口
                    throttled += 1
                    wait = min(60, 30 + 15 * (throttled - 1))
                    if deadline:
                        wait = min(wait, max(5, int(deadline - time.time())))
                    log("第 {} 次：被限流 429（连续第 {} 次），退避 {} 秒后再试".format(
                        attempt, throttled, wait))
                    if args.attempts and attempt >= args.attempts:
                        log("本次已尝试 {} 次未抢到，等下一轮定时任务".format(attempt))
                        return EXIT_CAPACITY
                    time.sleep(wait + random.randint(0, 5))
                    continue
                throttled = 0
                if is_capacity_error(err):
                    log("第 {} 次：容量不足，稍后重试（已等 {:.0f} 分钟）".format(
                        attempt, (time.time() - started) / 60))
                else:
                    msg = err.message or ""
                    log("第 {} 次：非容量错误，停止。code={} status={} msg={}".format(
                        attempt, err.code, err.status, msg))
                    low = msg.lower()
                    if "limit" in low or "quota" in low:
                        log("  → 免费额度已用满：删旧实例 / 缩小规格 / 检查引导卷是否超 200GB")
                        return EXIT_QUOTA
                    log("  → 检查 API 指纹、私钥路径、OCID 权限")
                    return EXIT_CONFIG
            except RequestException as err:
                log("第 {} 次：网络异常（{}），稍后重试".format(attempt, err))
            except Exception as err:  # noqa: BLE001
                log("第 {} 次：未知异常 {}，稍后重试".format(attempt, err))

            if args.attempts and attempt >= args.attempts:
                log("本次已尝试 {} 次未抢到，等下一轮定时任务".format(attempt))
                return EXIT_CAPACITY
            time.sleep(max(5, int(args.interval * random.uniform(0.85, 1.2))))
    finally:
        release_lock()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("已手动中断")
        sys.exit(130)
