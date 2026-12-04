# keystone

[Keystone](https://github.com/seeARMS/keystone) (unofficial, community) running as a
virtual UniFi Protect **AI Key**: event descriptions via the in-cluster Ollama
and Find Anything search with local CLIP, on CPU. Faces, plates, speech-to-text
and the virtual AI Port are off (see `configmap.yaml`).

## How it runs

- Image: `ghcr.io/seearms/keystone-aio`, pinned by tag and digest. It bundles
  Keystone and the PostgreSQL + pgvector database Protect uses for Find Anything.
- LAN identity: Multus macvlan (`macvlan-conf-dhcp-sbr`), MAC `6e:e0:ec:5f:3b:66`.
  Protect needs 8080, 5432 and UDP 10001 on that IP. The init container routes the
  controller IP out `net1` so adoption and `pg_hba.conf` see Protect's real address.
- Config: `configmap.yaml` is mounted read-only at `/etc/keystone/config.yaml`.
- State: `/data` on `keystone-data` (identity, models, PostgreSQL), backed up daily by Volsync.
- Dashboard: loopback only. `kubectl -n keystone port-forward deploy/keystone 8088`,
  then open <http://127.0.0.1:8088>.

## Prerequisites

1. Doppler key `CLOUDFLARE_R2_URL_KEYSTONE` (Volsync restic repository).
2. UniFi DHCP reservation for MAC `6e:e0:ec:5f:3b:66`.
3. Ollama running (`apps/ollama/overlays/apps`) with `qwen2.5vl:3b`.

## Adopt

1. In Protect, **UniFi Devices**: adopt the new **AI Key** (factory login `ubnt` / `ubnt`;
   Protect rotates it).
2. **Settings → Intelligence → Basic Understanding**: turn it on and select cameras
   (G4 and newer with smart detections). With **Selected Only**, toggle Object Indexing
   and AI Summary per camera.
3. Check the dashboard: each service card shows Ready, Off, or the error.

If Protect says "Connected to another console", scale the Deployment to 0 and run
`keystone reset-adoption --yes` against `/data` (see the upstream README).
