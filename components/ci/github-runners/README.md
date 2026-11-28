# GitHub Actions runners (ARC)

Self-hosted runners for GitHub Actions, run by the Actions Runner Controller in
runner scale set mode. Workflows use `runs-on: homelab`; each job gets a fresh pod
that is deleted when the job ends.

## Nothing is reachable from the internet

GitHub never connects to the cluster. The listener pod (arc-system) long-polls
GitHub's Actions service over outbound HTTPS for queued jobs, asks the controller
for a runner pod, and that pod pulls its one job the same way. No webhook, no
Ingress, no Cloudflare route, no open port, no public IP needed.

```
GitHub Actions  <── outbound HTTPS (long-poll) ──  listener (arc-system)
      ^                                                  │ scales
      └──── outbound HTTPS: job, logs, artifacts ──  runner pod (arc-runners)
```

## Lockdown

| Layer | What |
|---|---|
| Auth | Dedicated GitHub App, only the runner-registration permission. No PAT. |
| RBAC | Controller watches only `arc-runners` (Roles, no ClusterRole). Runner pods get no service account token. |
| Network | Controller/listener: Kubernetes API + GitHub by FQDN, no ingress. Runners: DNS and public internet on TCP 80/443 only; LAN, nodes, cluster pods and the API are cut out; no ingress. Build steps share the pod network, so the same applies inside `docker build`. |
| Pods | Ephemeral, one job each, priority below every workload (never preempts, evicted first), namespace quota, not on the control-plane node. |
| Runner container | Restricted profile: non-root, no capabilities, no privilege escalation (its passwordless `sudo` refuses to run). |
| BuildKit sidecar | Rootless BuildKit (uid 1000), build steps run as root inside a user namespace mapped to unprivileged host uids. Listens on the pod's loopback only. |

The one relaxation is the BuildKit sidecar: creating a user namespace needs
seccomp and AppArmor `Unconfined` and `SETUID`/`SETGID` with privilege escalation
for `newuidmap`. Tested on these nodes: the runtime's default seccomp profile
blocks it, and BuildKit's full process sandbox can't mount `/proc` in a pod, hence
`--oci-worker-no-process-sandbox`. The Kyverno exception is limited to pods named
`homelab-*` in `arc-runners` (`security/kyverno/config/kyverno-policies.yaml`).
No privileged container, no docker socket, no host mounts.

Possible next steps to shrink it further: a Localhost seccomp profile (RuntimeDefault
plus the user-namespace syscalls) shipped by the Security Profiles Operator; Kubernetes
user namespaces (`hostUsers: false`) once k0s ships containerd 2; or gVisor as a
RuntimeClass for the runner pods.

## Which repositories can use it

A scale set registers at one URL (`arc_github_config_url`):

- **An organization** (`https://github.com/<org>`): every repository in it. Its
  Default runner group refuses public repositories unless that is turned on in the
  organization settings, so keep it off. Personal accounts have no account-wide runners;
  move the repositories into a (free) organization to cover them all with one scale set.
- **One repository** (`https://github.com/<owner>/<repo>`): that repository only. For more,
  copy the HelmRelease in `config/runners.yaml` with another name, URL variable and
  Kyverno name prefix.

Repositories you are only a collaborator on can't be covered: registering a runner
needs admin rights on the repository or its organization.

Never use these runners for public repositories: a pull request from a fork would run
its own code on them.

## Enabling

1. Create a GitHub App (owned by the organization, or by your account for repository
   scope), no webhook, permissions:
   - organization scope: Organization → Self-hosted runners: Read and write;
   - repository scope: Repository → Administration: Read and write.
   Install it on the organization / repositories and generate a private key.
2. In the secrets repo, add `flux-substitutions/ci.yaml` (Secret `ci-substitutions`, same
   shape as the other substitution Secrets, listed in that kustomization) with:
   - `arc_github_config_url`
   - `arc_github_app_id_b64`, `arc_github_app_installation_id_b64`,
     `arc_github_app_private_key_b64` (base64, see `config/runners.yaml`)
3. Uncomment `system-github-runners-config.yaml` in `kustomization.yaml`, push, then check:
   ```bash
   kubectl --context=<admin> -n arc-system get pods          # a homelab-...-listener pod
   kubectl --context=<admin> -n arc-runners get autoscalingrunnerset,ephemeralrunners
   ```
   The scale set shows up under Settings → Actions → Runners in GitHub.

## Using it in a workflow

```yaml
jobs:
  image:
    runs-on: homelab
    permissions:
      contents: read
      packages: write
    steps:
      - uses: actions/checkout@v5
      - uses: docker/setup-buildx-action@v3
        with:
          driver: remote
          endpoint: tcp://127.0.0.1:1234
      - uses: docker/login-action@v3
        with:
          registry: ghcr.io
          username: ${{ github.actor }}
          password: ${{ secrets.GITHUB_TOKEN }}
      - uses: docker/build-push-action@v6
        with:
          push: true
          tags: ghcr.io/${{ github.repository }}:${{ github.sha }}
```

`docker buildx build` and `docker build` also work directly (a job-start hook selects
the BuildKit builder). There is no docker daemon: `docker run`, job `container:` and
`services:` don't work, and images can't be `--load`ed; push them instead.

Registry credentials stay in GitHub (Actions secrets), never in the cluster. When Harbor
(`components/storage/harbor`) is enabled, uncomment the Traefik rule in
`config/cilium-policy.yaml` (and allow `arc-runners` in Traefik's policy) to push to it.
