from __future__ import annotations

import copy
from typing import Any


class ConfigError(ValueError):
    pass


def vnext_outbounds(config: dict[str, Any]) -> list[dict[str, Any]]:
    found = []
    for outbound in config.get("outbounds", []):
        settings = outbound.get("settings") or {}
        if isinstance(settings.get("vnext"), list) and settings["vnext"]:
            found.append(outbound)
    return found


def build_runtime_config(
    base: dict[str, Any],
    exit_ip: str,
    bind_host: str,
    http_port: int,
    socks_port: int,
    http_user: str,
    http_password: str,
    socks_user: str,
    socks_password: str,
) -> dict[str, Any]:
    """Clone the user's VLESS/VMess template and only replace server addresses.

    TLS, SNI, transport, UUID/alterId, flow, and other outbound settings remain intact.
    """
    config = copy.deepcopy(base)
    proxy_outbounds = vnext_outbounds(config)
    if not proxy_outbounds:
        raise ConfigError("base config has no VLESS/VMess vnext outbound")
    for outbound in proxy_outbounds:
        for node in outbound["settings"]["vnext"]:
            if not isinstance(node, dict) or not node.get("address"):
                raise ConfigError("invalid vnext node: missing address")
            node["address"] = exit_ip

    inbounds = [item for item in config.get("inbounds", [])
                if item.get("tag") not in {"xman-http", "xman-socks"}]
    inbounds.extend([
        {
            "tag": "xman-http", "listen": bind_host, "port": http_port,
            "protocol": "http",
            "settings": {"accounts": [{"user": http_user, "pass": http_password}], "allowTransparent": False},
            "sniffing": {"enabled": True, "destOverride": ["http", "tls"], "routeOnly": True},
        },
        {
            "tag": "xman-socks", "listen": bind_host, "port": socks_port,
            "protocol": "socks",
            "settings": {
                "auth": "password", "accounts": [{"user": socks_user, "pass": socks_password}],
                "udp": True, "ip": "127.0.0.1",
            },
            "sniffing": {"enabled": True, "destOverride": ["http", "tls"], "routeOnly": True},
        },
    ])
    config["inbounds"] = inbounds

    proxy_tag = proxy_outbounds[0].get("tag")
    if not proxy_tag:
        raise ConfigError("the first vnext outbound must have a tag")
    tags = {item.get("tag") for item in config.get("outbounds", [])}
    if "direct" not in tags:
        config.setdefault("outbounds", []).append({"tag": "direct", "protocol": "freedom", "settings": {}})

    routing = config.setdefault("routing", {})
    old_rules = routing.get("rules", [])
    routing["domainStrategy"] = "IPIfNonMatch"
    routing["rules"] = [
        {"type": "field", "domain": ["geosite:cn"], "outboundTag": "direct"},
        {"type": "field", "ip": ["geoip:private", "geoip:cn"], "outboundTag": "direct"},
        *old_rules,
        {"type": "field", "network": "tcp,udp", "outboundTag": proxy_tag},
    ]
    return config
