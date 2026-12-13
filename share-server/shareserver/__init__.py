"""Smart Space connection server (Share Anywhere, BE-71).

It only introduces the two devices: it keeps one room per Anywhere share in memory, relays the WebRTC signaling
messages between the PC and the browser untouched, hands out time-limited TURN credentials and hosts the share
page. The files go device to device over an encrypted data channel; the key is in the link fragment and never
reaches this server.
"""

__version__ = "0.1.0"
