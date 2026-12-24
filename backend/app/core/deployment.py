"""部署监听和请求主机配置。"""

import re
from ipaddress import IPv4Address, ip_address, ip_network

from pydantic import Field, IPvAnyAddress, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Deployment(BaseSettings):
    """仅信任显式主机名或 IPv4 地址，不开启通配符。"""

    model_config = SettingsConfigDict(env_prefix="ANYDOOR_", hide_input_in_errors=True)
    bind: IPvAnyAddress = IPv4Address("127.0.0.1")
    port: int = Field(default=8080, ge=1, le=65535)
    allowed_hosts: str = "localhost,127.0.0.1,testserver"

    trusted_proxies: str = ""
    allowed_networks: str = ""
    request_limit_kib: int = Field(default=4096, ge=64, le=16384)

    @field_validator("trusted_proxies")
    @classmethod
    def proxy_addresses(cls, value: str) -> str:
        """只允许部署方明确列出的直连代理地址，禁止通配信任。"""
        if not value.strip():
            return ""
        addresses = [ip_address(item.strip()) for item in value.split(",")]
        if any(address.is_unspecified or address.is_multicast for address in addresses):
            raise ValueError("代理须使用明确的单播地址")
        return ",".join(dict.fromkeys(map(str, addresses)))

    @field_validator("allowed_networks")
    @classmethod
    def networks(cls, value: str) -> str:
        """非空时要求来源地址符合至少一段明确的 CIDR。"""
        if not value.strip():
            return ""
        networks = [ip_network(item.strip(), strict=True) for item in value.split(",")]
        if any(network.prefixlen == 0 for network in networks):
            raise ValueError("请限制来源网段，或留空使用部署网络边界")
        return ",".join(dict.fromkeys(map(str, networks)))

    @field_validator("allowed_hosts")
    @classmethod
    def exact_hosts(cls, value: str) -> str:
        """拒绝空项、端口、路径与模糊匹配。"""
        hosts = [part.strip().lower() for part in value.split(",")]
        label = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
        if any(len(host) > 253 or not all(map(label.fullmatch, host.split("."))) for host in hosts):
            raise ValueError("请提供逗号分隔的精确主机名或 IPv4 地址")
        return ",".join(dict.fromkeys(hosts))
