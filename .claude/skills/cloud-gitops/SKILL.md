---
name: cloud-gitops
description: Working guide for the cloud-gitops homelab repo (Flux v2 + Kustomize on k0s). Use for any task in this repo - adding/enabling/disabling a component or service, editing HelmReleases, ingress/auth, Cilium policies, Kyverno policies, NAS storage (TrueNAS CSI, the TrueNAS config-as-code), Grafana dashboards, the claude-agent service, Ollama, or debugging the cluster. Covers layout, conventions, the admin-context/GitOps-end-state workflow, and validation commands.
---

# cloud-gitops working guide

Flux v2 GitOps repo for a k0s homelab cluster.
Everything in the cluster is declared here; secrets live in a separate private secrets repo (see `cluster/flux-system/secrets-repo.yaml`).

For the long-form rationale (component vs. service tiers, config separation, dependency graph, PVC protection),
read `.agents/skills/cloud-gitops-architecture/SKILL.md`. This file is the quick, actionable version.

## Hard rules

0. **Never write setup-specific information into the repo** (node names, IPs, hostnames, account/repo names, paths, secret values). Anything environment-specific goes through `${var}` substitution from the secrets repo. This also applies to docs, comments, skills and commit messages.
1. **GitOps is the end state.** Git is the source of truth; every lasting change goes manifests -> commit -> push -> Flux reconcile.
   Imperative commands (`kubectl apply/delete/edit/patch/scale/create/rollout restart`, `flux suspend/resume`) are allowed only
   as temporary steps while debugging or unblocking (e.g. deleting a stuck pod/job, testing a patch, clearing a failed Helm release).
   Before you finish a task:
   - every fix you applied by hand is also committed and pushed, or reverted — the cluster must match the repo;
   - anything you suspended is resumed, and `flux get kustomizations -A` / `flux get helmreleases -A` show everything Ready;
   - tell the user which imperative commands you ran and where the matching commit is.
   Never `helm install/upgrade/uninstall` (HelmReleases are Flux-managed). Ask first before anything that loses data or is
   hard to undo: deleting PVCs/PVs, Namespaces, TrueNAS datasets/zvols/snapshots, Secrets, CRDs, or Flux objects with `prune` on.
2. **Use the admin kube context** (cluster-admin; its name is in local memory, never in the repo) for kubectl/flux:
   pass it per command (`--context=<admin>`), never rely on the current context, never run `kubectl config use-context`.
   Admin rights do not relax rule 1.
3. **No plaintext secrets or private domains.** Use `${var}` placeholders; values come from Secrets in
   `cloud-gitops-secrets` via `postBuild.substituteFrom`, one Secret per area:
   | Secret (file in the secrets repo) | Vars |
   |---|---|
   | `flux-substitutions` (`flux-substitutions/core.yaml`) | shared: `domain`, `auth_domain`, `admin_email`, `github_repo`, node placement, `pod_cidr` |
   | `network-substitutions` (`flux-substitutions/network.yaml`) | MetalLB pools, LoadBalancer IPs, `k8s_api_host`, `tailscale_*` |
   | `observability-substitutions` (`flux-substitutions/observability.yaml`) | Grafana OIDC (`victoriametrics_*`), `ntfy_*`, `grafana_admin_*`, `homeassistant_token` |
   | `storage-substitutions` (`flux-substitutions/storage.yaml`) | `nas_host`, `nas_client_network`, `truenas_api_key` |
   | `claude-agent-substitutions` (`flux-substitutions/claude-agent.yaml`) | GitHub App, Claude token, `renovate_bot_login` (whose PRs the agent may merge) (`ghcr_repo` unused since the image moved to Harbor) |
   | `ci-substitutions` (`flux-substitutions/ci.yaml`) | ARC runners' GitHub App (`arc_*`), read only by `system-github-runners-config`; per-repository scale sets are Kustomizations in the secrets repo's `github-runners/repos.yaml` (`runners.py`) |
   | `media-substitutions` (`flux-substitutions/media.yaml`) | `pia_*`, *arr API keys, dispatcharr, jellyfin, tracearr |
   | `apps-substitutions` (`flux-substitutions/apps.yaml`) | headlamp, open-webui, homepage, weather, vaultwarden, unifi |
   | `cloudflare-substitutions` (`cloudflare/`) | `cloudflare_*` |
   | `authelia-substitutions` (`authelia/`) | `authelia_*` |

   Every Kustomization lists `flux-substitutions` first, then the area Secrets whose vars it uses
   (`flux-services` lists network, storage, observability, media and apps). A var whose Secret is missing from the list
   becomes an **empty string without an error**: after adding a var or wiring, run
   `scripts/check-substitutions.py --context=<admin>` (or `--secrets-dir <secrets-repo checkout>` to check a
   secrets-repo change before pushing it). Add a var to the Secret of its area; when moving vars between
   Secrets, add them to the new Secret and wire it first, and remove them from the old one last.
   New secrets must be added to `cloud-gitops-secrets` by the user — tell them which key and Secret to add.
   Never write hardcoded domain/credential fallbacks in scripts (`os.environ.get("X", "")`, not a real URL).
