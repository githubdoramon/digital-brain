# Mentra SDK 3.2.1 patch

The application manifest opts into `com.mentra.bluetoothsdk.external_connection_owner`.
Only opted-in hosts change behavior. Digital Brain uses its own native SDK client and shared foreground runtime instead of the Expo SDK client.

The patch:

- Prevents eager SDK construction from the Expo module.
- Disables the SDK foreground service and its Bluetooth-restored/connection-loss reconnect paths.
- Skips unused phone microphone, LC3 encoder/VAD, audio-player and phone-audio-monitor initialization, plus the ten-second mic timer. The LC3 decoder is initialized only for explicit recording and freed when capture stops.
- Makes the existing OTA status query public so an interrupted installation can be reconciled after native runtime restart.

It does not disable the device protocol's connection heartbeat, bonding, connection handshake or firmware transport. The patch does not start microphone capture; the app enables the glasses microphone only for an explicit recording session. It does not enable app-initiated camera capture or scene analysis. SDK analytics is separately disabled via Expo configuration and the native SDK config.

`npm install`/`npm ci` applies this patch through the existing `patch-package` postinstall. Review/regenerate it when upgrading the pinned dependency; otherwise upstream SDK ownership can conflict with the application's retry policy.

Regenerate source-only patches with:

```sh
npx patch-package @mentra/bluetooth-sdk --include '^android/src/main/java/'
```

Never include native build outputs or downloaded AARs in the patch.

SDK 3.2.1 supplies the acknowledged LAN gallery-server command upstream; it is no longer part of this patch. Its GATT lifecycle now serializes reconnect work, so external ownership is checked before entering that path.

## React Native 0.83.10 keyboard dismissal

Android sends `keyboardDidHide` with a zero-height keyboard and the visible display frame's height as its Y coordinate. In an edge-to-edge window, treating that coordinate as a keyboard top can leave `KeyboardAvoidingView` shorter after dismissal. The patch routes hide events through the existing reset handler and discards pending measurements when a newer keyboard event has arrived.

When upgrading React Native, open a fresh Brain chat on an Android test device with a docked software keyboard available and the keyboard closed. Run `python3 mobile/scripts/test-android-chat-keyboard.py DEVICE_SERIAL` from the repository root. It checks the open keyboard gap and the input's exact resting bounds across three Back dismissals.
