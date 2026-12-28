# Several sensors on one Linux server

One small process (about 40 MB) runs every sensor. Each has its own key, and its own address in the server's /64. It does not use Docker, so Docker's IPv6 settings stay as they are.

It needs Ubuntu 24.04 or Debian 12, and an IPv6 /64 that belongs to the server.

## What changes on the server

| Step | What it adds |
|---|---|
| `install` | the user `sensora`; the folders `/opt/sensora`, `/etc/sensora` and `/var/lib/sensora`; three small files in `/etc/systemd/system` (`sensora-v3.service`, and a timer that puts an address back within a minute if the network service drops it); Ubuntu's own package `python3-cryptography`, only if it is missing |
| `add` | a key in `/var/lib/sensora/NAME` and settings in `/etc/sensora`; nothing starts |
| `start` | the service `sensora-v3`, also after a restart of the server; one extra IPv6 address per sensor on the network interface while it runs |
| you, by hand | one firewall rule per sensor, which `start` prints and does not run |

It does not touch nginx, Docker, the firewall, the network settings file or any other service. `DRY_RUN=1 deploy/sensora-server install` shows every step first.

**Ports.** One TCP port per sensor, chosen by you, on that sensor's address only. Sensors can share a port, since their addresses differ. `add` refuses a port that another service already holds on every address.

**Worth knowing.** Another service that listens on every IPv6 address, and whose firewall rule names no address, such as a web server on 80 and 443, also answers on the sensors' addresses. It was public already, so nothing new is exposed.

## Set up

```
DRY_RUN=1 deploy/sensora-server install
sudo deploy/sensora-server install
sudo deploy/sensora-server add garden 2001:db8:1:2::/64 eth0 8291
```

`add` prints the sensor's public key and address. On your own computer, never on the server, sign that the sensor is yours, and copy the file over:

```
python -m sensora_core own SENSOR_KEY --owner-key garden.key --pay-to YOUR_BSV_ADDRESS > garden.owner.json
```

Then start it, open its port with the command that `start` prints, and test it from another computer that has IPv6:

```
sudo deploy/sensora-server start garden garden.owner.json
python -m sensora_core check http://[ADDRESS]:8291
```

That last check is the proof that the /64 really reaches the server. `"direct": true` in the answer means the sensor was reached at the address made from its key.

Every sensor starts as simulated. To read a real one, give `add` your own settings file as its last word; the format is in `sensora_core/README.md`.

## Look after it

```
deploy/sensora-server list
journalctl -u sensora-v3 -n 50
sudo deploy/sensora-server remove garden
```

`remove` keeps the key and readings. To record hourly proofs, put `TIMESTAMPED_API_KEY=...` in `/etc/sensora/timestamped.env`, readable by root only, and restart the service. Records are permanent and use the account's allowance.

To update, get the new code and run `install` again. It restarts the sensors and keeps their keys, settings and readings.

To take everything off: `sudo deploy/sensora-server uninstall`. It keeps the keys and readings unless you add `--delete-keys`, which can't be undone.
