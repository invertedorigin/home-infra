# unifi-protect-ai

Self-hosted UniFi Protect **AI Key** using
[unifi-protect-local-ai](https://github.com/Olli0103/unifi-protect-local-ai)
(unofficial, experimental). It captions Protect events with a vision model on
the in-cluster Ollama. Search, faces, plates and AI Port stay disabled.

## How it runs

- Image: built by `.github/workflows/build-local-aikey.yaml` from a pinned
  upstream commit into the private `ghcr.io/invertedorigin/local-aikey` package.
- LAN identity: Multus macvlan (`macvlan-conf-dhcp-sbr`) with a fixed MAC. The
  init container routes the controller IP (`configmap.yaml`) out `net1` so
  Protect sees the Key's own address. Management is HTTPS 8080; discovery is UDP 10001.
- State: `/state` on `local-aikey-state` (identity, keys, trust), backed up daily by Volsync.
- The pod idles until `/state/key/config.json` exists. `touch /state/hold` pauses it.

## Prerequisites

1. Doppler keys `GHCR_USERNAME`, `GHCR_PULL_TOKEN` (PAT with `read:packages`),
   and `CLOUDFLARE_R2_URL_UNIFI_PROTECT_AI`.
2. Run the build workflow once; confirm the tag matches `deployment.yaml`.
3. UniFi DHCP reservation for MAC `46:f4:92:b6:82:23`. That address is `DEVICE_IP` below.
4. Ollama running (`apps/ollama/overlays/apps`, CPU only). It pulls
   `qwen2.5vl:3b` on start; check with
   `kubectl -n ollama exec deploy/ollama -- ollama list`.
5. The Protect console's control certificate SHA-256, verified on the console itself.
   Protect 7.3.x is the tested line; 7.4.110/7.4.114 need upstream's
   explicit unverified-version opt-in.

## First-time setup

```sh
POD=$(kubectl -n unifi-protect-ai get pod -l app.kubernetes.io/name=local-aikey -o name)
kubectl -n unifi-protect-ai exec -it "$POD" -- local-aikey setup \
  --directory /state/key --controller 10.0.1.1 --device-ip DEVICE_IP \
  --bind 0.0.0.0 --https-port 8080 \
  --protect-version PROTECT_VERSION --control-profile device-service \
  --controller-fingerprint VERIFIED_SHA256 \
  --provider ollama --model qwen2.5vl:3b \
  --base-url http://ollama.ollama.svc.cluster.local:11434 \
  --allow-remote --allow-insecure-http \
  --worker-timeout-seconds 300 --caption-timeout-seconds 240 --max-images 1 \
  --ffmpeg-path /usr/bin/ffmpeg --request-mp4-exports --linux-discovery
kubectl -n unifi-protect-ai exec -it "$POD" -- local-aikey trust \
  --config /state/key/config.json --channel control --fingerprint VERIFIED_SHA256
kubectl -n unifi-protect-ai exec -it "$POD" -- local-aikey check --config /state/key/config.json
kubectl -n unifi-protect-ai rollout restart deploy/local-aikey
```

Then adopt the new device in Protect and enable captions for one camera
(upstream `docs/deployment.md`, section 4). Never rerun `setup` over an
existing `/state/key`; the long timeouts match upstream's CPU profile.
