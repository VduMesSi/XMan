from __future__ import annotations

import copy
from typing import Any


class ConfigError(ValueError):
    pass


def vnext_outbounds(config: dict[str, Any]) -> list[dict[str, Any]]:
    return [outbound for outbound in config.get("outbounds", [])
            if isinstance((outbound.get("settings") or {}).get("vnext"), list)
            and (outbound.get("settings") or {}).get("vnext")]


def build_runtime_config(
    base: dict[str, Any], exit_ip: str, bind_host: str,
    http_port: int, socks_port: int,
    http_user: str, http_password: str, socks_user: str, socks_password: str,
) -> dict[str, Any]:
    """Clone the known-good proxy template; patch vnext IPs and add LAN inbounds."""
    config = copy.deepcopy(base)
    proxy_outbounds = vnext_outbounds(config)
    if not proxy_outbounds:
        raise ConfigError("base config has no VLESS/VMess vnext outbound")
    proxy_tag = proxy_outbounds[0].get("tag")
    if not proxy_tag:
        raise ConfigError("the first vnext outbound must have a tag")
    for outbound in proxy_outbounds:
        for node in outbound["settings"]["vnext"]:
            if not isinstance(node, dict) or not node.get("address"):
                raise ConfigError("invalid vnext node: missing address")
            node["address"] = exit_ip

        # Xray WebSocket transport requires HTTP/1.1. Advertising h2 can make
        # the peer negotiate HTTP/2, which the WebSocket transport cannot parse.
        stream_settings = outbound.get("streamSettings")
        if (isinstance(stream_settings, dict)
                and stream_settings.get("network") == "ws"
                and stream_settings.get("security") == "tls"):
            tls_settings = stream_settings.get("tlsSettings")
            if not isinstance(tls_settings, dict):
                tls_settings = {}
                stream_settings["tlsSettings"] = tls_settings
            tls_settings["alpn"] = ["http/1.1"]

    # Do not carry over workstation-local listeners from the source template.
    inbounds = []
    sniffing = {"enabled": True, "destOverride": ["http", "tls"], "routeOnly": True}
    inbounds.extend([
        {
            "tag": "xman-http", "listen": bind_host, "port": http_port,
            "protocol": "http",
            "settings": {"accounts": [{"user": http_user, "pass": http_password}],
                         "allowTransparent": False},
            "sniffing": copy.deepcopy(sniffing),
        },
        {
            "tag": "xman-socks", "listen": bind_host, "port": socks_port,
            "protocol": "socks",
            "settings": {"auth": "password",
                         "accounts": [{"user": socks_user, "pass": socks_password}], "udp": True},
            "sniffing": copy.deepcopy(sniffing),
        },
    ])
    config["inbounds"] = inbounds
    log_config = config.get("log")
    if not isinstance(log_config, dict):
        log_config = {}
    log_config["loglevel"] = "warning"
    config["log"] = log_config

    tags = {item.get("tag") for item in config.get("outbounds", [])}
    if "direct" not in tags:
        config.setdefault("outbounds", []).append({"tag": "direct", "protocol": "freedom", "settings": {}})
    config["routing"] = {
        "domainStrategy": "IPIfNonMatch",
        "rules": [
            {"type": "field", "domain": ["geosite:cn"], "outboundTag": "direct"},
            {"type": "field", "ip": ["geoip:private", "geoip:cn"], "outboundTag": "direct"},
            {"type": "field", "network": "tcp,udp", "outboundTag": proxy_tag},
        ],
    }
    return config
