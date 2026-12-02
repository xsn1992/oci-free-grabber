#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""如果账号里没有可用公网子网，自动创建 VCN + Internet 网关 + 公网子网。

设计成幂等：已经有公网子网就直接退出，绝不重复建网络资源。
"""
import os
import sys
import time

import oci
from oci.core.models import (
    CreateInternetGatewayDetails,
    CreateSubnetDetails,
    CreateVcnDetails,
    RouteRuleDetails,
    UpdateRouteTableDetails,
)

WAIT_SECONDS = 60
POLL_INTERVAL = 3


def wait_until(fn, what, timeout=WAIT_SECONDS):
    """等待资源出现（VCN 刚建好时默认路由表/安全列表可能还没同步）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = fn()
        if items:
            return items
        time.sleep(POLL_INTERVAL)
    raise RuntimeError("等待 {} 超时（{} 秒）".format(what, timeout))


def main():
    cfg = oci.config.from_file(os.path.expanduser("~/.oci/config"), "DEFAULT")
    compartment = cfg["tenancy"]
    vnet = oci.core.VirtualNetworkClient(cfg)

    for vcn in vnet.list_vcns(compartment).data:
        subnets = vnet.list_subnets(compartment, vcn_id=vcn.id).data
        public = [
            s for s in subnets
            if not s.prohibit_public_ip_on_vnic and s.lifecycle_state == "AVAILABLE"
        ]
        if public:
            print("已有公网子网：{}（{}/{}）".format(
                public[0].display_name, vcn.display_name, public[0].cidr_block))
            return 0

    print("未发现公网子网，开始创建 VCN")
    vcn = vnet.create_vcn(CreateVcnDetails(
        compartment_id=compartment,
        cidr_block="10.0.0.0/16",
        display_name="oci-free-vcn",
        dns_label="ocifreevcn",
    )).data
    print("VCN 已创建：{}".format(vcn.id))

    route_tables = wait_until(
        lambda: vnet.list_route_tables(compartment, vcn_id=vcn.id).data,
        "默认路由表",
    )
    security_lists = wait_until(
        lambda: vnet.list_security_lists(compartment, vcn_id=vcn.id).data,
        "默认安全列表",
    )

    igw = vnet.create_internet_gateway(CreateInternetGatewayDetails(
        compartment_id=compartment,
        vcn_id=vcn.id,
        is_enabled=True,
        display_name="oci-free-igw",
    )).data
    print("Internet 网关已创建：{}".format(igw.id))

    vnet.update_route_table(
        route_tables[0].id,
        UpdateRouteTableDetails(route_rules=[
            RouteRuleDetails(
                destination="0.0.0.0/0",
                network_entity_id=igw.id,
                destination_type="CIDR_BLOCK",
            )
        ]),
    )
    print("默认路由表已指向 Internet 网关")

    subnet = vnet.create_subnet(CreateSubnetDetails(
        compartment_id=compartment,
        vcn_id=vcn.id,
        cidr_block="10.0.0.0/24",
        display_name="oci-free-public-subnet",
        dns_label="freesubnet",
        route_table_id=route_tables[0].id,
        security_list_ids=[security_lists[0].id],
        prohibit_public_ip_on_vnic=False,
    )).data
    print("已创建公网子网：{}（{}）".format(subnet.display_name, subnet.cidr_block))
    return 0


if __name__ == "__main__":
    sys.exit(main())
