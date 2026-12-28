# Mentra SDK 3.5.0 patch

The application manifest opts into `com.mentra.bluetoothsdk.external_connection_owner`. Digital Brain creates its native client inside the shared foreground runtime. The SDK handles link-loss reconnect and pairing state through that client.

The patch:

- Prevents eager Expo client construction and the SDK foreground service.
- Suppresses the SDK's separate Bluetooth-restored kickoff. The host starts the saved connection on eligible startup and Bluetooth restoration.
- Skips unused phone microphone, LC3 encoder, audio player and phone-audio monitoring. The capture path initializes the LC3 decoder on demand and frees it when capture stops.
- Disables the SDK mic timer, mic intent restoration on reconnect and LC3 packet logging for the host.
- Exposes the existing Kotlin OTA status query and full glasses status for native OTA recovery and pairing/audio state.

`npm install` and `npm ci` apply the patch through `patch-package`. SDK analytics is disabled in Expo configuration and the native client. When upgrading, check each guard against the new upstream implementation and keep the SDK's link-loss scan, heartbeat, pairing and firmware transport active.

Regenerate the source patch with:

```sh
npx patch-package @mentra/bluetooth-sdk --include '^android/src/main/java/'
```

## React Native 0.83.10 keyboard dismissal

Android sends `keyboardDidHide` with a zero-height keyboard and the visible display frame's height as its Y coordinate. In an edge-to-edge window, treating that coordinate as a keyboard top can leave `KeyboardAvoidingView` shorter after dismissal. The patch routes hide events through the existing reset handler and discards pending measurements when a newer keyboard event has arrived.

When upgrading React Native, open a fresh Brain chat on an Android test device with a docked software keyboard available and the keyboard closed. Run `python3 mobile/scripts/test-android-chat-keyboard.py DEVICE_SERIAL` from the repository root. It checks the open keyboard gap and the input's exact resting bounds across three Back dismissals.

## Audio Studio 3.1.1 Android device detection

The Expo plugin writes `enableDeviceDetection` to Android application metadata.
The native module requires that setting and Bluetooth permission before starting
automatic device monitoring. Digital Brain opts out because monitoring may open
the hands-free audio channel on newly connected accessories while dictation is
idle. Mentra still uses the shared Bluetooth permission, and foreground chat
dictation still uses Audio Studio's recorder.

The patch includes the plugin source and both shipped plugin builds. When
upgrading Audio Studio, verify the merged manifest retains the opt-out and
Mentra's Bluetooth permissions.
