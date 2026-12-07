#!/usr/bin/env bash
# Writes a read-only kubeconfig for the cluster-viewer service account.
# Run with an admin kubeconfig; the viewer itself cannot read its token.
#
#   apps/cluster-viewer/make-kubeconfig.sh [output-file]
set -euo pipefail

readonly output="${1:-cluster-viewer.kubeconfig}"
readonly server="${CLUSTER_VIEWER_SERVER:-https://k8s.home.arpa:6443}"
readonly namespace="cluster-viewer"
readonly secret="cluster-viewer-token"

token=""
for _ in $(seq 1 30); do
	token="$(kubectl -n "${namespace}" get secret "${secret}" \
		-o jsonpath='{.data.token}' 2>/dev/null || true)"
	[[ -n ${token} ]] && break
	sleep 2
done
if [[ -z ${token} ]]; then
	echo "Secret ${namespace}/${secret} has no token yet; has Argo CD synced the app?" >&2
	exit 1
fi

ca_file="$(mktemp)"
trap 'rm -f "${ca_file}"' EXIT
kubectl -n "${namespace}" get secret "${secret}" \
	-o jsonpath='{.data.ca\.crt}' | base64 --decode >"${ca_file}"

umask 077
rm -f "${output}"
export KUBECONFIG="${output}"
kubectl config set-cluster home-infra \
	--server="${server}" \
	--certificate-authority="${ca_file}" \
	--embed-certs=true >/dev/null
kubectl config set-credentials cluster-viewer \
	--token="$(printf '%s' "${token}" | base64 --decode)" >/dev/null
kubectl config set-context cluster-viewer@home-infra \
	--cluster=home-infra \
	--user=cluster-viewer >/dev/null
kubectl config use-context cluster-viewer@home-infra >/dev/null

echo "Wrote ${output} (mode 0600)."
