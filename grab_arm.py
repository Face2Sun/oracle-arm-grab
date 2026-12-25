#!/usr/bin/env python3
"""
Oracle Cloud 免费 ARM 机器抢机脚本（Ampere A1.Flex 4 核 24G）

原理：用官方 OCI Python SDK 定时调用 LaunchInstance，
遇到 "Out of host capacity" 就等一会儿重试，直到抢到为止。
凭据只读你本机的 ~/.oci/config 和私钥文件，不经过任何第三方。

使用前先看 README.md 把配置准备好。
"""
import os
import random
import sys
import time
from pathlib import Path

import oci

# ===== 可调参数 =====
OCPUS = 4                 # 免费额度上限 4 核
MEMORY_GB = 24            # 免费额度上限 24G
BOOT_VOLUME_GB = 50       # 引导卷大小（免费额度共 200G，50 够用）
INSTANCE_NAME = "arm-free-4c24g"
UBUNTU_VERSION = "24.04"  # 镜像版本，找不到会自动退到 22.04
RETRY_SECONDS = int(os.environ.get("RETRY_SECONDS", "90"))  # 重试间隔（秒），别调太小
MAX_RUNTIME_SECONDS = int(os.environ.get("MAX_RUNTIME_SECONDS", "0"))  # 0=一直跑；GitHub Actions 用 240
SSH_PUBLIC_KEY_PATH = Path.home() / ".ssh" / "id_ed25519.pub"
# ====================


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def find_image(compute, compartment_id: str) -> str:
    """找 Canonical Ubuntu ARM 镜像，优先新版本。"""
    for version in (UBUNTU_VERSION, "22.04"):
        images = compute.list_images(
            compartment_id=compartment_id,
            operating_system="Canonical Ubuntu",
            operating_system_version=version,
            shape="VM.Standard.A1.Flex",
            sort_by="TIMECREATED",
            sort_order="DESC",
        ).data
        if images:
            log(f"镜像：{images[0].display_name}")
            return images[0].id
    raise SystemExit("没找到 Ubuntu ARM 镜像，检查 region 是否正确。")


def find_subnet(network, compartment_id: str) -> str:
    """找第一个公有子网；没有就提示先用控制台向导建 VCN。"""
    vcns = network.list_vcns(compartment_id=compartment_id).data
    for vcn in vcns:
        subnets = network.list_subnets(
            compartment_id=compartment_id, vcn_id=vcn.id
        ).data
        for subnet in subnets:
            if not subnet.prohibit_public_ip_on_vnic:
                log(f"子网：{subnet.display_name}（VCN: {vcn.display_name}）")
                return subnet.id
    raise SystemExit(
        "没找到公有子网。请先在 Oracle 控制台 Networking → Virtual cloud networks，"
        "用 Start VCN Wizard 建一个带公有子网的 VCN，再回来跑脚本。"
    )


def main() -> None:
    if not SSH_PUBLIC_KEY_PATH.exists():
        raise SystemExit(
            f"没找到 SSH 公钥 {SSH_PUBLIC_KEY_PATH}，先按 README 生成密钥对。"
        )
    ssh_key = SSH_PUBLIC_KEY_PATH.read_text().strip()

    config = oci.config.from_file()  # 读 ~/.oci/config
    oci.config.validate_config(config)
    tenancy_id = config["tenancy"]
    log(f"Region：{config['region']}")

    identity = oci.identity.IdentityClient(config)
    compute = oci.core.ComputeClient(config)
    network = oci.core.VirtualNetworkClient(config)

    ads = identity.list_availability_domains(compartment_id=tenancy_id).data
    ad_names = [ad.name for ad in ads]
    log(f"可用域：{', '.join(ad_names)}")

    image_id = find_image(compute, tenancy_id)
    subnet_id = find_subnet(network, tenancy_id)

    # 已经有同名机器就别重复抢
    existing = compute.list_instances(
        compartment_id=tenancy_id, display_name=INSTANCE_NAME
    ).data
    alive = [i for i in existing if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    if alive:
        log(f"已存在同名实例（{alive[0].lifecycle_state}），不用再抢。")
        return

    attempt = 0
    deadline = time.time() + MAX_RUNTIME_SECONDS if MAX_RUNTIME_SECONDS else None
    while True:
        if deadline and time.time() > deadline:
            log("本轮时间到，还没抢到，下一轮继续。")
            return
        attempt += 1
        for ad in ad_names:
            try:
                details = oci.core.models.LaunchInstanceDetails(
                    compartment_id=tenancy_id,
                    availability_domain=ad,
                    display_name=INSTANCE_NAME,
                    shape="VM.Standard.A1.Flex",
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                        ocpus=OCPUS, memory_in_gbs=MEMORY_GB
                    ),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(
                        source_type="image",
                        image_id=image_id,
                        boot_volume_size_in_gbs=BOOT_VOLUME_GB,
                    ),
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        subnet_id=subnet_id, assign_public_ip=True
                    ),
                    metadata={"ssh_authorized_keys": ssh_key},
                )
                instance = compute.launch_instance(details).data
                log(f"抢到了！实例 ID：{instance.id}")
                log("等它变成 RUNNING 后，在控制台看公网 IP，"
                    "然后把 IP 发给 Simba 建管理面板。")
                return
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "").lower()
                if "out of host capacity" in msg or e.status == 500:
                    log(f"第 {attempt} 轮 {ad}：没容量，继续等…")
                elif e.status == 429:
                    log("被限流了（429），多等一会儿…")
                    time.sleep(300)
                elif "limit" in msg or "quota" in msg:
                    raise SystemExit(f"额度/配额问题，停下检查：{e.message}")
                else:
                    log(f"第 {attempt} 轮 {ad}：{e.status} {e.message}")
        time.sleep(RETRY_SECONDS + random.uniform(0, 30))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\n已停止。")
