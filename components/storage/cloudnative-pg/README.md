# CloudNativePG

Runs every PostgreSQL in the cluster. Don't add a plain `postgres` Deployment: give the app a `Cluster`
next to its manifests. Template: `services/media/getting/dispatcharr/database.yaml`.

| Choice | Why |
|---|---|
| `instances: 1`, `enablePDB: false` | All storage is one NAS, so a replica adds memory use but no safety. The operator's disruption budget would block node drains for a single instance. |
| `storageClass: nas-iscsi` | Each volume gets the daily TrueNAS snapshot kept 14 days, like every other database; no extra `ScheduledBackup`. |
| Image `ghcr.io/cloudnative-pg/postgresql:<version>-standard-trixie` | `standard` has all locales; `minimal` has only C.UTF-8. Renovate updates `imageName`. |
| Secret of type `kubernetes.io/basic-auth` with the app's user | The operator keeps the role's password equal to it. |

Each `Cluster` also needs, in its namespace: a CiliumNetworkPolicy for pods labelled `cnpg.io/cluster` (egress to the
Kubernetes API on 6443; ingress on 8000 from `cnpg-system`, 5432 from the app, 9187 from `victoriametrics`).
Apps connect to the Service `<cluster>-rw`.

## Upgrading PostgreSQL

Minor versions: change the tag; the pod restarts. Major versions: change the tag too; the operator runs
`pg_upgrade` offline in a Job. If that fails, put the old tag back and the operator restarts the old version on the
untouched data. Dump the database first, and check that the app's own backup tools can talk to the new version
(`pg_dump` refuses a newer server).

## Moving an existing database in

Create the `Cluster` with `bootstrap.initdb.import` (type `microservice`) and the old server in
`externalClusters`, with the app stopped: the operator dumps and restores it, also across major versions. Remove
both stanzas afterwards, or the cluster can't be created again from Git.

## Checks

```bash
kubectl --context=<admin> get clusters.postgresql.cnpg.io -A
kubectl --context=<admin> -n <ns> exec -it <cluster>-1 -c postgres -- psql <database>
```
