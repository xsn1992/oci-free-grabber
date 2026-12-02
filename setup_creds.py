#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「一个 Secret」还原成 OCI 配置 + API 私钥 + 邮箱配置。

设计目标：GitHub 网页里只需要粘贴 **1 个** Secret（OCI_BUNDLE_B64），
而不是 9 个。bundle 是一个 base64 编码的 JSON，结构如下：

{
  "oci": {
    "user":        "ocid1.user...",
    "fingerprint": "aa:bb:...",
    "tenancy":     "ocid1.tenancy...",
    "region":      "ap-singapore-1",
    "key_pem":     "-----BEGIN PRIVATE KEY-----\\n..."
  },
  "email": {
    "server":    "smtp.qq.com",
    "port":      465,
    "sender":    "xxx@qq.com",
    "receiver":  "xxx@qq.com",
    "auth_code": "xxxxxxxx"
  }
}

本地调试时也可以不放 Secret，直接放一个 bundle.json 在当前目录。
"""
import base64
import json
import os
import pathlib
import sys

BUNDLE_FILE = pathlib.Path(__file__).with_name("bundle.json")


def fail(msg):
    print("::error::{}".format(msg))
    print(msg, file=sys.stderr)
    sys.exit(1)


def load_bundle():
    raw = os.environ.get("OCI_BUNDLE_B64", "").strip()
    if raw:
        # Secret 里可能被粘贴时带入换行/空格，全部剔除
        raw = "".join(raw.split())
        # 容错：有人可能贴成 data URL 或带换行包裹的 base64
        try:
            text = base64.b64decode(raw, validate=False).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            fail("OCI_BUNDLE_B64 不是合法的 base64：{}".format(exc))
        try:
            return json.loads(text)
        except Exception as exc:  # noqa: BLE001
            fail("OCI_BUNDLE_B64 解码后不是合法 JSON：{}".format(exc))

    if BUNDLE_FILE.exists():
        print("未提供 OCI_BUNDLE_B64，改用本地 {}".format(BUNDLE_FILE.name))
        with open(BUNDLE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)

    fail(
        "缺少 Secret OCI_BUNDLE_B64。请到仓库 Settings → Secrets and variables → "
        "Actions → New repository secret，Name 填 OCI_BUNDLE_B64，"
        "Secret 粘贴 GitHub-Actions-密钥清单.txt 里给出的那一整行字符串。"
    )


def main():
    data = load_bundle()

    oci = data.get("oci") or {}
    missing = [k for k in ("user", "fingerprint", "tenancy", "region", "key_pem") if not oci.get(k)]
    if missing:
        fail("bundle 缺少 OCI 字段：{}".format(", ".join(missing)))

    home = pathlib.Path.home()
    # 允许用 OCI_DIR 指定输出目录，便于本地隔离测试
    oci_dir = pathlib.Path(os.environ.get("OCI_DIR") or (home / ".oci"))
    oci_dir.mkdir(parents=True, exist_ok=True)

    key_path = oci_dir / "oci_api_key.pem"
    key_pem = oci["key_pem"].strip() + "\n"
    key_path.write_text(key_pem, encoding="utf-8")
    try:
        key_path.chmod(0o600)
    except OSError:
        pass

    config_path = oci_dir / "config"
    config_path.write_text(
        "[DEFAULT]\n"
        "user={user}\n"
        "fingerprint={fingerprint}\n"
        "tenancy={tenancy}\n"
        "region={region}\n"
        "key_file={key_file}\n".format(
            user=oci["user"],
            fingerprint=oci["fingerprint"],
            tenancy=oci["tenancy"],
            region=oci["region"],
            key_file=str(key_path),
        ),
        encoding="utf-8",
    )
    try:
        config_path.chmod(0o600)
    except OSError:
        pass

    print("OCI 配置已写入 {}（region={}）".format(config_path, oci["region"]))

    # 邮箱配置通过 GITHUB_ENV 传给后续步骤，避免在命令行里出现明文
    email = data.get("email") or {}
    pairs = {
        "EMAIL_SMTP_SERVER": email.get("server"),
        "EMAIL_SMTP_PORT": email.get("port"),
        "EMAIL_SENDER": email.get("sender"),
        "EMAIL_RECEIVER": email.get("receiver"),
        "EMAIL_AUTH_CODE": email.get("auth_code"),
    }
    github_env = os.environ.get("GITHUB_ENV")
    if github_env and any(v for v in pairs.values()):
        with open(github_env, "a", encoding="utf-8") as fh:
            for name, value in pairs.items():
                if value:
                    fh.write("{}={}\n".format(name, value))
        print("邮箱配置已注入环境变量（{}）".format(email.get("receiver") or "未设置收件人"))
    elif not github_env:
        for name, value in pairs.items():
            if value:
                os.environ[name] = str(value)
        print("本地模式：邮箱配置已注入当前进程环境变量")

    # 自检：确认 API 凭据真的能用
    try:
        import oci  # noqa: PLC0415
    except ImportError:
        print("::warning::未安装 oci SDK，跳过凭据自检")
        return

    try:
        cfg = oci.config.from_file(str(config_path), "DEFAULT")
        oci.config.validate_config(cfg)
        ident = oci.identity.IdentityClient(cfg)
        me = ident.get_user(cfg["user"]).data
        # 公开仓库的 Actions 日志所有人可见，用户 OCID 只打印打码形式
        uid = me.id or ""
        masked_uid = "{}…{}".format(uid[:18], uid[-6:]) if len(uid) > 26 else uid
        print("凭据自检通过：{}（{}）".format(me.name, masked_uid))
        regions = oci.identity.IdentityClient(cfg).list_region_subscriptions(cfg["tenancy"]).data
        print("已订阅区域：{}".format(", ".join(r.region_name for r in regions)))
    except Exception as exc:  # noqa: BLE001
        fail("OCI 凭据自检失败，请检查 user / fingerprint / tenancy / 私钥是否匹配：{}".format(exc))


if __name__ == "__main__":
    main()