4. **Every Namespace** gets `annotations: kustomize.toolkit.fluxcd.io/prune: disabled` (Kyverno also enforces it).
5. **Every container has CPU and memory requests *and* limits**: app containers, init containers, sidecars,
   CronJobs, and the pods charts and operators create (see "Resources" below). Never add a workload without them.
6. **This skill and the claude-agent's instructions go together.** The agent follows this skill but also has its
   own instructions in `components/observability/claude-agent/app/` (`rules.md`, `health.md`, `updates.md`).
   When you add or change a convention here, check whether those files need the same change.

## Layout

```
cluster/flux-system/        Flux bootstrap: gotk-*, secrets-repo.yaml, flux-components.yaml (./components), flux-services.yaml (./services)
cluster/cluster-oidc-admin.yaml  OIDC admin ClusterRoleBinding
components/kustomization.yaml    ON/OFF switch for infrastructure (list of system-*.yaml Flux Kustomizations)
components/<category>/<name>/    ci | hardware | networking | observability | security | storage
services/kustomization.yaml      ON/OFF switch for user apps (list of directories)
services/<category>/<name>/      ai | demo | game-servers | home-automation | management | media/{getting,sorting,playing} | security
scripts/                         flux-all.sh (suspend|resume all), check-substitutions.py, migrate-pvc.sh
TODO                             user's backlog (">" = done)
```

Enable/disable = uncomment/comment the line in `components/kustomization.yaml` or `services/kustomization.yaml`.
Currently disabled examples: stalkarr, skyrim, coroot (components).

## Components (infrastructure)

Each component directory:
```
<name>.yaml                 Namespace + HelmRepository + HelmRelease (or raw manifests)
cilium-policy.yaml          CiliumNetworkPolicy
system-<name>.yaml          Flux Kustomization (path ./components/<cat>/<name>), listed in components/kustomization.yaml
kustomization.yaml          lists <name>.yaml, cilium-policy.yaml, [system-<name>-config.yaml]
config/ + system-<name>-config.yaml   (only if CRs/webhooks need the operator first; dependsOn: system-<name>)
```
The Flux Kustomization template: `apiVersion: kustomize.toolkit.fluxcd.io/v1`, namespace `flux-system`,
`sourceRef: GitRepository/flux-system`, `prune: true`, `dependsOn` on what it needs,
and `postBuild.substituteFrom: [{kind: Secret, name: flux-substitutions}]`. Copy an existing one, e.g.
`components/security/kyverno/system-kyverno.yaml`.

HelmRelease house style (see `components/security/cert-manager/cert-manager.yaml`): `helm.toolkit.fluxcd.io/v2`,
HelmRepository in the same namespace, semver range `version: "3.x"`, `install/upgrade.strategy: RetryOnFailure`,
`remediation.retries: 3`, explicit `timeout`.

## Services (apps)

One directory with `kustomization.yaml` + `<name>.yaml` (Namespace, PVC, Deployment, Service, Ingress, CiliumNetworkPolicy),
added as a directory entry in `services/kustomization.yaml`. **No per-service Flux Kustomization** — all are reconciled by `flux-services`
(which depends on flux-components, system-traefik, system-cert-manager-config, system-truenas-csi). Template: `services/media/sorting/sonarr/sonarr.yaml`.

Conventions:
- Copy node placement (nodeSelector/tolerations), TZ and PUID/PGID from a sibling service; do not invent or document new values.
- The media library is the NAS's NFS share: copy the `media-<namespace>` PV + `media` PVC pair from a sibling
  (e.g. sonarr; one PV per namespace, since a PV binds one PVC and PSS forbids inline `nfs` volumes) and mount
  claim `media` at `/data`. No node pinning needed.
- Pin to a node only via substitution (`kubernetes.io/hostname: ${media_node}`, `${gpu_node}`), never a literal hostname.
- Single-replica for RWO PVCs (multi-attach is impossible).
- **Every new service or component with a web UI gets a Homepage tile**, in the same change:
  `services/management/homepage/homepage.yaml` (`services:` list), in the matching group, with `icon`,
  `description` and `href: https://<app>.${domain}`, plus a `widget` if Homepage has one for the app (its API keys
  go in `apps-substitutions` as `HOMEPAGE_VAR_*` env). Remove the tile when the service is removed.
  Check the app itself, not just the chart: some serve a UI on their API port with no Ingress in the chart (e.g.
  Pyroscope); add an Ingress (+ Traefik ingress in its CiliumNetworkPolicy) and then the tile. No Homepage widget
  for the app: use a `prometheusmetric` widget against VictoriaMetrics. A component without any UI whose data lives
  in a Grafana dashboard gets a tile linking `https://grafana.${domain}/d/<uid>` (e.g. Power for Kepler).

## Ingress, TLS and auth (mostly automatic via Kyverno)

Write a minimal Ingress with `host: <app>.${domain}`. Kyverno then mutates it to add:
- `ingressClassName: traefik` (if unset),
- cert-manager `cloudflare-wildcard-issuer` annotation and `spec.tls` with secret `<ingress-name>-tls` (if unset),
- Authelia forward-auth middleware `authelia-authelia-forward-auth@kubernetescrd`.

