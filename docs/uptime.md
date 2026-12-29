# Checking whether Treehouse is reachable

The Machines tab shows the owner how often each private dashboard answered over the last 24 hours.
The weekly health report includes the same measurements for its reporting period. Each observer
checks the linked dashboards over Tailscale once a minute. A standalone installation checks its own
configured dashboard. The percentages exclude missing observations. A sample counts for at most
two minutes, even if the observer was offline for much longer.

## Watching the public site

Public checks are off on new installations, joining machines and upgrades. Configure one observer
with an independent network connection if possible. The setting stays local to that observer.

- For the installed Cloudflare site set `PUBLIC_UPTIME=on` alongside its existing `PUBLIC_MODE=cloudflare`,
  `PUBLIC_URL` and `CF_TEAM_DOMAIN`. The observer checks `/_box/healthz` and the public tunnel separately.
- To check the same Cloudflare site from a second machine, set
  `PUBLIC_UPTIME=https://house.example.org/_box/healthz` and
  `PUBLIC_UPTIME_TEAM=oak.cloudflareaccess.com` on that machine. Replace both public names.
  Leave the observer’s site settings alone. It needs no tunnel token, account or signing key.
  Its results stay on that machine. Give it a working alert route that survives loss of the hub.
- For another HTTPS proxy set `PUBLIC_UPTIME=https://house.example.org/healthz` or use
  `https://house.example.org/_box/healthz` for the gate route. Replace the example host with the
  site's public DNS name. This checks only the chosen route.
- Set `PUBLIC_UPTIME=off` to stop. The next minute sample picks up the change. A change of target
  starts a new measurement window without carrying over failures from the old address.

The check accepts HTTPS on port 443 and public IP addresses only. It sends GET requests without
credentials, cookies or proxy settings. It verifies TLS and never follows a redirect. The metrics
record a fingerprint of the target and short results. They omit response bodies and redirect URLs.

**Sign-in reachable** means the site sent a recognized sign-in redirect to the same host or the
configured Cloudflare Access team. This alone cannot tell whether the tunnel is working.
**Public tunnel to Treehouse** checks for the gate's distinctive rejection of a GET to the existing
POST-only GitHub webhook route. No message is submitted. A site that protects this route too will
show an unconfirmed tunnel. Leave its access policy in place. An unexpected page, an unknown
redirect or an observer timeout also counts as unconfirmed.

After three or more consecutive failed observations spanning two minutes, the observer requests
the usual hourly health check immediately. During continuous failure it requests another check
at most every 15 minutes. Existing alert and repair settings still apply. The check confirms
that the DNS, connection, TLS or server failure is current before reporting it. A recovery, missing observations or
an unconfirmed result breaks the streak. Public observations never trigger a restart or a takeover.
A single observer can lose its own internet connection. Compare the private dashboard measurements
and the public entry and tunnel results before diagnosing the cause. None of these checks signs in,
launches a T3 thread or verifies that a provider can run a task.
