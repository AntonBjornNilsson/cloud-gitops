# Exposure map

Which hostnames answer from where, and what stands in front of them.
Grafana: Networking -> **Exposure Map** (`/d/exposure-map`).

There are two ways in:

| Side | Path |
|---|---|
| internet | Cloudflare edge -> Access -> tunnel (cfgate) -> Traefik `public` entrypoint -> Authelia (unless opted out) -> app |
| home | LAN and Tailscale (subnet router for the home subnets) -> Traefik `websecure` entrypoint -> Authelia (unless opted out) -> app |

Every 10 minutes `app/exposure.py` (stdlib Python, run from a ConfigMap) does one pass:

1. **Declared**: reads Ingresses, Traefik IngressRoutes, the HTTPRoutes and Access applications in
   `cfgate-system`, and Authelia's `access_control` rules, and works out for every host+path which gates
   the config puts in front of it on each side: not reachable, app login only, Authelia, Cloudflare Access
   then app login, Cloudflare Access then Authelia. A host is public only with all three: `public` in
   the Ingress entrypoints, a matching HTTPRoute with `homelab/dns-zone`, and (for a gate) an Access
   application with an `allow` policy; a `bypass`-only application counts as no Access gate.
2. **Observed**: one request without cookies per side, redirects not followed.
   - home: to Traefik's websecure Service with TLS SNI = host (the address LAN DNS and the Tailscale
     subnet router lead to);
   - internet: the name is looked up in public DNS (DNS over HTTPS) and the request goes to the address
     returned, out through the WAN and Cloudflare's edge, like a visitor's.

   The answer is sorted: redirect to `*.cloudflareaccess.com` = Access, redirect to `auth.<domain>/?rd=` =
   Authelia, 403 from Cloudflare = firewall rule, 404, 5xx, anything else = the app answered. A failed
   certificate check is retried without it, so the gate still shows, and counts as a mismatch.
3. **Mismatch** when the answer is not one the declared state allows. A 404 is accepted for "app login
   only" (an app with nothing at that path looks like Traefik's 404) and a Cloudflare firewall block for
   any published state (e.g. the webhook rule only lets GitHub through).

Every probe result carries two texts (`homelab_exposure_probe_detail{detail, expected}`): what the test got
and what the config expects it to get. A failing check is listed with both in the dashboard's **Failing
checks** table, its test cell in the map turns red with a ✗, and the alerts name both.

Alerts (`victoriametrics/rules/networking.yaml`, group `exposure`): `ExposureUnexpectedPublic` (critical:
the internet reaches Authelia or the app where the config has Access or does not publish it),
`ExposureMismatch`, `ExposureMapStale`.

Limits: it cannot see a port forward on the router straight to the home address (a request from inside
loops back through the router). Paths are the ones the routes name; a route that only covers some paths
is checked on those paths. Authelia groups ignore rule `resources`/`networks`, so they are a summary.
Non-HTTP LoadBalancer services (DNS, UniFi device ports) are home-only and not listed.

Run one pass from a workstation on the home network (prints a table):

```bash
kubectl --context=<admin> proxy --port=8001 &
LOCAL=1 TRAEFIK_ADDR=<traefik LoadBalancer address>:443 AUTH_HOSTS=auth.<domain> python3 -I app/exposure.py
```
