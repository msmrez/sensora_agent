# Sensora v3 core

The next version of the sensor agent, being built beside the v2 agent (`app.py`, `src/`), which is unchanged. So are `data/` and the tags `paper-data-*`.

It needs Python 3.10 or newer and one package, `cryptography`.

## What it does

- **The address comes from the key.** A sensor makes its own key, and its IPv6 address is worked out from that key with RFC 3972. Anyone can check that the sensor at an address holds the key. When the sensor changes network, the address changes and the key, its identity, stays.
- **The wallet is somewhere else.** The seller signs once, on their own computer, that the sensor is theirs and where payments go. Someone who steals the sensor cannot change where payments go. The seller can also sign a withdrawal.
- **Readings are signed and hard to guess.** Every reading gets a random salt. Each hour the sensor signs one document over all its readings, linked to the hour before.
- **One proof an hour, if you want it.** With a Timestamped key set, the hour's fingerprint is recorded on the BSV blockchain. The fingerprint is all that leaves the sensor. Without the key nothing is sent.
- **Buyers check before paying.** `check` tests the advert, the owner, the address and a free sample. It answers in JSON, so a program or an AI agent can use it.

- **It sells to people and programs in the same way.** A buyer asks for some hours, days or up to a month, gets a signed price, pays the owner directly from their own wallet, and collects the readings. No account, and no key of the owner on the sensor.

## Buying

```
python -m sensora_core quote http://[ADDRESS]:8291 2027-01-30 2027-01-31 --most 500   # pays nothing; prints what to pay
python -m sensora_core collect http://[ADDRESS]:8291 TRANSACTION_ID                   # after your wallet has paid
```

The payment is one ordinary BSV transaction with two outputs: the price to the address, and `OP_FALSE OP_RETURN` with the memo. This code never makes or sends a payment. The steps and the checks on both sides are in `selling.py`; the web addresses are in `server.py`.

- A payment counts for one quote, and only the buyer who asked for the quote can collect.
- The buyer's side refuses a quote that pays anyone but the owner, or goes over the buyer's limit, and checks that the delivery is exactly what was quoted.
- A payment over 1,000 satoshis must be in a block before the sensor delivers.
- Selling is off until the settings name `price_sats_per_reading`.

## Try it on one computer

```
python -m sensora_core key                          # the sensor's key; prints the public part
python -m sensora_core address 2001:db8:1:2::/64    # its address in that network
python -m sensora_core own SENSOR_KEY > owner.json  # asks for your wallet key; does not show or save it
python -m sensora_core run sensora_core/config.example.json --host 127.0.0.1
python -m sensora_core check http://127.0.0.1:8291
```

The first sample exists after the first full hour. For a server with several sensors, see `deploy/README.md`.

A real sensor that answers with JSON on the local network goes in the settings like this:

```
"source": {"url": "http://192.168.1.20/data.json", "kind": "pm2_5", "fields": {"pm2_5": "data.pm25"}, "decimals": 1}
```

A simulated source is marked as simulated in the sensor's signed advert.

To be found by buyers, name the indexers in the settings, for example `"indexers": ["https://index.example"]`. The sensor sends each one its signed advert when it starts and once an hour. The list is empty at first, so nothing is announced.

## Not built yet

- Refunds: a buyer who has paid relies on the sensor to deliver. Keep orders small with a sensor you don't know.
- Selling has been tested with made-up transactions only.
- The seller's withdrawals go to an indexer (`POST /v3/withdrawals`); no command sends them yet.
- An address holds for one network. After a network change the settings need the new prefix.

## What a check does not show

That the sensor measures correctly, where it stands, or that nothing was left out before an hour was signed. Whether a fingerprint is on the blockchain is checked with the Timestamped receipt, not here.

## Keep the address plain

`address.py` follows RFC 3972 and nothing more: a hash of the modifier, the network prefix, the collision count and the public key. Keep signatures, transactions and other blockchain data out of it. Signing the advert is separate and happens after the address exists.

## Tests

```
python -m pytest -q tests/v3
```

They include the worked example of RFC 3972, appendix A. The test over IPv6 is skipped on a machine without IPv6. Nothing is sent to Timestamped.
