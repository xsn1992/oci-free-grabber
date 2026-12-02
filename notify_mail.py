#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抢机成功后的带外投递：把私钥/公钥/实例信息发到指定邮箱。

为什么必须走邮箱而不是 Artifact：
  公开仓库（public）的 Actions Artifact 任何登录用户都能下载，
  私钥放进去等于公开。所以私钥只走 SMTP 邮件这一条带外通道，
  公开仓库里既没有私钥文件，也没有含私钥的日志。

环境变量（全部来自 GitHub Secrets，公开仓库下 Secrets 同样不可见）：
  MAIL_SMTP_SERVER   如 smtp.qq.com
  MAIL_SMTP_PORT     465（SSL）或 587（STARTTLS）
  MAIL_SENDER        发件邮箱
  MAIL_RECEIVER      收件邮箱
  MAIL_AUTH_CODE     邮箱授权码（不是登录密码）
  RESULT_FILE        默认 launch_result.json

安全约定：本脚本任何分支都不打印私钥内容，只打印文件路径与长度。
"""

import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formataddr, formatdate

RESULT_FILE = os.environ.get("RESULT_FILE", "launch_result.json")


def log(msg):
    print(msg, flush=True)


def resolve_path(path, base_dir):
    """把结果文件里的路径解析成真实可读路径。

    依次尝试：原样 -> 相对 base_dir -> 相对当前目录 -> 同目录下取 basename。
    这样无论脚本在哪个工作目录运行，都不会因为相对路径丢掉私钥。
    """
    if not path:
        return ""
    candidates = [
        path,
        os.path.join(base_dir, path),
        os.path.join(os.getcwd(), path),
        os.path.join(base_dir, os.path.basename(path)),
        os.path.join(os.getcwd(), os.path.basename(path)),
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return path


def read_text(path):
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def main():
    server = os.environ.get("MAIL_SMTP_SERVER", "").strip()
    port = int(os.environ.get("MAIL_SMTP_PORT", "465").strip() or 465)
    sender = os.environ.get("MAIL_SENDER", "").strip()
    receiver = os.environ.get("MAIL_RECEIVER", "").strip() or sender
    auth_code = os.environ.get("MAIL_AUTH_CODE", "").strip()

    missing = [k for k, v in (
        ("MAIL_SMTP_SERVER", server),
        ("MAIL_SENDER", sender),
        ("MAIL_AUTH_CODE", auth_code),
    ) if not v]
    if missing:
        log("[X] 缺少邮件配置：{}".format(", ".join(missing)))
        return 1

    if not os.path.exists(RESULT_FILE):
        log("[X] 找不到 {}，说明本轮没有创建实例，无需发信".format(RESULT_FILE))
        return 1

    with open(RESULT_FILE, "r", encoding="utf-8") as fh:
        d = json.load(fh)

    base_dir = os.path.dirname(os.path.abspath(RESULT_FILE))
    priv_path = resolve_path(d.get("ssh_private_key") or "", base_dir)
    pub_path = resolve_path(d.get("ssh_public_key") or "", base_dir)
    priv_text = read_text(priv_path)
    pub_text = read_text(pub_path)

    if not priv_text:
        log("[!] 警告：结果文件里没有可读的私钥路径（{}），邮件将不含私钥".format(priv_path))

    ip = d.get("public_ip") or "<去甲骨文控制台查看>"
    oid = d.get("id") or "-"
    name = d.get("display_name") or "free-arm-1"

    rows = [
        ("实例名称", name),
        ("公网 IP", ip),
        ("OCID", oid),
        ("区域", d.get("region") or "-"),
        ("可用性域", d.get("availability_domain") or "-"),
        ("规格", d.get("shape") or "-"),
        ("CPU / 内存", "{} OCPU / {} GB".format(d.get("ocpus"), d.get("memory_gb"))),
        ("引导卷", "{} GB / {} VPU".format(d.get("boot_volume_gb"),
                                          d.get("boot_volume_vpus_per_gb"))),
        ("镜像", d.get("image_name") or "-"),
        ("子网", d.get("subnet_id") or "-"),
        ("记录时间", d.get("recorded_at") or "-"),
    ]

    body = []
    body.append("甲骨文免费 ARM 实例已创建成功")
    body.append("=" * 46)
    body.append("")
    for label, value in rows:
        body.append("{:<10}{}".format(label, value))
    body.append("")
    body.append("-" * 46)
    body.append("登录方式（Ubuntu 默认用户名 ubuntu）")
    body.append("-" * 46)
    body.append("")
    body.append("1) 把下面的私钥保存为 {}（附件里也有一份）".format(
        os.path.basename(priv_path) or "free-arm.key"))
    body.append("2) chmod 600 {}".format(os.path.basename(priv_path) or "free-arm.key"))
    body.append("3) ssh -i {} ubuntu@{}".format(
        os.path.basename(priv_path) or "free-arm.key", ip))
    body.append("")
    body.append("=" * 46)
    body.append("SSH 私钥（请立即保存，之后不要再外传）")
    body.append("=" * 46)
    body.append("")
    body.append(priv_text.strip() or "（本次未生成私钥，请用你本地保存的固定私钥登录）")
    body.append("")
    body.append("=" * 46)
    body.append("SSH 公钥")
    body.append("=" * 46)
    body.append("")
    body.append(pub_text.strip() or "（无）")
    body.append("")

    msg = EmailMessage()
    msg["Subject"] = "【成功】甲骨文免费 ARM 已抢到 {} ({})".format(name, ip)
    msg["From"] = formataddr(("OCI Grabber", sender))
    msg["To"] = receiver
    msg["Date"] = formatdate(localtime=True)
    msg.set_content("\n".join(body))

    # 私钥作为附件，避免邮件客户端把长行折断导致 ssh 报错
    if priv_text:
        msg.add_attachment(
            priv_text.encode("utf-8"),
            maintype="application",
            subtype="octet-stream",
            filename=os.path.basename(priv_path) or "free-arm.key",
        )
    if pub_text:
        msg.add_attachment(
            pub_text.encode("utf-8"),
            maintype="application",
            subtype="octet-stream",
            filename=(os.path.basename(pub_path) or "free-arm.key") + ".pub",
        )

    log("准备发送：{} -> {} | 服务器 {}:{}".format(sender, receiver, server, port))
    log("私钥来源 {}（{} 字节），公钥来源 {}（{} 字节）".format(
        priv_path or "无", len(priv_text), pub_path or "无", len(pub_text)))

    context = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(server, port, timeout=45, context=context) as s:
                s.login(sender, auth_code)
                s.send_message(msg)
        else:
            with smtplib.SMTP(server, port, timeout=45) as s:
                s.ehlo()
                s.starttls(context=context)
                s.ehlo()
                s.login(sender, auth_code)
                s.send_message(msg)
    except Exception as err:  # noqa: BLE001
        log("[X] 发送失败：{}: {}".format(type(err).__name__, err))
        return 1

    log("[OK] 邮件已发出，收件人 {}".format(receiver))
    return 0


if __name__ == "__main__":
    sys.exit(main())
