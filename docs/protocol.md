# Duet Companion protocol

Duet implements the KDE Connect v8 LAN control protocol independently. This document records the public protocol descriptions and interoperability observations used for that implementation.

- [KDE Connect protocol reference](https://invent.kde.org/network/kdeconnect-meta/-/blob/master/protocol.md) documents LAN discovery, packet identities, reversed TLS roles, version 8 pairing, and plugin capabilities.
- [Valent protocol reference](https://valent.andyholmes.ca/documentation/protocol.html) documents the shared packet envelope, plugin packet types, and payload metadata. Its reference describes protocol version 7.
- [mytop-kdeconnect interoperability notes](https://github.com/mytop-project/mytop-kdeconnect) document the verification code encoding and order observed with Android, as well as payload channel direction, TLS roles, and ports.

## LAN transport

The Companion service starts on demand on a selected private IPv4 subnet. UDP 1716 carries discovery, and TCP listens on the first available port in 1716–1764. The UDP announcement contains the device ID, protocol version, and TCP port. The connecting peer sends its own device ID and protocol version plus the corresponding target values, then acts as the TLS server. The accepting peer acts as the TLS client. Each side sends its name, type, and capabilities inside TLS.

Duet binds discovery to its selected address and also listens on the directed broadcast address where the OS supports it. On platforms that refuse the broadcast bind, including typical Windows configurations, Duet relies on directed outbound announcements to elicit the phone's TCP connection. Unicast announcements to the selected address still work. Device discovery requires both devices on the same IPv4 subnet and a network that permits peer traffic. On Windows, enable the required inbound UDP and TCP ports only on the Private firewall profile. The service refuses Windows networks it detects as Public.

The core uses OS TCP keepalive for established sessions. It announces periodically and retries authenticated endpoints learned during this run. After an address or interface change, restart Companion on the new network. This implementation supports v8 UDP discovery, with mDNS, v7, and IPv6 outside the current scope.

## Pairing and payloads

Both peers present a device certificate in TLS 1.2 or newer. Duet checks that the certificate common name matches the two identity packets. A previously paired peer must present the exact certificate Duet saved during pairing. Application packets from an unpaired peer are discarded.

Pairing starts with an explicit request on one device and requires acceptance on the other. Compare the verification code on the two screens before accepting, and reject when the values differ. The code is the first eight uppercase hexadecimal characters of the SHA-256 digest of the two DER SubjectPublicKeyInfo values in descending byte order followed by the decimal request timestamp. Pairing requests expire after 30 seconds. The persistent Companion state includes the local key and certificate, peer certificates, and peer display names and device types. An offline peer can be unpaired locally after restarting Duet.

Plugin packets are routed using the intersection of each side's advertised capabilities. For an incoming payload, the receiver connects to the authenticated control peer address on the advertised TCP port in 1739–1764 and acts as the TLS client. Duet compares the peer certificate with the control peer's stored pin before passing bytes to the plugin. The receiving plugin streams the declared number of bytes. It should commit any resulting file only after a successful transfer.

## Clipboard and received shares

The [KDE Connect packet reference](https://invent.kde.org/network/kdeconnect-meta/-/blob/master/protocol.md) describes the clipboard, clipboard connect and share request packets. Duet treats received URLs as text and streams files through a separate authenticated payload connection. The Android share stream has no offset negotiation. Use Browser Sharing for resumable uploads.

## Filter, reply to and dismiss notifications

Duet uses the [KDE Connect notification packets](https://invent.kde.org/network/kdeconnect-meta/-/blob/master/protocol.md#kdeconnectnotification) for delivery, cancellation and replies. The notification ID identifies a dismissal. A separate requestReplyId authorizes an inline reply. Duet keeps both in memory and sends generic text to the system tray.

## Check battery, find devices and control playback

The [KDE Connect protocol reference](https://invent.kde.org/network/kdeconnect-meta/-/blob/master/protocol.md) defines battery updates, Find My Phone requests and MPRIS messages. Duet exposes the current PC session as one player. Commands are limited to play, pause, play/pause and next.

## Verification

The automated suite runs a simulated phone using real UDP and TCP sockets on loopback and an independent Python TLS implementation. It checks discovery, both control TLS directions, pairing and rejection, capability filtering, exact certificate matching, automatic reconnect, offline revocation, and payload authentication. Verification on a real Android device and physical Windows and Linux LAN discovery is still pending.
