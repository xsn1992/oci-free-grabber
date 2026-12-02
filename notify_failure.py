#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""链路/重启失败告警邮件。

只在自动重试全部失败后调用；公开仓库下不打印任何敏感内容，
SMTP 授权码等仍走 GitHub Secrets。

用法：
  python notify_failure.py --subject "标题" --body "正文"

环境变量：MAIL_SMTP_SERVER / MAIL_SMTP_PORT / MAIL_SENDER /
          MAIL_RECEIVER / MAIL_AUTH_CODE
"""

import argparse
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formataddr, formatdate


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--subject", required=True)
    ap.add_argument("--body", required=True)
    a = ap.parse_args()

    server = os.environ.get("MAIL_SMTP_SERVER", "").strip()
    port = int(os.environ.get("MAIL_SMTP_PORT", "465").strip() or 465)
    sender = os.environ.get("MAIL_SENDER", "").strip()
    receiver = os.environ.get("MAIL_RECEIVER", "").strip() or sender
    auth = os.environ.get("MAIL_AUTH_CODE", "").strip()

    missing = [k for k, v in (
        ("MAIL_SMTP_SERVER", server), ("MAIL_SENDER", sender),
        ("MAIL_AUTH_CODE", auth),
    ) if not v]
    if missing:
        print("[X] 缺少邮件配置：{}".format(", ".join(missing)))
        return 1

    msg = EmailMessage()
    msg["Subject"] = a.subject
    msg["From"] = formataddr(("OCI Grabber Alert", sender))
    msg["To"] = receiver
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(a.body)

    print("准备发送告警：{} -> {} | 服务器 {}:{}".format(sender, receiver, server, port))
    print("主题：{}".format(a.subject))
    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(server, port, timeout=45, context=ctx) as s:
                s.login(sender, auth)
                s.send_message(msg)
        else:
            with smtplib.SMTP(server, port, timeout=45) as s:
                s.ehlo()
                s.starttls(context=ctx)
                s.ehlo()
                s.login(sender, auth)
                s.send_message(msg)
    except Exception as err:  # noqa: BLE001
        print("[X] 告警邮件发送失败：{}: {}".format(type(err).__name__, err))
        return 1

    print("[OK] 告警邮件已发出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
