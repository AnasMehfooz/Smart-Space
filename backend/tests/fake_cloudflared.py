"""Stands in for cloudflared in tests: prints a quick-tunnel address and "Registered", then waits to be stopped."""
import sys
import time

sys.stderr.write("INF Requesting new quick Tunnel on trycloudflare.com...\n")
sys.stderr.write("INF |  https://test-quiet-river-0042.trycloudflare.com  |\n")
sys.stderr.write("INF Registered tunnel connection connIndex=0 location=fra01 protocol=quic\n")
sys.stderr.flush()
end = time.time() + 300  # never outlive a test run
while time.time() < end:
    time.sleep(0.2)
