# Android Companion

Duet uses the KDE Connect app on Android for companion pairing. Both devices need to be on the same trusted network. Android Companion discovery starts when you choose **Start discovery** in Duet. On iPhone, use **Browser Sharing** for files and text.

## Connect a phone

1. Install and open KDE Connect on the Android phone.
2. In Duet, open **Android Companion**. Select your Wi-Fi, Ethernet or hotspot address under **Private network**, then choose **Start discovery**.
3. Select the phone in Duet and choose **Request pairing**, or select the PC in KDE Connect and send a pairing request from the phone.
4. Compare the verification code shown on both screens if KDE Connect shows one. Approve on the receiving device when the code matches and you initiated the request. Reject unexpected requests or mismatching codes.
5. Once the phone is paired, Duet reconnects when it returns to the same network while discovery is running. **Stop discovery** disconnects the companion and retains trusted devices. **Unpair** removes trust for the selected device.

If the devices cannot find each other, open KDE Connect on the phone and refresh both device lists. Make sure both devices use the same LAN and the access point allows clients to reach each other. On Windows, allow Duet in the firewall for the **Private** profile. Where firewall rules are managed by port, allow UDP port 1716 and TCP ports 1716–1764 on the trusted network. See the [network troubleshooting guide](network.md) for local network setup.

## Physical-device checklist

Use a test phone and generated data. Record the desktop platform, Android version and KDE Connect app version with the results.

- [ ] Launch Duet and check that companion discovery is off. Start and stop Browser Sharing while companion discovery stays off.
- [ ] Start companion discovery on the selected private network. Refresh the desktop and Android lists and check that each device appears on the other. If available, repeat over a hotspot.
- [ ] Request pairing from Duet. Compare both displayed codes if available, approve in KDE Connect and check that Duet shows **Connected**.
- [ ] Unpair, request pairing from Android, and reject in Duet. Check that neither device shows the connection as paired. Repeat the request, compare the verification code and approve in Duet.
- [ ] Disconnect the phone from Wi-Fi and confirm the device becomes offline. Reconnect it to the same network and check that Duet reconnects without another pairing prompt.
- [ ] Stop and restart discovery. Confirm the trusted device reconnects. Quit and reopen Duet, then confirm discovery is off until you start it.
- [ ] With both modes running, stop companion discovery and verify Browser Sharing still works.
- [ ] With discovery running, remove the selected PC network address and verify discovery stops. Rejoin the trusted network and restart discovery.
- [ ] On Windows, confirm a network marked **Public** is excluded from the selector.
- [ ] Unpair from Android and verify Duet removes its paired status. Repeat with Duet initiating the unpair.
