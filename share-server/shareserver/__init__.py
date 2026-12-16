"""Smart Space connection server, run by the backend on the PC while a share is open (app/services/share_tunnel.py).

It only introduces the two devices: it keeps one room per share in memory, relays the WebRTC signaling messages
between the PC and the browser untouched, and serves the share page. The files go device to device over an
encrypted data channel; the key is in the link fragment and never reaches this server.
"""

__version__ = "0.1.0"
