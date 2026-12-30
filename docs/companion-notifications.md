# Android notification sync

Pair the Android phone in **Android Companion**, then open **Manage device features** and enable **Notifications** for that phone. In KDE Connect on Android, enable notification sync and grant notification access when Android prompts you. The **Notifications** tab shows active phone notifications. System alerts use the desktop tray if Windows or your Linux desktop supports it.

**Show contents** starts off. Duet then shows the app name in the tab while hiding the sender and message. With **Show contents** on, you can read the notification and reply if Android provides a reply action. **Dismiss on phone** is available for notifications Android marks as dismissible. Dismissing on Android also removes the notification from Duet.

Select an app in the tab and use **Block app** to filter it on the selected phone. Use **Allow app** to receive future notifications again. Filters use the app names Android supplies. App filters and the privacy setting last until you stop companion discovery or disable Notifications for that phone.

Duet holds active notifications and reply drafts in memory. It discards notification contents when the phone disconnects and clears the phone's notification state when you disable the feature, unpair, stop discovery or quit. System alerts contain fixed Duet text, so the operating system's notification history receives no notification sender, app, phone name or message text.

## Physical-device checklist

Record the Android version, KDE Connect version, desktop platform and desktop notification service. Use generated test messages and a test recipient.

- [ ] With Notifications off in Duet, generate a test notification on Android. Check that Duet shows no row or desktop alert.
- [ ] Enable Notifications for the paired phone and grant Android notification access. Check that current notifications appear without a desktop alert. Generate a new notification and check the app name in Duet. Verify that sender, message and reply control are hidden by default.
- [ ] Check the Windows notification center or a Linux desktop notification service. Confirm the alert uses only the generic Duet title and message even with **Show contents** enabled.
- [ ] Turn on **Show contents**, select a test messaging notification with a reply action, and reply to the test recipient. Verify delivery in the Android app. Switch to another device or tab with a draft and verify that the draft clears.
- [ ] Dismiss one notification in Duet and confirm it disappears on the phone. Dismiss another on Android and confirm it disappears in Duet. Check that a persistent notification offers no dismissal.
- [ ] Block an app, generate another notification from it, and verify Duet shows neither a row nor a desktop alert. Allow the app and verify the next notification appears.
- [ ] Disconnect the phone from the network and verify its list clears. Reconnect with a notification still present on Android and check that it does not trigger a duplicate desktop alert. Generate a fresh notification and verify it alerts normally.
- [ ] If a second Android phone is available, enable Notifications for both and verify filtering and privacy settings apply independently.
- [ ] Disable Notifications, re-enable it, and confirm contents are hidden again. Unpair the phone and check that its notification view disappears.

Protocol packet fields and behavior follow the [KDE Connect notification protocol reference](https://invent.kde.org/network/kdeconnect-meta/-/blob/master/protocol.md#notification-plugin).
