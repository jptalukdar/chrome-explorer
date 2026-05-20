# ec2-socks5-proxy

Launch the cheapest available EC2 spot instance and tunnel browser traffic
through it via SSH dynamic port forwarding (SOCKS5). No proxy server software
runs on the instance — `sshd` does all the work.

## Layout

```
ec2-socks5-proxy/
  proxy.py              # CLI: up / down / status / tunnel / cheapest
  config.example.yaml   # copy to config.yaml and edit
  requirements.txt
```

## Prereqs

- Python 3.10+
- AWS credentials available to boto3 (env vars, `~/.aws/credentials`, or SSO)
- An OpenSSH client on PATH (`ssh`)
- IAM permissions: `ec2:*` on instance/key/SG, `ssm:GetParameter` (for the
  AL2023 AMI lookup)

## Setup

```powershell
cd ec2-socks5-proxy
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy config.example.yaml config.yaml
# edit config.yaml if you want — defaults: Mumbai (ap-south-1), cheapest of
# t4g.nano / t4g.micro / t3a.nano / t3.nano spot
```

## Usage

```powershell
# what's the current cheapest candidate?
python proxy.py cheapest

# launch (creates key + security group if needed, ~30-60s)
python proxy.py up

# open the SOCKS5 tunnel (foreground — Ctrl-C to stop)
python proxy.py tunnel

# check status
python proxy.py status

# tear down (terminates instance, deletes SG + key if we created them)
python proxy.py down
```

State (instance id, public IP, key path, SG id) is kept in `.state.json`.

## Browser config

Once `tunnel` is running, point your browser at SOCKS5 `127.0.0.1:1080`.

### Chrome / Edge (per-launch flag)

```powershell
# Chrome — uses an isolated profile so your main browser is unaffected.
& "C:\Program Files\Google\Chrome\Application\chrome.exe" `
  --user-data-dir="$env:TEMP\chrome-socks5" `
  --proxy-server="socks5://127.0.0.1:1080" `
  --host-resolver-rules="MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"
```

The `--host-resolver-rules` flag forces DNS through the proxy too (prevents
DNS leaks).

### Firefox

`about:preferences` → Network Settings → Manual proxy → SOCKS Host
`127.0.0.1` Port `1080`, SOCKS v5, check **Proxy DNS when using SOCKS v5**.

### Verify

Visit https://check.torproject.org or https://ifconfig.me — you should see
the EC2 instance's public IP, not your own.

## Notes

- Spot instances can be reclaimed by AWS at any time (rarely, for t4g.nano).
  If your tunnel drops, run `down` then `up` again.
- `up` ranks every (type, AZ) candidate by current spot price and tries them
  in order — price availability does not imply capacity, so on
  `InsufficientInstanceCapacity` / `Unsupported` / `SpotMaxPriceTooLow` it
  automatically falls back to the next candidate. `cheapest` prints the top
  10 of that ranking.
- Default config caps spot price at $0.005/hr — for ap-south-1 t4g.nano this
  is well above the typical ~$0.0017/hr.
- SSH ingress is locked to your current public IP (`/32`). If your IP changes
  you'll need to update the security group or recreate it.
- The key pair is `ed25519` and the private key lives in `.keys/` (gitignored).
