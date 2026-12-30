# Companion controls

In Duet's Companion panel, pair your phone and open **Device features**.
Enable **Phone status**, **Find devices**, or **Media controls** for that
phone. Enable the corresponding features in the phone companion app.

- **Phone status** shows the reported battery percentage and charging state.
  Duet shows a low-battery alert when the phone reports its threshold or the
  reported charge reaches 15 percent. The tray also alerts when charging
  starts or stops.
- **Find devices** sends a request to ring your phone. Use the same button to
  send the companion's stop request. When a phone requests Find my PC, Duet
  shows an alert and plays the system beep for up to 30 seconds. Close the
  alert to silence it.
- **Media controls** plays, pauses, or skips to the next track on a supported
  phone player. Start a player on the phone, then use **Refresh players** in
  Duet if needed. From the phone, select **Duet PC media** to control the PC's
  current system media session.

Windows PC control uses
[Global System Media Transport Controls](https://devblogs.microsoft.com/oldnewthing/20231108-00/?p=108980%2F)
with the [Python WinRT](https://pywinrt.readthedocs.io/en/latest/installing/)
package `winrt-Windows.Media.Control`. Linux PC control requires
[`playerctl`](https://github.com/altdesktop/playerctl) and a player that
exposes MPRIS in the desktop D-Bus session. PC playback control is unavailable
when the platform bridge is missing. Start media in a player that integrates
with the OS controls and refresh on the phone if needed.

Duet exchanges player names, playback state, and supported controls in
memory. Status and player information are cleared when the phone disconnects
or the feature is disabled. The PC media bridge exposes playback controls
only. Packet formats are based on the
[KDE Connect protocol reference](https://invent.kde.org/network/kdeconnect-meta/-/blob/master/protocol.md).

## Real-device checklist

- Pair a phone and confirm that each feature starts disabled. With two paired
  phones, enable each feature for one and check that the other stays disabled.
- Confirm the battery percentage, disconnect and reconnect the charging cable,
  and check the tray notices. Check the low-battery alert if practical.
- Ring a phone and stop the ring from Duet. Use Find my PC from the phone,
  dismiss the alert from Duet, then repeat and check the automatic timeout.
- Start media on Android. Play, pause, and skip from Duet. Start media in a
  supported Windows or Linux player and repeat from the phone.
- Disconnect and reconnect the phone. Confirm that status and player controls
  follow the connected device and that disabled features remain off.