Ingresses are LAN-only by default: Traefik's default entrypoint is `websecure` (the LoadBalancer IP; LAN DNS resolves
`*.${domain}` there). Nothing else is published; see "Exposing a service to the internet" below.
Opt out of Authelia with label `enable-oauth: "false"` (e.g. apps doing their own OIDC). Apps using Authelia OIDC
(grafana, headlamp, homepage, open-webui, jellyfin) need a client entry + hashed secret in authelia config and secrets repo.
Authelia is **deny by default**: a new forward-auth app also needs an `access_control.rules` entry in
`components/security/authelia/authelia.yaml` (`subject: "group:<app>"`; `group:admin` already covers every host),
and a new OIDC client an `authorization_policies` entry. Users and their groups are managed with
`manage_users.py` in the secrets repo, which reads the available groups from those rules (nothing to list by hand).
Second factors (YubiKeys, TOTP) are in Git too: `manage_2fa.py` in the secrets repo writes the `authelia-2fa` Secret
and the `second-factor-sync` sidecar makes Authelia's database match it, so devices added in the web UI are removed.
Only one user may be in `group:admin`; OIDC cluster-admin is bound by username (`cluster/cluster-oidc-admin.yaml`).
Auth chain details: `components/networking/traefik/README.md`.

## Exposing a service to the internet

Internet traffic only enters via the Cloudflare tunnel, which cfgate (`components/networking/cfgate/`) manages from Git:
tunnel, cloudflared connectors, DNS records and Access applications. Public DNS has **no wildcard**: a hostname
resolves publicly only if cfgate published it. Path: Cloudflare edge -> Access -> tunnel -> cfgate cloudflared ->
Service `traefik/traefik-public` (Traefik entrypoint `public`, port 8444, reachable only from the cfgate cloudflared
pods) -> Ingress -> Authelia (unless opted out) -> app.

