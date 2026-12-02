#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""为抢机任务准备网络，行为对应控制台「创建新虚拟云网络」。

流程：
  1. 已有本脚本管理的 VCN（oci-free-vcn）且有可用公网子网 → 直接复用
  2. 没有 → 新建 VCN + Internet 网关 + 默认路由 + 公网子网（含 SSH 放行）
  3. 建网失败 → 兜底复用账号里任意已有的公网子网，保证抢机不中断

最后一行固定输出 SUBNET_ID=<打码后的 ocid>，完整值写入 .subnet_id 文件供工作流读取。
（仓库是公开的，Actions 日志任何人都能看，因此 OCID 不明文出现在日志里。）
"""
import os
import sys
import time

import oci
from oci.core.models import (
    AddSecurityRuleDetails,
    CreateInternetGatewayDetails,
    CreateSubnetDetails,
    CreateVcnDetails,
    PortRange,
    RouteRule,
    TcpOptions,
    UpdateRouteTableDetails,
)

SUBNET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".subnet_id")


def mask_id(ocid):
    """OCID 打码：只留前缀和后 6 位，避免公开日志暴露租户资源标识。"""
    if not ocid:
        return ""
    if len(ocid) <= 26:
        return ocid
    return "{}…{}".format(ocid[:18], ocid[-6:])


def emit_subnet(subnet):
    """完整子网 OCID 落盘给工作流，日志只打印打码形式。"""
    with open(SUBNET_FILE, "w", encoding="utf-8") as fh:
        fh.write(subnet.id)
    print("SUBNET_ID={}".format(mask_id(subnet.id)))
    print("（完整子网 OCID 已写入 .subnet_id，不在日志展示）")


MANAGED_VCN_NAME = "oci-free-vcn"
VCN_CIDR = "10.88.0.0/16"
SUBNET_CIDR = "10.88.1.0/24"
VCN_DNS = "ocigrabvcn"
SUBNET_DNS = "ocigrabsub"
WAIT_SECONDS = 90
POLL_INTERVAL = 3


def wait_until(fn, what, timeout=WAIT_SECONDS):
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = fn()
        if items:
            return items
        time.sleep(POLL_INTERVAL)
    raise RuntimeError("等待 {} 超时（{} 秒）".format(what, timeout))


def find_public_subnet(vnet, compartment):
    out = []
    for vcn in vnet.list_vcns(compartment).data:
        for sn in vnet.list_subnets(compartment, vcn_id=vcn.id).data:
            if sn.lifecycle_state == "AVAILABLE" and not sn.prohibit_public_ip_on_vnic:
                out.append((vcn, sn))
    return out


def ensure_ssh_ingress(vnet, security_list_id):
    """默认安全列表本来就放行 22 端口，这里再兜一层，避免建完连不上。"""
    try:
        sl = vnet.get_security_list(security_list_id).data
        for rule in sl.ingress_security_rules or []:
            tcp = getattr(rule, "tcp_options", None)
            rng = getattr(tcp, "destination_port_range", None) if tcp else None
            if (
                (rule.protocol or "").upper() == "TCP"
                and getattr(rule, "source", "") == "0.0.0.0/0"
                and rng is not None
                and int(rng.min) <= 22 <= int(rng.max)
            ):
                print("安全列表已放行 22 端口")
                return
        rules = list(sl.ingress_security_rules or [])
        rules.append(AddSecurityRuleDetails(
            direction="INGRESS",
            protocol="6",
            source="0.0.0.0/0",
            source_type="CIDR_BLOCK",
            description="allow ssh",
            tcp_options=TcpOptions(destination_port_range=PortRange(min=22, max=22)),
        ))
        vnet.update_security_list(security_list_id, {"ingress_security_rules": rules})
        print("已为安全列表补充 22 端口放行规则")
    except Exception as exc:  # noqa: BLE001
        print("补充 SSH 放行规则失败（不影响，默认规则通常已放行）：{}".format(exc))


def create_managed_network(vnet, compartment):
    print("未发现本任务专用 VCN，按「创建新虚拟云网络」新建")
    vcn = vnet.create_vcn(CreateVcnDetails(
        compartment_id=compartment,
        cidr_block=VCN_CIDR,
        display_name=MANAGED_VCN_NAME,
        dns_label=VCN_DNS,
    )).data
    print("VCN 已创建：{}（{}）".format(vcn.display_name, vcn.cidr_block))

    route_tables = wait_until(
        lambda: vnet.list_route_tables(compartment, vcn_id=vcn.id).data, "默认路由表")
    security_lists = wait_until(
        lambda: vnet.list_security_lists(compartment, vcn_id=vcn.id).data, "默认安全列表")

    igw = vnet.create_internet_gateway(CreateInternetGatewayDetails(
        compartment_id=compartment,
        vcn_id=vcn.id,
        is_enabled=True,
        display_name="oci-free-igw",
    )).data
    print("Internet 网关已创建")

    vnet.update_route_table(
        route_tables[0].id,
        UpdateRouteTableDetails(route_rules=[
            RouteRule(
                destination="0.0.0.0/0",
                network_entity_id=igw.id,
                destination_type="CIDR_BLOCK",
            )
        ]),
    )
    print("默认路由已指向 Internet 网关")

    subnet = vnet.create_subnet(CreateSubnetDetails(
        compartment_id=compartment,
        vcn_id=vcn.id,
        cidr_block=SUBNET_CIDR,
        display_name="oci-free-public-subnet",
        dns_label=SUBNET_DNS,
        route_table_id=route_tables[0].id,
        security_list_ids=[security_lists[0].id],
        prohibit_public_ip_on_vnic=False,
    )).data
    print("公网子网已创建：{}（{}）".format(subnet.display_name, subnet.cidr_block))
    ensure_ssh_ingress(vnet, security_lists[0].id)
    return subnet


def main():
    cfg = oci.config.from_file(os.path.expanduser("~/.oci/config"), "DEFAULT")
    compartment = cfg["tenancy"]
    vnet = oci.core.VirtualNetworkClient(cfg)

    # 1) 优先复用本任务专用 VCN
    managed = [
        v for v in vnet.list_vcns(compartment).data
        if v.display_name == MANAGED_VCN_NAME and v.lifecycle_state == "AVAILABLE"
    ]
    for vcn in managed:
        subs = [
            s for s in vnet.list_subnets(compartment, vcn_id=vcn.id).data
            if s.lifecycle_state == "AVAILABLE" and not s.prohibit_public_ip_on_vnic
        ]
        if subs:
            print("复用专用 VCN 的公网子网：{}（{}）".format(
                subs[0].display_name, subs[0].cidr_block))
            emit_subnet(subs[0])
            return 0

    # 2) 新建专用网络；失败则兜底复用已有公网子网
    try:
        subnet = create_managed_network(vnet, compartment)
        emit_subnet(subnet)
        return 0
    except Exception as exc:  # noqa: BLE001
        print("新建专用 VCN 失败：{}".format(exc))
        print("改为兜底复用账号里已有的公网子网")
        existing = find_public_subnet(vnet, compartment)
        if not existing:
            print("账号里也没有可用公网子网，无法继续")
            return 2
        vcn, subnet = existing[0]
        print("兜底使用：{}/{}（{}）".format(
            vcn.display_name, subnet.display_name, subnet.cidr_block))
        emit_subnet(subnet)
        return 0


if __name__ == "__main__":
    sys.exit(main())
