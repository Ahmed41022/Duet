# Companion clipboard and sharing

Pair a phone in the desktop Companion panel. Enable **Clipboard sync** and
**Receive shares** individually for each phone you want to use. A clipboard
change on the PC sends plain text to each connected phone with sync enabled.
Duet keeps clipboard content in memory for delivery to the system clipboard.
Only new local copies are sent, and an incoming phone copy stays on the PC.

Android 10 and later allow an app to read the clipboard while it has focus or
when it is the default keyboard. To send a copy from the phone, use the
companion app's **Send Clipboard** action, such as its notification button or
Quick Settings tile where available. To send selected text or a link through
Android's share sheet, choose the companion app and then your Duet PC. Share
sheet text and links are saved as plain-text files in Received.

Shared files are checked against their declared length and published through
Duet's usual Received folder and transfer history. Each file in a batch has
its own history entry. Duet uses portable names, adds a suffix on collisions,
and cleans up incomplete transfers. Shared URLs are saved in .txt files.
Open received items yourself when you want to use them.

Clipboard and share packet formats come from the
[KDE Connect protocol reference](https://github.com/KDE/kdeconnect-meta/blob/work/protocol-schemas/protocol.md)
and [Valent's protocol reference](https://valent.andyholmes.ca/documentation/protocol.html).
See [Android 10 clipboard access changes](https://developer.android.com/about/versions/10/privacy/changes#clipboard-data)
and the [KDE Connect Android clipboard controls discussion](https://discuss.kde.org/t/clipsync-only-work-one-way-not-both/50350).

## Real-device checklist

- Pair an Android 10 or later device on the same LAN. Start with both
  features disabled and verify incoming clipboard and share attempts have
  no effect. Enable each feature for that device.
- Copy a short Unicode string on the PC and paste it on Android. On Android,
  copy a different string and use **Send Clipboard**. Paste it on the PC.
  Check that an Android copy stays local until the manual send action.
- Pair a second phone. With both clipboards enabled, check that a PC copy
  arrives on both and a phone copy changes only the PC. Turn sync off for one
  phone and check both directions for that phone again.
- From the Android share sheet, send two files together, a web link, and
  selected text. Compare file contents and sizes with the originals. Check
  that each item appears in Received and desktop history without opening.
- Send the same filename again and check that the original file is still
  present. Interrupt a larger file and check that there is no published file
  or leftover .part file for the interrupted share. Reconnect and retry.
- Restart Duet and confirm that feature settings are preserved per device.
  Unpair a device and confirm that it can no longer send clipboard or shares.
