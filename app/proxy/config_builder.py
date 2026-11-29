from __future__ import annotations

import copy
from typing import Any


class ConfigError(ValueError):
    pass


def proxy_outbounds(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Find flat VLESS outbounds and legacy VLESS/VMess vnext outbounds."""
    outbounds = config.get("outbounds", [])
    if not isinstance(outbounds, list):
        return []

    found: list[dict[str, Any]] = []
    for outbound in outbounds:
        if not isinstance(outbound, dict):
            continue
        settings = outbound.get("settings")
        if not isinstance(settings, dict):
            continue

        # Current Xray VLESS format: connection parameters live directly in
        # settings instead of settings.vnext[0].
        flat_vless = (
            outbound.get("protocol") == "vless"
            and isinstance(settings.get("address"), str)
            and bool(settings["address"].strip())
        )
        # Keep existing VMess and older VLESS templates working during migration.
        legacy_vnext = isinstance(settings.get("vnext"), list) and bool(settings["vnext"])
        if flat_vless or legacy_vnext:
            found.append(outbound)
    return found


def build_probe_config(runtime: dict[str, Any], first_proxy_tag: str) -> dict[str, Any]:
    """Create a temporary config whose XMan HTTP/SOCKS traffic can only use the first proxy node."""
    config = copy.deepcopy(runtime)
    proxy_items = proxy_outbounds(config)
    tags = [str(item.get("tag", "")) for item in proxy_items]
    if not tags or first_proxy_tag != tags[0]:
        raise ConfigError("probe target must be the first proxy outbound in template order")

    # Keep the first proxy outbound and every non-proxy outbound (direct, block,
    # DNS, etc.). Remove the remaining proxy nodes and all balancer definitions.
    config["outbounds"] = [
        item for item in config.get("outbounds", [])
        if not (isinstance(item, dict) and item in proxy_items and item.get("tag") != first_proxy_tag)
    ]
    routing = config.get("routing")
    if not isinstance(routing, dict):
        routing = {}
        config["routing"] = routing
    rules = routing.get("rules", [])
    if not isinstance(rules, list):
        raise ConfigError("routing.rules must be an array")
    rewritten = []
    for raw_rule in rules:
        if not isinstance(raw_rule, dict):
            rewritten.append(raw_rule)
            continue
        rule = copy.deepcopy(raw_rule)
        if rule.get("balancerTag"):
            rule.pop("balancerTag", None)
            rule["outboundTag"] = first_proxy_tag
        elif rule.get("outboundTag") in tags:
            rule["outboundTag"] = first_proxy_tag
        rewritten.append(rule)

    # This rule is deliberately first so previous domain/IP rules cannot send
    # the verification CONNECT through another outbound or a balancer.
    rewritten.insert(0, {
        "type": "field",
        "inboundTag": ["xman-http", "xman-socks"],
        "outboundTag": first_proxy_tag,
    })
    routing["rules"] = rewritten
    routing.pop("balancers", None)
    return config


def build_runtime_config(
    base: dict[str, Any], exit_ip: str, bind_host: str,
    http_port: int, socks_port: int,
    http_user: str, http_password: str, domain: str | None = None,
    domain_by_tag: dict[str, str] | None = None,
    balancer_tag: str | None = None,
    balancer_selector: list[str] | None = None,
    ip_by_tag: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Clone the template, patch its proxy address/domain, and add LAN inbounds."""
    config = copy.deepcopy(base)
    proxy_items = proxy_outbounds(config)
    if not proxy_items:
        raise ConfigError("base config has no supported flat VLESS or legacy vnext outbound")

    if ip_by_tag is not None:
        tags = [str(item.get("tag", "")) for item in proxy_items]
        if any(not tag for tag in tags) or len(set(tags)) != len(tags):
            raise ConfigError("per-node IP allocation requires unique non-empty proxy outbound tags")
        if set(ip_by_tag) != set(tags):
            raise ConfigError("ip_by_tag must contain exactly one IP for every proxy outbound tag")
        values = [str(ip_by_tag[tag]).strip() for tag in tags]
        if any(not value for value in values) or len(set(values)) != len(values):
            raise ConfigError("every proxy outbound must receive a distinct non-empty IP address")

    proxy_tag = proxy_items[0].get("tag")
    if not proxy_tag:
        raise ConfigError("the first proxy outbound must have a tag")

    for outbound in proxy_items:
        settings = outbound["settings"]
        stream_settings = outbound.get("streamSettings")
        if isinstance(stream_settings, dict):
            network = stream_settings.get("network")
            if network in ("xhttp", "splithttp"):
                xhttp_settings = stream_settings.get("xhttpSettings")
                if not isinstance(xhttp_settings, dict):
                    raise ConfigError(f"{network} outbound requires streamSettings.xhttpSettings")
                for field in ("path", "host", "mode"):
                    value = xhttp_settings.get(field)
                    if value is not None and not isinstance(value, str):
                        raise ConfigError(f"xhttpSettings.{field} must be a string")
        outbound_domain = (domain_by_tag or {}).get(str(outbound.get("tag", "")), domain)
        if outbound_domain is not None:
            stream_settings = outbound.get("streamSettings")
            if not isinstance(stream_settings, dict):
                raise ConfigError("domain rotation requires streamSettings")
            if stream_settings.get("security") != "tls":
                raise ConfigError("domain rotation requires TLS security")
            tls_settings = stream_settings.get("tlsSettings")
            if not isinstance(tls_settings, dict) or "serverName" not in tls_settings:
                raise ConfigError("domain rotation requires tlsSettings.serverName")
            tls_settings["serverName"] = outbound_domain
            network = stream_settings.get("network")
            if network == "ws":
                ws_settings = stream_settings.get("wsSettings")
                if not isinstance(ws_settings, dict):
                    raise ConfigError("domain rotation requires wsSettings")
                if "host" in ws_settings:
                    ws_settings["host"] = outbound_domain
                else:
                    headers = ws_settings.get("headers")
                    if not isinstance(headers, dict) or "Host" not in headers:
                        raise ConfigError("domain rotation requires wsSettings.host or wsSettings.headers.Host")
                    headers["Host"] = outbound_domain
            elif network in ("xhttp", "splithttp"):
                xhttp_settings = stream_settings.get("xhttpSettings")
                if not isinstance(xhttp_settings, dict):
                    raise ConfigError("domain rotation requires xhttpSettings")
                xhttp_settings["host"] = outbound_domain
            else:
                raise ConfigError("domain rotation supports TLS WebSocket or XHTTP outbound")
        nodes = settings.get("vnext")

        if isinstance(nodes, list) and nodes:
            # Legacy VLESS/VMess format.
            node_ip = (ip_by_tag or {}).get(str(outbound.get("tag", "")), exit_ip)
            for node in nodes:
                if not isinstance(node, dict) or not node.get("address"):
                    raise ConfigError("invalid vnext node: missing address")
                node["address"] = node_ip

            # Preserve the existing WebSocket workaround only for legacy
            # templates. The new flat VLESS format is passed through unchanged.
            stream_settings = outbound.get("streamSettings")
            if (isinstance(stream_settings, dict)
                    and stream_settings.get("network") == "ws"
                    and stream_settings.get("security") == "tls"):
                tls_settings = stream_settings.get("tlsSettings")
                if not isinstance(tls_settings, dict):
                    tls_settings = {}
                    stream_settings["tlsSettings"] = tls_settings
                tls_settings["alpn"] = ["http/1.1"]
            continue

        # Current flat VLESS format. Only the dynamic exit address is managed;
        # TLS, WebSocket, mux, email, UUID and encryption values remain as
        # defined by the selected config template.
        if outbound.get("protocol") != "vless":
            raise ConfigError("flat outbound settings are supported only for VLESS")
        address = settings.get("address")
        port = settings.get("port")
        if not isinstance(address, str) or not address.strip():
            raise ConfigError("invalid VLESS outbound: missing settings.address")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise ConfigError("invalid VLESS outbound: settings.port must be between 1 and 65535")
        settings["address"] = (ip_by_tag or {}).get(str(outbound.get("tag", "")), exit_ip)

    # Preserve user-defined inbounds, replacing only XMan-managed listeners.
    existing_inbounds = config.get("inbounds", [])
    if not isinstance(existing_inbounds, list):
        raise ConfigError("inbounds must be an array")
    managed_tags = {"xman-http", "xman-socks"}
    inbounds = [copy.deepcopy(item) for item in existing_inbounds
                if not (isinstance(item, dict) and item.get("tag") in managed_tags)]
    reserved_ports = {http_port, socks_port}
    for inbound in inbounds:
        if isinstance(inbound, dict) and inbound.get("port") in reserved_ports:
            raise ConfigError(
                f"custom inbound {inbound.get('tag', '(untagged)')} conflicts with XMan HTTP/SOCKS port"
            )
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
            "settings": {"auth": "noauth", "udp": True},
            "sniffing": copy.deepcopy(sniffing),
        },
    ])
    config["inbounds"] = inbounds

    # Keep the editor's log and routing sections intact; only ensure direct exists.
    outbounds = config.get("outbounds", [])
    tags = {item.get("tag") for item in outbounds if isinstance(item, dict)}
    if "direct" not in tags:
        config.setdefault("outbounds", []).append({"tag": "direct", "protocol": "freedom", "settings": {}})

    if balancer_tag:
        selectors = balancer_selector or []
        if not selectors:
            raise ConfigError("balancer_selector must contain at least one outbound tag prefix")
        matched = [item for item in proxy_items
                   if any(str(item.get("tag", "")).startswith(prefix) for prefix in selectors)]
        if len(matched) < 2:
            raise ConfigError(f"balancer {balancer_tag} requires at least two matching proxy outbounds")
        routing = config.get("routing")
        if not isinstance(routing, dict):
            routing = {}
            config["routing"] = routing
        balancers = routing.get("balancers", [])
        if not isinstance(balancers, list):
            raise ConfigError("routing.balancers must be an array")
        balancers = [item for item in balancers
                     if not (isinstance(item, dict) and item.get("tag") == balancer_tag)]
        balancers.append({
            "tag": balancer_tag,
            "selector": selectors,
            "strategy": {"type": "roundRobin"},
        })
        routing["balancers"] = balancers
        rules = routing.get("rules", [])
        if not isinstance(rules, list):
            raise ConfigError("routing.rules must be an array")
        proxy_tags = {str(item.get("tag")) for item in proxy_items if item.get("tag")}
        rewritten = False
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            target = rule.get("outboundTag")
            if rule.get("balancerTag") == balancer_tag:
                rewritten = True
            elif target in proxy_tags or (isinstance(target, str) and
                                           (target.startswith("proxy-") or target.startswith("cf12-")
                                            or target.startswith("cfu-"))):
                rule.pop("outboundTag", None)
                rule["balancerTag"] = balancer_tag
                rewritten = True
        if not rewritten:
            rules.append({
                "type": "field",
                "network": "tcp,udp",
                "balancerTag": balancer_tag,
            })
        routing["rules"] = rules
    return config
