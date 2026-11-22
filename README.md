# Xray Manager

NAS-hosted Xray management service: one Xray process and two client access methods sharing one active IPv6 exit IP.

## Docker networking on QNAP

The `xray-manager` service uses Docker host networking (`network_mode: host`). This is required on the tested QNAP setup because the default Compose bridge network did not provide working outbound IPv6 connectivity for the TCP/443 candidate precheck.

With host networking, do not configure a `ports:` section for the main service: its listeners bind directly on the NAS network stack. Keep the NAS firewall restricted to trusted LAN clients because host-network listeners are not isolated by Docker port publishing.



