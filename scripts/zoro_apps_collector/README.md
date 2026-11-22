# El Zorro unknown-Iranian-app collector (NOT deployed - needs owner GO)

Android 838+ POSTs reports to `https://files.zero-shop.ir/zoro-apps/report` and
`https://ota.zero-shop.ir/zoro-apps/report`. Until this is deployed the app fails quietly and
retries next day.

Deploy (one host is enough; both is better):
1. `install -D collector.py /opt/zoro-apps/collector.py`
2. systemd unit `zoro-apps.service`: `ExecStart=/usr/bin/python3 /opt/zoro-apps/collector.py`,
   `DynamicUser=yes`, `StateDirectory=zoro-apps`, `Environment=ZORO_APPS_DB=/var/lib/zoro-apps/apps.json`
3. nginx, in the files.zero-shop.ir server block:
   ```
   location = /zoro-apps/report {
       limit_except POST { deny all; }
       client_max_body_size 64k;
       proxy_pass http://127.0.0.1:8790;
       access_log off;   # no client IPs kept
   }
   ```
4. Review weekly: `python3 /opt/zoro-apps/collector.py --top 50`; confirmed packages go into the
   signed remote config `routing.directApps` (parser v4, apps 838+), next seq.
