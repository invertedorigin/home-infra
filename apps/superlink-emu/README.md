# superlink-emu

Experimental. A virtual **UniFi SuperLink gateway** with virtual **USL-Entry** door
sensors fed from Home Assistant, so the Matter-over-Thread door sensors HA already
manages show up in UniFi Protect and can be used by Alarm Manager.

```
Matter/Thread door sensors -> HA -> superlink-emu (fake USL-G2-Gateway, sysid 0xaeaa)
                                        |-> virtual USL-Entry per door
                                        `-> Protect (adopts gateway + sensors) -> Alarm Manager
```

Protocol notes come from reading the UniFi Protect 7.3.74 bundle on the console
(read-only). The source lives in `base/app/` and ships as a ConfigMap on a stock
Python image; dependencies are pip-installed by an init container at startup.

## How it talks to Protect

- **Gateway adoption** (same path as cameras): it dials `wss://10.0.1.1:7442/camera/1.0/ws`
  (subprotocol `secure_transfer`, headers `camera-mac` / `camera-model: 0xaeaa` / …).
  Unadopted, Protect rejects it but lists it as adoptable. On **Adopt**, Protect POSTs
  `https://<ip>/api/1.2/manage` with a token; the emulator reconnects with `?token=`.
- **LoRa bridge**: once adopted, Protect connects to `wss://<ip>:8571` (UCP4) and runs
  `bridgeInfoGet` / `keyExchange` / `authorize` / `discoveryStart`. The emulator answers,
  then beacons a `discoveryResult` per virtual sensor (sysid 44692 = USL-Entry-US).
  Since Protect 7.4 the `authorize` response must carry `secretbox(sha256(bridge cert), nonce+1, K)`
  where K is the X25519/BLAKE2b session key (see `app/handshake.py`).
- **Firmware**: report the current releases (gateway 1.23.0, USL-Entry 1.2.0). A version newer
  than the latest release makes Protect push a firmware "revert".
  An older one makes Protect send `UpdateFirmwareRequest` every ~10 min forever (the emulator
  acks but never changes version). The logged request payload names the wanted `version=`;
  bump `gateway.firmware` in `config.json` to it when Protect ships a new SuperLink release.
- **Sensors**: adopting a sensor in Protect runs the real LoRa app-layer exchange
  (`ADOPT_REQUEST` -> `ADOPT_RESPONSE`, `DEVICE_INFO`, property sync). Door changes are
  sent as `PROPERTY_REPORT` with `ENTRY_DETECTED` (property 15); battery comes from HA.

## Prerequisites

1. UniFi DHCP reservation for MAC `6e:e0:ec:5f:3b:67`.
2. Doppler key `SUPERLINK_EMU_HA_TOKEN`: a Home Assistant long-lived access token.
   Optional for the first adoption; without it the sensors don't follow HA.

## Adopt

1. In Protect, **UniFi Devices**: adopt the new **USL G2 Gateway**.
2. The virtual sensors (Front Door, Patio Door, Garage Door) appear as adoptable
   **USL Entry** devices. Adopt each one.
3. Add them to an Alarm Manager arm profile.

## Debug

Loopback-only status / manual control:

```sh
kubectl -n superlink-emu port-forward deploy/superlink-emu 8099
curl -s 127.0.0.1:8099/status | jq
curl -s -X POST 127.0.0.1:8099/sensors/<mac>/open    # or /closed
```

Sensors, the gateway model and the controller are set in `base/config.json`.
State (`/data`) holds the device certificate that Protect pins; if it's lost,
remove the gateway in Protect and adopt again.
