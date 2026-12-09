# Private deployment

Backend: 127.0.0.1:8731, systemd user service library-hub.service.
Preferred URL (Tailscale required): https://omv-minecraft-node.tail08de93.ts.net:9443
LAN fallback: https://192.168.5.29:9443 (self-signed certificate; trust only the locally generated certificate).
No public endpoint or Funnel for library-hub. Existing unrelated Serve/Funnel handlers must remain unchanged.

Wi-Fi address was discovered on wlan0; wired end0 is intentionally NOT exposed. LAN nginx allowlist 192.168.4.0/22 matches discovered home Wi-Fi subnet. If DHCP changes the IP or subnet, update listener, allowlist, app allowed hosts/origins, and certificate SAN before reloading nginx. Prefer a DHCP reservation.

TLS key is /etc/nginx/library-hub-tls/lan.key root-only and certificate /etc/nginx/library-hub-tls/lan.crt. Never commit keys or runtime state. Tailscale handles trusted VPN TLS. No app credentials are accepted over plaintext HTTP.

Runtime database, encryption key, and password hashes reside in ~/.local/share/library-hub (0700; files0600). Encryption protects accidental copying of database without key, not compromise of this user account/host. Back up entire private state securely; losing the encryption key requires reconnecting accounts.

Service controls: systemctl --user status library-hub; journalctl --user -u library-hub; systemctl --user restart library-hub.

Remove only this service, /etc/nginx/conf.d/library-hub.conf, and the dedicated Tailscale HTTPS9443 handler to uninstall. Do not reset Tailscale Serve, change OMV generated files, or remove data automatically.
