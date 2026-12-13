# Harbor

Container registry at `harbor.${domain}` (LAN only, Harbor's own login, no Authelia), for two things:

1. **Pull-through cache** for Docker Hub (rate limits), GHCR, Quay and registry.k8s.io.
2. **Our own images** in the `homelab` project: `harbor.${domain}/homelab/<image>:<tag>`.

Own images are built only by CI on the cluster's runners (`components/ci/github-runners`), never
published to GHCR or GitHub.

## How the cluster uses it

No image names change. The `registry-mirror` DaemonSet (`config/registry-mirror.yaml`) writes containerd
mirror config on every node:

```
docker.io       -> https://harbor.${domain}/v2/dockerhub   (proxy project "dockerhub")
ghcr.io         -> https://harbor.${domain}/v2/ghcr
quay.io         -> https://harbor.${domain}/v2/quay
registry.k8s.io -> https://harbor.${domain}/v2/k8s
```

So `image: busybox:1.37` is pulled through Harbor and cached. The upstream registry is still the
`server`, so if Harbor is down or can't serve an image, containerd pulls directly as it does today.
That also avoids a circular dependency: Harbor's own images come from Docker Hub.

Own images are pulled by their full name. The `homelab` project is public (anonymous pull, LAN only),
so no `imagePullSecrets` are needed. Pushing needs the `robot$homelab+push` account: the runner pods get
its login from the cluster (Secret `harbor-push` in `arc-runners`) and `$HARBOR_REGISTRY` as the host,
so workflows push with no credentials or host name of their own:

```yaml
runs-on: homelab
steps:
  - id: reg
    run: echo "image=$HARBOR_REGISTRY/homelab/<image>" >> "$GITHUB_OUTPUT"
  - uses: docker/setup-buildx-action@v3
    with: {driver: remote, endpoint: "tcp://127.0.0.1:1234"}
  - uses: docker/build-push-action@v6
    with:
      push: true
      tags: ${{ steps.reg.outputs.image }}:latest
      cache-from: type=registry,ref=${{ steps.reg.outputs.image }}:buildcache
      cache-to: type=registry,ref=${{ steps.reg.outputs.image }}:buildcache,mode=max,image-manifest=true,oci-mediatypes=true
```

## Retention and size

`configure.py` sets, per project: proxy caches keep artifacts pulled in the last 14 days (every pod start
re-resolves its image through the cache, so anything running stays), `homelab` keeps the 10 most recently
pushed artifacts per repository (the `buildcache` tag counts as one). Retention runs Saturday 03:00, GC at
04:00 frees the blobs. The registry PVC is 100Gi on the NAS; the cluster's whole image set was about 30 GiB
compressed (107 image versions on the nodes) when Harbor was enabled.

## Layout

| File | What |
|---|---|
| `harbor.yaml` | Namespace, HelmRepository, HelmRelease (goharbor `harbor` chart), admin password and secret key Secrets |
| `database.yaml` | PostgreSQL (`Cluster` harbor-db, run by `storage/cloudnative-pg`), its owner Secret and network policy |
| `cilium-policy.yaml` | Ingress from Traefik on 8080, metrics on 8001; egress HTTPS to upstream registries |
| `config/app/configure.py` | Harbor configuration from code, via the API: proxy registries and projects, `homelab` project, push robot, weekly GC |
| `config/harbor-config.yaml` | CronJob running `configure.py` every 30 min |
| `config/registry-mirror.yaml` | Node DaemonSet that writes the containerd mirror config (Kyverno exceptions already in `kyverno-policies.yaml`) |

`system-harbor-config` depends on `system-harbor`, so the mirrors switch on only after Harbor is Ready.

## Secrets (`storage-substitutions`)

Generated when Harbor was enabled (random, never printed): `harbor_admin_password` (UI `admin`, also
the config job), `harbor_secret_key` (16 characters, encrypts stored registry credentials: **never change
it**), `harbor_db_password`, `harbor_push_robot_secret`. Optional, empty for now:
`harbor_dockerhub_username` / `harbor_dockerhub_token` (Docker Hub account + read-only token for the higher
pull limit).

## Checks

```bash
kubectl --context=<admin> -n harbor create job --from=cronjob/harbor-config harbor-config-now   # "in sync"
kubectl --context=<admin> -n registry-mirror logs ds/registry-mirror                            # files written
```
Nodes resolve `harbor.${domain}` through the LAN resolver (containerd doesn't use cluster DNS); k0s merged the
drop-in without a restart (`config_path` in `/run/k0s/containerd-cri.toml`). Tested when enabled: uncached
Docker Hub and GHCR images land in the `dockerhub`/`ghcr` projects, and with `harbor-core` scaled to 0 the
same kind of pull falls back to the upstream registry.

## Open points

- **Traefik encoded characters:** `websecure` sets `allowEncodedPercent=false`. The Harbor UI double-encodes
  nested repository names (`library%252Fnginx`), so the UI pages for those repositories return 400.
  Pulls and pushes are not affected. Options: allow encoded percent on `websecure`, or give Harbor its own entrypoint.
- **Large pushes:** Traefik v3's default entrypoint `readTimeout` is 60s. Very large layers on a slow link
  could hit it; raise `respondingTimeouts.readTimeout` if pushes fail.
- **containerd 2:** the drop-in uses the containerd 1.7 format (`version = 2`, `io.containerd.grpc.v1.cri`).
  k0s releases that ship containerd 2 refuse to start with it. Convert it to `version = 3` /
  `io.containerd.cri.v1.images` in `registry-mirror.yaml` **before** that k0s upgrade.
- **Storage:** 100Gi registry PVC on the NAS (default StorageClass, daily TrueNAS snapshots; no offsite backup).
  Cached images can be pulled again, and own images are rebuildable from Git.
- **Quay:** Harbor's `quay` adapter can't back a proxy project; quay.io uses the generic `docker-registry` type.
- **Disabling Harbor:** the mirror config stays on the nodes (pulls still work through the upstream fallback,
  just a little slower). Remove `/etc/k0s/containerd.d/registry-mirrors.toml` and `certs.d/` on each node.
  Disabling the HelmRelease also deletes its PVCs, but the NAS volumes are kept (Retain).
- **Metrics:** no VMPodScrape for port 8001 yet, and no Homepage tile.
- **Login:** Harbor uses local users (admin and robots). Authelia OIDC is possible, but Harbor only switches
  auth mode while it has no local users besides admin; decide that before creating any.
