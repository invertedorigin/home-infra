# Cluster viewer

The `core-infra` ApplicationSet discovers this app from its overlay and creates
`core-infra-cluster-viewer`. It provides a read-only `cluster-viewer` service
account for off-cluster tools such as `kubectl` and `k9s` on a workstation.

## Access

The service account is bound to two ClusterRoles:

- Kubernetes' built-in `view` role, for namespaced workloads, ConfigMaps, events,
  pod logs and any custom resources whose operators aggregate into `view`.
- `cluster-viewer-extra`, for nodes, persistent volumes and the cluster-scoped
  and custom resource API groups used in this repository.

Both roles grant only `get`, `list` and `watch`. The core API group is listed
resource by resource, so Secrets are never matched by a wildcard. The account
cannot read Secrets, exec into pods, port-forward, proxy to services or nodes,
create tokens or change anything. ConfigMaps and pod specs remain readable, so
keep credentials in Secrets.

Custom resource groups added later are not visible until they are added to
`cluster-viewer-extra` or their operator aggregates them into `view`. Check that
a new group's resources hold no credentials before adding it.

## Kubeconfig

`cluster-viewer-token` is a long-lived service account token Secret. It stays
valid until the Secret is deleted. To rotate it, delete the Secret and let
Argo CD recreate it, then regenerate the kubeconfig.

With an admin kubeconfig, after Argo CD syncs the app:

```sh
apps/cluster-viewer/make-kubeconfig.sh cluster-viewer.kubeconfig
```

The output is ignored by Git and written with mode `0600`. It targets
`https://k8s.home.arpa:6443`; set `CLUSTER_VIEWER_SERVER` to use another
address. Copy the file to the workstation as `~/.kube/config`, then verify:

```sh
kubectl get nodes
kubectl auth can-i list secrets --all-namespaces   # no
kubectl auth can-i create pods/exec -n default     # no
```
