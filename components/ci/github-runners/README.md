# GitHub Actions runners (ARC)

Self-hosted runners for GitHub Actions, run by the Actions Runner Controller in
runner scale set mode, one scale set per repository. Workflows use `runs-on: homelab`
in every repository; each job gets a fresh pod that is deleted when the job ends.

## Nothing is reachable from the internet

GitHub never connects to the cluster. Each repository's listener pod (arc-system) long-polls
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
| Auth | Dedicated GitHub App, no PAT. GitHub only lets repository runners register with Repository → Administration: write, which also covers repository settings, so the key is powerful: it lives only in the `arc-github-app` Secret and the listeners' copies in `arc-system`. Runner pods never see it (no service account token, Secret not mounted, API blocked). |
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

### The Docker-in-Docker variant (`homelab-dind`)

Some jobs need a Docker daemon (`docker run`, container actions such as Renovate's). A repository
can get a second scale set for those, `scale-set-dind/`, next to its normal one:

| | `homelab` | `homelab-dind` |
|---|---|---|
| Sidecar | rootless BuildKit, not privileged | rootless Docker, `privileged` but uid 1000 |
| Can | build and push images | `docker run`, `docker build`, container actions |
| Harbor push login | yes | no |
| Concurrent jobs | 2 | 1 |

`privileged` is needed because a nested container mounts its own `/proc`, which the kernel refuses while
the pod's `/proc` is masked; Kubernetes only unmasks it for a privileged container or a pod with its own
user namespace (`hostUsers: false`, needs containerd 2 on the nodes: switch to that when it is there).
Running as uid 1000 keeps most of the isolation: dockerd has no effective capabilities, and root in a job's
container is uid 1000 or a subordinate uid on the node. It is still weaker than `homelab` (no seccomp or
AppArmor, the node's `/dev` is visible), so:

- a job-start hook (`trusted-job-only.sh`) fails every job that isn't `main`'s own workflow, before its first
  step: no pull requests, no other branches;
- only use it when a job can't run on `homelab`;
- same network policy, quota, priority and one-job pods as the other runners;
- Kyverno exception `github-runners-dind` (privileged), pods named `homelab-dind-*` only.

Enable it for a repository with `runners.py repos --dind <name>` in the secrets repo.

Possible next steps to shrink it further: a Localhost seccomp profile (RuntimeDefault
plus the user-namespace syscalls) shipped by the Security Profiles Operator; Kubernetes
user namespaces (`hostUsers: false`) once k0s ships containerd 2; or gVisor as a
RuntimeClass for the runner pods.

## Layout

| Path | What |
|---|---|
| `controller.yaml`, `cilium-policy.yaml` | Controller, both namespaces, controller/listener network policy (`system-github-runners`) |
| `config/` | Shared by all scale sets: GitHub App Secret, job-start hook, PriorityClass, quota, chart source, runner network policy (`system-github-runners-config`, needs `ci-substitutions`) |
| `scale-set/` | Template for one repository's scale set (`homelab-${scale_set}`, label `homelab`). Not referenced from here: rendered once per repository by the Flux Kustomizations in the secrets repo |
| `scale-set-dind/` | Same, with a rootless Docker daemon (`homelab-dind-${scale_set}`, label `homelab-dind`), only for repositories in the secrets repo's `dind.txt` |
| secrets repo `github-runners/` | `repos.yaml` (one Kustomization per repository, sets `scale_set` and `github_config_url`), generated by `runners.py` |

## Which repositories get runners

Personal accounts have no account-wide runners, so each repository has its own scale
set: one listener pod (about 30 MiB) each, and `maxRunners: 2` each. The namespace
quota caps all of them together at 4 runner pods (by memory and disk: two `homelab` plus one `homelab-dind`); jobs beyond that wait in GitHub's queue.

`runners.py repos` in the secrets repo lists your own, non-archived, non-fork
repositories, **private only**: on a public repository a pull request from a fork
would run its own code on these runners. (`--include-public` exists; only use it with
"Require approval for all external contributors" set in that repository.) Re-run it
after creating or archiving a repository and push; the Kustomizations follow, and a
removed repository's scale set is uninstalled and unregistered from GitHub.

Repositories you are only a collaborator on can't be covered: registering a runner
needs admin rights on the repository.

## Enabling

1. Create a GitHub App under your account: no webhook, one permission, Repository →
   Administration: Read and write. Install it on the repositories that get runners
   (or all), note the App ID and the installation ID (the number in the installation's
   settings URL), and generate a private key.
2. In the secrets repo:
   ```bash
   github-runners/runners.py app --app-id <id> --installation-id <id> --key <file.pem>
   ```
   It writes `flux-substitutions/ci.yaml` (Secret `ci-substitutions`) and enables
   `github-runners`. Commit and push, then delete the downloaded key.
3. Uncomment `system-github-runners-config.yaml` in `kustomization.yaml` here and push. Check:
   ```bash
   flux --context=<admin> get kustomizations | grep github-runners
   kubectl --context=<admin> -n arc-system get pods                 # one listener per repository
   kubectl --context=<admin> -n arc-runners get autoscalingrunnersets
   ```
   Each repository shows the scale set under Settings → Actions → Runners.

## Using it in a workflow

Every repository's CI runs here (`runs-on: homelab`), and images and artifacts go to Harbor,
never to GHCR or GitHub (no Packages, no GitHub Actions cache: use registry cache in Harbor).
Each runner gets `$HARBOR_REGISTRY` (the Harbor host) and the `robot$homelab+push` login from
the cluster, so workflows carry no registry host name or credentials:

```yaml
jobs:
  image:
    runs-on: homelab
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v5
      - id: reg
        run: echo "image=$HARBOR_REGISTRY/homelab/<image>" >> "$GITHUB_OUTPUT"
      - uses: docker/setup-buildx-action@v3
        with:
          driver: remote
          endpoint: tcp://127.0.0.1:1234
      - uses: docker/build-push-action@v6
        with:
          platforms: linux/amd64
          push: true
          tags: ${{ steps.reg.outputs.image }}:latest
          cache-from: type=registry,ref=${{ steps.reg.outputs.image }}:buildcache
          cache-to: type=registry,ref=${{ steps.reg.outputs.image }}:buildcache,mode=max,image-manifest=true,oci-mediatypes=true
```

`docker buildx build` and `docker build` also work directly (a job-start hook selects
the BuildKit builder and installs the Harbor login). There is no docker daemon: `docker run`,
job `container:` and `services:` don't work, and images can't be `--load`ed. To test or scan a
built image, export it (`outputs: type=oci,dest=...,tar=false`), scan the directory
(`oci-dir:`), and run a smoke test as a BuildKit step on top of it
(`--build-context app=oci-layout://<dir>:<tag>`); the stalkarr repository does both.
No multi-arch builds: QEMU needs a privileged container.

Runner egress reaches Harbor (Traefik on 8443, only for the Harbor hostname by TLS SNI) and the
public internet on 80/443.

## Public repositories

Not added by default (fork pull requests would run their code here). `runners.py repos --public
<name>` adds one; first set the repository to require approval for **all** external contributors'
workflow runs (Settings → Actions → General, or the `fork-pr-contributor-approval` API).

## Renovate

`.github/workflows/renovate.yaml` runs Renovate on `homelab-dind`; the hosted Mend app is not used. It acts as
its own GitHub App, so its pull requests trigger `validate`. Setup, once:

1. Create a GitHub App without a webhook. Repository permissions: Contents, Pull requests, Issues, Workflows,
   Commit statuses and Checks read and write; Administration and Dependabot alerts read. Install it on this
   repository only and generate a private key. It must not be in the main ruleset's bypass list.
2. Create the environment `renovate`, limited to the `main` branch, with the key as secret
   `RENOVATE_PRIVATE_KEY`, so no other branch's workflow can read it. Delete the downloaded key.
3. Set `renovate_bot_login` (`<app slug>[bot]`) in `claude-agent-substitutions`: the claude-agent only merges
   pull requests by that account.
4. Set the repository variable `RENOVATE_CLIENT_ID` to the App's client ID. This switches the workflow on.

Then `gh workflow run renovate -f dry_run=true` logs what it would do without changing anything. Never raise
`LOG_LEVEL` in the workflow: on a public repository its logs are public, and debug logs include the home IP address.
For details, run it locally in a checkout; it only looks updates up:

```bash
docker run --rm -v "$PWD:/repo:ro" -w /repo -e RENOVATE_PLATFORM=local -e RENOVATE_DOCKER_MAX_PAGES=10 -e LOG_LEVEL=debug \
  -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0='*' ghcr.io/renovatebot/renovate:45
```

Two Renovate instances must never run on the same repository: they use the same branch names.