A service is public only if **all three** are in place:
1. **Ingress annotation** `traefik.ingress.kubernetes.io/router.entrypoints: websecure,public` (for a HelmRelease,
   via the chart's ingress annotations or a postRenderer). Without it the tunnel gets a 404 from Traefik.
2. **HTTPRoute** in `components/networking/cfgate/config/routes.yaml` (namespace `cfgate-system`; the Gateway only
   admits routes from there). Copy an existing one: backend `traefik-public` port 443 in `traefik` (the ReferenceGrant
   in `gateway.yaml` covers it), annotations `cfgate.io/origin-protocol: "https"`, `cfgate.io/origin-ssl-verify: "true"`
   and `cfgate.io/origin-server-name: "<host>"` (Traefik picks the wildcard cert by SNI). Limit paths with
   `matches` + a named rule if only part of the app is public. Annotation `homelab/dns-zone: "domain"` (or
   `"auth-domain"` for the email-domain zone) picks the `CloudflareDNS` resource in `dns.yaml` that creates the
   proxied CNAME; without it no DNS record is published.
3. **Access application** in `components/networking/cfgate/config/access.yaml` targeting the route, with a policy:
   - people: `allow-admin` (Google login, `allowedIdps: ["${cloudflare_google_idp_id}"]`, `autoRedirectToIdentity: true`),
     and add `cfgate.io/access-required: cfgate-system/<app>` to the route so it serves 503 instead of going
     unprotected if the app is not Ready. Not on a host that also has a path-scoped bypass app (e.g. auth +
     auth-oidc-machine): cfgate treats the overlap as a conflict and serves 503 for the whole host;
   - machines (webhooks): `bypass-everyone` on a path-limited rule (`targetRef.sectionName: <rule name>`); the app
     must authenticate the request itself (e.g. HMAC). `access-required` does not accept bypass policies.

Then commit, push and verify:
```bash
kubectl --context=<admin> -n cfgate-system get cloudflaretunnel,cloudflaredns,httproute,cloudflareaccessapplication
dig +short <host> @<zone nameserver>      # resolves publicly only once published
```
From outside (mobile data) the host should redirect to Cloudflare Access; Traefik access logs show
`"entryPointName":"public"` for tunnel traffic. Within 10 minutes the Grafana **Exposure Map** dashboard
(`components/observability/exposure-map/`) shows the host as public with its gates and a passing check. Clients that cannot do a browser login (native/TV apps, APIs)
fail behind an allow policy: decide per app whether to use a service token (`non_identity` policy) or a bypass.

Edge security (WAF custom rules, rate limiting, zone settings) is `components/networking/cloudflare-security/`:
rules in `app/policy.py`, pushed by a CronJob every 30 min; dashboard edits are overwritten. A new public host for
people should be added to the EU/EEA geo rule there; a new machine path must be exempted from it.

To unpublish: remove the HTTPRoute and its Access application (cfgate withdraws the DNS record) and drop `public`
from the Ingress annotation. Never re-add a `*.${domain}` record in Cloudflare: it makes every LAN-only name resolve
publicly again. cfgate is alpha and pinned exactly: read the chart upgrade notes before bumping it.

## Pod Security (Kyverno)

The `kyverno-policies` chart (`components/security/kyverno/config/kyverno-policies.yaml`) enforces the Pod Security
Standards **restricted** profile, which includes baseline: no privileged containers, added capabilities, hostPath or
other non-PVC/ConfigMap/Secret/emptyDir volume types, host namespaces/ports, host in probes, custom
SELinux/AppArmor/sysctls; and every container non-root, `capabilities.drop: [ALL]`, `allowPrivilegeEscalation: false`,
seccomp `RuntimeDefault`. A violating Pod or controller is denied at admission
(`admission webhook "vpol.validate.kyverno.svc-fail-finegrained-<policy>" denied the request: Policy <policy> failed: ...`;
Flux shows it on the Kustomization/HelmRelease,
operators log it, and alert `KyvernoAdmissionDenied` fires). Standard block (copy from any service, e.g.
`services/media/sorting/sonarr/sonarr.yaml`):
```yaml
spec:                         # pod
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000           # numeric: kubelet can't verify a named image user (e.g. "nobody")
    runAsGroup: 1000
    fsGroup: 1000             # only with a volume; + fsGroupChangePolicy: OnRootMismatch
    seccompProfile:
      type: RuntimeDefault
  containers:                 # every container, init container and sidecar
    - securityContext:
        allowPrivilegeEscalation: false
        capabilities:
          drop: ["ALL"]
```
Patterns that made root images work non-root (check the live pod's `/proc/1/status` and logs after a change):
- **Root-owned data on an existing PVC**: `fsGroup` + `fsGroupChangePolicy: OnRootMismatch` makes it group-writable
  once. Not for postgres/mongo: their data is already owned by the DB user (999); set that uid and no fsGroup.
- **Ports below 1024**: pod sysctl `net.ipv4.ip_unprivileged_port_start: "0"` (namespaced, allowed by baseline);
  keeps Service ports and probes unchanged (adguard 53/80, ntfy and vaultwarden 80).
- **Binaries with file capabilities** (`exec ...: operation not permitted`): no-new-privileges blocks them for
  non-root; an init container copies the binary into an emptyDir (the copy has no capability) (adguard-home).
- **linuxserver images** (if the README lists "Non-Root Operation"): run as 1000:1000; PUID/PGID are then ignored.
  s6 needs a `/run` owned by that user: a `run-dir` init container makes a subdirectory in an emptyDir, mounted
  with `subPath: run` (see sonarr).
- **App writes into its image** (open-webui static dir, Next.js cache): emptyDir over that path, seeded by an init
  container if the app expects existing files.
- **Helm values**: some charts put defaults in the template, not in values; setting the key replaces them (headlamp's
  `pluginsManager.securityContext` dropped its user 100). Render with `helm template` or check the live pod.
- **Pods an operator creates**: VictoriaMetrics CRs `useStrictSecurity: true`; trivy scan jobs
  `trivyOperator.scanJobPodTemplatePodSecurityContext`; check each chart for its pod/container keys.

All policies are CEL (`policies.kyverno.io`): the chart's ValidatingPolicies and the repo's own MutatingPolicies in
`config/` (Ingress TLS/Authelia, PVC and Namespace annotations, Tailscale tun). Kyverno 1.20+ neither runs nor admits
legacy `kyverno.io` ClusterPolicies/Policies. In a JSONPatch mutation, never put typed `Object{}` values inside a list
(Kyverno's webhook panics): add an empty list, then append each item with `/-`.

Exceptions (all in `vpolExcludeByPolicy`, per policy, one CEL matchCondition per workload with the reason in a
comment): `!(object.metadata.namespace == '<ns>' && object['metadata']['name'].startsWith('<prefix>'))`, or a whole
namespace. Keep that exact shape: `chartcheck.ts` parses it. Write the name in bracket form (Kyverno 1.19 autogen
rewrote `object.metadata.name` to the pod template's), and use neither `excludeResourceRules` (turns off autogen
for Deployments/DaemonSets/...) nor `excludeNamespaces` (a second shape). The prefix must match both the
Pod and its controller. Current exceptions:
- Node infrastructure created by operators or CSI drivers (Cilium/kube-system, truenas-csi, MetalLB): whole namespace.
  The TrueNAS CSI node plugin is privileged with hostNetwork and host paths.
- gluetun VPN sidecars (dispatcharr-web, prowlarr, qbittorrent): root with NET_ADMIN; the rest of the pod runs as 1000.
- Tailscale proxies (`ts-*`): tailscaled runs unprivileged with NET_ADMIN (ProxyClasses `resources` and `tailnet-probe`) on the node's
  `/dev/net/tun`, which the Kyverno mutate policy `tailscale-proxy-tun` mounts (ProxyClass can't add volumes). The
  operator's `sysctler` init container stays privileged: it sets ip_forward and a Connector always gets it.
- Root kept, but `allowPrivilegeEscalation: false` + RuntimeDefault seccomp: Home Assistant (s6, runtime pip installs),
  dispatcharr web/celery (su); ollama and vlagent (root but all capabilities dropped).
- Privileged: UniFi OS Server (systemd as PID 1 runs its own Postgres/RabbitMQ); Coroot node-agent
  (eBPF, with hostPID and the node's cgroupfs/tracefs/debugfs; the operator hardcodes its securityContext);
  Pyroscope's `alloy-ebpf` DaemonSet (eBPF CPU profiling, hostPID).
- Kepler: root (RAPL `energy_uj` is root-only), hostPID, SYS_PTRACE and AppArmor unconfined (reads other processes'
  `/proc/<pid>/exe` and `environ`), the node's `/proc` and `/sys` read-only. Not privileged.
- AppArmor `Unconfined` (`restrict-apparmor-profiles`): Kepler and node-exporter (systemd collector's D-Bus calls).
- GitHub Actions runners (`components/ci/github-runners`, pods `homelab-*` in `arc-runners`): the rootless BuildKit
  sidecar needs seccomp + AppArmor `Unconfined`, `SETUID`/`SETGID` and privilege escalation (newuidmap) for its user
  namespace (`restrict-seccomp`, `restrict-seccomp-strict`, `restrict-apparmor-profiles`, `disallow-capabilities-strict`,
  `disallow-privilege-escalation`); the runner container stays restricted. Runner egress: public internet on 80/443 only.
  Docker-in-Docker runners (`homelab-dind-*`) also have a privileged sidecar (`disallow-privileged-containers`):
  rootless Docker as uid 1000, privileged only for an unmasked `/proc`; not needed once the nodes run containerd 2.
- Host in probes (`disallow-host-probes`): MetalLB's hostNetwork speaker and frr-k8s probe `127.0.0.1`.
- hostPath (`disallow-host-path` + `restrict-volume-types`): gluetun pods' `/dev/net/tun` (dispatcharr, prowlarr,
  qbittorrent), matter-server, node-exporter, smartctl-exporter, vlagent, kepler.
- Intel GPU device plugin (`components/hardware/intel-gpu/`): root with no capabilities and hostPath `/dev/dri`,
  `/sys/class/drm` and the kubelet's device-plugins dir. GPU users (Jellyfin) then request `gpu.intel.com/i915: 1`
  and add the node's render group as `supplementalGroups` (`${render_gid}`): no hostPath, no exception for them.
To add one: fix the workload first; only if it really needs it, add the smallest entry with a comment. Check results
with `kubectl --context=<admin> get policyreports -A`; test a manifest with `kubectl apply --dry-run=server`. To test
policy changes before they enforce, apply renamed copies with `validationActions: [Deny]` and a first matchCondition
`request.dryRun == true`: they only ever deny dry-runs, so a server dry-run of copies of all live Pods and
controllers (name + `-dry`) shows exactly what would be denied. Delete the copies afterwards. A result
for an unchanged resource is not re-evaluated when a policy starts excluding it: delete that PolicyReport to refresh it.

## Network policy (Cilium)

Every workload has a CiliumNetworkPolicy. Pattern: ingress from `traefik` namespace on the app port,
`fromEntities: [host, remote-node, health]` for probes, `fromEndpoints: [{}]` intra-ns;
egress to kube-dns port 53, explicit peer namespaces, `toEntities: [world]` only if needed.
When two apps talk, update **both** sides' policies. Dropped traffic -> check Hubble.
Pods get per-packet Service/LoadBalancer IP translation (Cilium `socketLB.hostNamespaceOnly: true`): pods that
forward traffic they did not open (the Tailscale subnet router) need it, since socket-level translation never sees
their packets. The `tailnet` blackbox probe (alert `TailscaleTailnetPathDown`) checks home over the tailnet end to end.

## Resources (requests and limits)

Every container sets `resources.requests.{cpu,memory}` and `resources.limits.{cpu,memory}`. Size them from
real usage in VictoriaMetrics (7 days or more, so daily jobs and peaks are included):
```
max_over_time(container_memory_working_set_bytes{namespace="<ns>",container="<c>"}[7d])
quantile_over_time(0.5, container_memory_working_set_bytes{namespace="<ns>",container="<c>"}[7d])
quantile_over_time(0.95, rate(container_cpu_usage_seconds_total{namespace="<ns>",container="<c>"}[5m])[7d:5m])
```
- **memory request** = typical usage (p50), rounded up: the scheduler packs nodes by requests, so a request far
  below real usage overloads a node (node pressure/eviction instead of a clean per-container OOM).
- **memory limit** = about 2x the observed peak, never below 1.5x the peak.
- **cpu request** = the p95 rate (at least `1m`-`10m` for idle sidecars).
- **cpu limit** = generous, several times the observed peak (CPU limits throttle, they don't kill): `100m`-`200m`
  for small sidecars/exporters, `500m`-`1` for ordinary apps, `2`-`4` for transcoding, VPN, databases under load.
- New app with no history: copy a similar sibling's values, then re-check after a week.
- Where to set them: raw manifests on each container; HelmReleases via the chart's values (check the key with
  `helm get values <release> -n <ns> -a -o json`; a wrong key is silently ignored); containers the chart has no
  value for via `postRenderers` patches (see truenas-csi, metallb, headlamp); operator CRs via their spec
  (VictoriaMetrics `resources` + `configReloaderResources`, Grafana `deployment.spec`, Tailscale `ProxyClass`).
- Exceptions, not configurable from this repo: k0s-managed kube-system pods (coredns, metrics-server,
  konnectivity-agent).
- After an OOMKill, raise the limit from the data above; don't remove it.

## Container registry (Harbor) and CI

- **Harbor** (`components/storage/harbor/`, `harbor.${domain}`, LAN only, its own login): proxy cache for
  docker.io, ghcr.io, quay.io and registry.k8s.io, plus our own images in the public `homelab` project. The
  `registry-mirror` DaemonSet points every node's containerd at those proxy projects with the upstream as
  fallback, so image names never change. Projects, robot, retention and GC are code (`config/app/configure.py`,
  CronJob every 30 min). Details and checks: its README.
- **CI runs only on the cluster's runners and publishes only to Harbor** (user rule): every workflow uses
  `runs-on: homelab` (`components/ci/github-runners/`, one scale set per repository, list generated in the
  secrets repo by `github-runners/runners.py`), images go to `$HARBOR_REGISTRY/homelab/<image>` with
  registry build cache there. Never GHCR, GitHub Packages, release assets or the GitHub Actions cache; flag
  any workflow that does. Own images in manifests: `harbor.${domain}/homelab/<image>:<tag>`.
- `homelab` runners have no docker daemon (rootless BuildKit sidecar): see the runners README for testing and
  scanning images without `docker run`. Jobs that really need a daemon use `runs-on: homelab-dind` (rootless Docker
  in a privileged sidecar, no Harbor push login), enabled per repository with `runners.py repos --dind`; its
  job-start hook refuses pull requests and every branch but `main`.

## Databases (CloudNativePG)

**Every PostgreSQL runs under the CloudNativePG operator** (`components/storage/cloudnative-pg/`, user rule): an app that
needs one gets a `Cluster` next to its manifests, never a `postgres` Deployment or a chart's bundled database. Template:
`services/media/getting/dispatcharr/database.yaml`; choices, network policy, upgrades and importing an existing database:
the component's README. Not moved yet: tracearr (needs an image with TimescaleDB and its toolkit) and harbor
(chart-bundled). UniFi's is part of its appliance image. Before a major version, check the app's own `pg_dump`.

## Storage & backups (TrueNAS NAS)

All storage is on the TrueNAS NAS (pool `tank`, a stripe of two HDDs: **no redundancy**). There is **no offsite
backup**; only TrueNAS snapshots on the same disks (undo, not disaster recovery).
- App volumes: `components/storage/truenas-csi` (TrueNAS's official CSI driver, WebSocket API). StorageClasses
  `nas-iscsi` (**default**; RWO zvol + ext4: databases/SQLite) and `nas-nfs` (RWX), both `Retain`, each volume with a
  daily TrueNAS snapshot task kept 14 days; VolumeSnapshotClass `nas-snapshots` (snapshot-controller component).
  A deleted PVC leaves its PV `Released` and the dataset/zvol on the NAS; to delete for good, patch the PV's
  reclaim policy to `Delete` and delete the PV (the driver then removes the dataset and its snapshot task).
- Disabling a HelmRelease-based service deletes its chart-created PVC (the live `helm.sh/resource-policy: keep`
  annotation does not stop that; it only works when rendered by the chart), so the Retained PV is what survives.
- Media library: the NFS share of `tank/media`, mounted through one static PV per namespace (`media-<ns>`, PVC `media`,
  server `${nas_host}`), daily snapshots kept 7 days; Sonarr/Radarr recycle bin `/data/.recycle` (7 days).
- The NAS itself is configured as code in the secrets repo: `truenas/config.yaml` + `truenas/truenas.py plan|apply`
  (datasets, shares, iSCSI portal, services, snapshot tasks). Change it there, not in the TrueNAS UI.
- Moving a PVC's data to a new PVC (stopped app, checksum-verified copy): `scripts/migrate-pvc.sh`.

## Observability

- Everything lives in `components/observability/victoriametrics/`; Grafana (operator) is the single UI, home dashboard `homelab-overview`.
  - Metrics: VictoriaMetrics k8s-stack HelmRelease (`victoriametrics.yaml`). Logs: `logs.yaml` (VLSingle + VLAgent collecting all container logs).
    Traces: `traces.yaml` (VTSingle; Traefik sends OTLP/HTTP to `vtsingle-traces...:10428/insert/opentelemetry/v1/traces`).
  - Prefer standalone CRs over chart values: scrape targets in `scrapes/` (VMPodScrape), alert rules in `rules/` (VMRule, one file per domain),
    synthetic probes in `blackbox-exporter.yaml` (VMProbe; every Ingress is probed automatically), routing in `alertmanager-config.yaml`.
  - LogsQL alert rules: VMRule labelled `alerting.homelab/datasource: victorialogs` (`logs-alerting.yaml`); the main vmalert ignores them.
  - Alerts -> Alertmanager -> `alertmanager-ntfy` bridge (`/hook`) -> ntfy topic `homelab-alerts`. Severity sets priority
    (critical=urgent, warning=high, info=low). Every rule needs a `severity` label and `summary`/`description` annotations.
  - New app with metrics: add a VMPodScrape in `scrapes/` and allow ingress from the `victoriametrics` namespace on its metrics port.
  - Media exporters (exportarr, qbittorrent-exporter, jellyfin-exporter) run as `<app>-exporter` Deployments in the app's
    namespace with label `homelab/media-exporter: "true"` and a port named `metrics`; `scrapes/media-exporters.yaml` picks them up
    (adds `app=<namespace>`). Dashboards: `media_*.jsonnet` + `dispatcharr.jsonnet` (shared helpers in `media.libsonnet`), and
    `services_overview.jsonnet`, which reads the service list from `services/kustomization.yaml`: regenerate after enabling/disabling a service.
- Dashboards: Jsonnet in `components/observability/dashboards/src/`, then run `components/observability/dashboards/generate.sh`
  (needs `jsonnet` + `jb install` for `vendor/`) and commit the regenerated `generated/*.yaml`. Never edit `generated/` by hand.
  Generated dashboards carry `kustomize.toolkit.fluxcd.io/substitute: disabled`, so `${...}` (data links) is safe in Jsonnet;
  a `// grafana-folder: <name>` line in the source sets the folder. Community dashboards: `dashboards/upstream.yaml`
  (grafana.com id + revision; still Flux-substituted, so no `${...}` there).
  Trivy drilldowns (`trivy_*.jsonnet`, shared `trivy.libsonnet`) read trivy-operator's per-finding info metrics and use MetricsQL.
- Coroot (`components/observability/coroot/`, `coroot.${domain}`; **disabled** in `components/kustomization.yaml` to save memory, re-enable with its Homepage tile): a second, self-contained UI for resource usage,
  service maps, logs, traces and eBPF profiles. Its own agents and ClickHouse (no Prometheus, nothing shared with
  VictoriaMetrics). Operator HelmRelease + the `Coroot` CR in `config/`; set resources/securityContext per component
  in the CR. Images are pinned there (`name: ghcr.io/coroot/...`, Renovate customManager); ClickHouse's image comes
  with the operator chart. Community Edition has no SSO: Authelia forward-auth guards it and Coroot's anonymous role
  is Admin, so don't give a non-admin Authelia group access to the host.
- Exposure map (`components/observability/exposure-map/`, dashboard Networking -> Exposure Map): every
  host+path from Ingresses, IngressRoutes and cfgate HTTPRoutes, the gates the config declares on the internet
  and home/Tailscale side (Access, Authelia + groups, app login), and an anonymous probe per side (internet via
  public DNS and Cloudflare's edge). Alerts `ExposureUnexpectedPublic`/`ExposureMismatch`. A new kind of gate
  or entrypoint needs a matching change in its `app/exposure.py`.
- Kepler (`components/observability/kepler/`): CPU power per node/namespace/pod from the RAPL counters (package zone
  = whole CPU socket; `core` is part of it, never sum zones; wall power is higher). Pod informer in `apiserver`
  mode so the ClusterRole has no `nodes/proxy` (postRenderer). Per-process and VM metrics are off (pid label churn).
  Dashboard `power.jsonnet` (Platform -> Power). No UI of its own: the Homepage "Power" tile links the dashboard.
- Pyroscope (`components/observability/pyroscope/`): continuous profiling, single binary, 14d retention, NAS PVC.
  Own UI at `pyroscope.${domain}` (no login: Authelia, admin only, like Coroot), also in Grafana as Drilldown ->
  Profiles (datasource uid `Pyroscope`). Profiles come from the `alloy-ebpf`
  DaemonSet (`alloy.yaml`): eBPF CPU profiles of every container (`service_name=<namespace>/<container>`) plus pprof
  pull (memory, goroutines, mutex, block) from pods annotated `profiles.grafana.com/scrape: "true"` +
  `profiles.grafana.com/port_name: <port name>`; such a pod's CiliumNetworkPolicy must allow ingress from the
  `pyroscope` namespace on that port. Coroot also profiles with eBPF; both run side by side.
- Ollama (`services/ai/ollama/`): don't add `models.pull` to its HelmRelease values (makes Flux reconciliation slow).
- `components/observability/claude-agent/` (namespace `claude-agent`, Flux Kustomization `system-claude-agent`): always-on
  Agent SDK service (TypeScript and the web UI in `app/`, shipped as a ConfigMap and run by Node's type stripping; image
  in `image/` built by `.github/workflows/claude-agent-image.yaml`; `app/updater.ts` restarts the Deployment onto a new
  `:latest` digest once the service is idle).
  - Runs one session at a time: scheduled health reviews and weekly version updates (`SCHEDULES`, UTC cron; the
    updates run merges the open Renovate PRs it judges safe from their release notes and a pre-render of each chart bump
    made by `app/chartcheck.ts` before Claude starts, `app/updates.md`) and tasks started from the web UI
    at `claude-agent.${domain}` (Authelia): live transcript with reasoning, messages into a running session, continue a
    session, model/effort per run, token usage and claude.ai plan limits (`/usage`).
  - Claude Code auto-memory is pinned to one directory on the service's PVC (`MEMORY_DIR`, default `/data/memory`),
    shared by all runs; writes there need no approval. Memory guidance for the agent is in `app/rules.md`.
  - `app/policy.ts` decides which Bash commands run directly (read-only kubectl/flux/git/text tools); every other
    command, and the final "apply this diff", is a yes/no question on ntfy topic `claude-agent` (buttons POST to the
    Authelia-free `/answer/<token>/` path; no answer in 4h = no). Rules for Claude: `app/rules.md`, `app/health.md`.
  - On yes, the `publisher` sidecar (only container with the GitHub App key) squash-merges the Renovate PRs Claude
    listed (`merge`; only open `renovate/*` PRs whose `validate` hasn't failed), then commits the diff, rebases onto the
    latest `main`, re-runs `kubectl kustomize` and pushes straight to `main`, closing PRs it `supersedes`: no waiting
    for CI, the same as a session at the desk. Runs end with an all-clear (listing anything that needs a human) when nothing changed.

## GitHub

- `main` is protected by `.github/rulesets/main.json` (PR + `validate` check). Admins and the agent's GitHub App bypass it.
  The App's bypass entry (`actor_type: Integration`) exists only on the live ruleset, since its id is setup info. After
  editing the JSON, re-apply it with `gh api` (PUT on the existing ruleset id) and carry that entry over:
  ```bash
  extra=$(gh api repos/{owner}/{repo}/rulesets/<id> --jq '[.bypass_actors[] | select(.actor_type == "Integration")]')
  jq --argjson extra "$extra" '.bypass_actors += $extra' .github/rulesets/main.json | gh api -X PUT repos/{owner}/{repo}/rulesets/<id> --input -
  ```
- Version updates come from Renovate, self-hosted on the cluster's runners (`.github/workflows/renovate.yaml`, its own
  GitHub App; setup in the runners README) with `.github/renovate.json5` (PRs open any day, Dependency Dashboard issue); patches
  automerge on Saturdays, and the claude-agent's Saturday `updates` run merges the rest it judges safe, majors included (never stateful
  stores' majors). That run is zero-touch: applied without the ntfy question, then a health review 30 min later.
  After a bump, trivy-operator rescans the new images: `kubectl --context=<admin> get vulnerabilityreports -n <ns> -o wide`.
- Before a chart bump, `helm template` old and new with the repo's values and check more than the diff: object kinds
  (new kyverno-policies releases add policies, e.g. `disallow-host-probes` in 3.10, which need their own
  `vpolExcludeByPolicy` entries), changed defaults, CRD stored
  versions, and every pod template against the restricted profile, Helm hook Jobs included. A hook only runs during an
  upgrade, so a denied one fails that upgrade and blocks every Kustomization behind it. The agent's `app/chartcheck.ts`
  does this for its `updates` runs.

## Workflow for any change

```bash
# 1. Diagnose (read-only)
flux --context=<admin> get kustomizations -A
flux --context=<admin> get helmreleases -A
kubectl --context=<admin> -n <ns> get pods,events
kubectl --context=<admin> -n <ns> logs deploy/<name>

# 2. Edit manifests, then validate locally (substitution vars stay literal - that's expected)
kubectl kustomize components > /dev/null && kubectl kustomize services > /dev/null
kubectl kustomize components/<cat>/<name>

# 3. Commit (conventional style: feat(scope): / fix(scope): / chore(scope):), pull --rebase, push

# 4. Reconcile and verify
flux --context=<admin> reconcile source git flux-system
flux --context=<admin> reconcile kustomization <system-name|flux-services> --with-source
flux --context=<admin> reconcile helmrelease <name> -n <ns>
```

Commit and push without asking: pushing is how changes reach the cluster.
Only stage and push files you changed in this session (`git add <paths>`, never `git add -A`/`.`); other sessions may have uncommitted work in the tree — leave it alone (use `git pull --rebase --autostash` if it blocks the rebase). `kustomize` is not installed standalone; use `kubectl kustomize`.

## Debugging cheatsheet

- Kustomization stuck "dependency not ready" -> walk the `dependsOn` chain; one failed HelmRelease blocks `flux-services`.
- HelmRelease failing upgrades -> check `flux get hr`, then `kubectl --context=<admin> describe hr`; for stuck upgrades consider `upgrade.remediation.strategy: uninstall`.
- `${var}` appearing literally in the cluster -> the Kustomization is missing `postBuild.substituteFrom` or the key is missing from the secrets repo.
- Pod can't reach something -> CiliumNetworkPolicy on either side; DNS egress rule missing is the usual culprit.
- PVC Pending/Multi-attach -> RWO volume with >1 replica or a rollout with surge; use `strategy: Recreate` or replicas 1.
