#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""如果账号里没有可用子网，自动创建 VCN + Internet 网关 + 公网子网。"""
import os
import sys

import oci
from oci.core.models import (
    CreateInternetGatewayDetails,
    CreateRouteRuleDetails,
    CreateSubnetDetails,
    CreateVcnDetails,
    UpdateRouteTableDetails,
)

cfg = oci.config.from_file(os.path.expanduser("~/.oci/config"), "DEFAULT")
compartment = cfg["tenancy"]
vnet = oci.core.VirtualNetworkClient(cfg)

vcns = vnet.list_vcns(compartment).data
for vcn in vcns:
    subnets = vnet.list_subnets(compartment, vcn_id=vcn.id).data
    public = [s for s in subnets if not s.prohibit_public_ip_on_vnic and s.lifecycle_state == "AVAILABLE"]
    if public:
        print("已有公网子网：{}".format(public[0].display_name))
        sys.exit(0)

print("未发现公网子网，开始创建 VCN")
vcn = vnet.create_vcn(CreateVcnDetails(
    compartment_id=compartment,
    cidr_block="10.0.0.0/16",
    display_name="oci-free-vcn",
    dns_label="ocifreevcn",
)).data

security_lists = vnet.list_security_lists(compartment, vcn_id=vcn.id).data
route_tables = vnet.list_route_tables(compartment, vcn_id=vcn.id).data
igw = vnet.create_internet_gateway(CreateInternetGatewayDetails(
    compartment_id=compartment,
    vcn_id=vcn.id,
    is_enabled=True,
    display_name="oci-free-igw",
)).data

vnet.update_route_table(
    route_tables[0].id,
    UpdateRouteTableDetails(route_rules=[
        CreateRouteRuleDetails(
            destination="0.0.0.0/0",
            network_entity_id=igw.id,
            destination_type="CIDR_BLOCK",
        )
    ]),
)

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
print("已创建公网子网：{}".format(subnet.display_name))
