# Passing RMS's Cloudflare "Verify you are human" (production)

Cloudflare's pass belongs to the bot's own browser and the server's IP, so it
is ticked in the bot's browser on the server, through a viewer.

1. **Tunnel** (on your PC, leave it open):
   `ssh -L 6080:127.0.0.1:6080 <user>@103.178.166.6`
2. **Open the viewer:** http://localhost:6080/vnc.html and press Connect.
3. **Start the browser** (on the server; find the container with
   `docker ps --filter name=worker-browser`):
   `docker exec -it <container> python scripts/rms_human_check.py`
4. In the viewer you will see Chrome on RMS's check. **Click "Verify you are
   human".** The script prints "Check passed" and saves the session.
5. Run the RMS test / repricing again; it opens with the pass.

The pass lasts until Cloudflare expires it (hours to days) -- repeat if the
check comes back. The permanent fix is RMS allowlisting 103.178.166.6.
