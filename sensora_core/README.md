# Sensora v3 core

The next version of the sensor agent, being built beside the v2 agent (`app.py`, `src/`), which is unchanged. So are `data/` and the tags `paper-data-*`.

It needs Python 3.10 or newer and one package, `cryptography`.

## What it does

- **The address comes from the key.** A sensor makes its own key, and its IPv6 address is worked out from that key with RFC 3972. Anyone can check that the sensor at an address holds the key. When the sensor changes network, the address changes and the key stays.
- **The identity is the sensor's first key and its first owner together.** A thief who takes the sensor can only make a new identity with no history. The owner can sell a sensor, or replace a lost or stolen key, by signing the change, and the history stays. An owner who loses the wallet key can't change the owner any more.
- **The wallet is somewhere else.** The seller signs once, on their own computer, that the sensor is theirs and where payments go. The seller can also sign a withdrawal, which stops sales until they sign again.
- **Readings are signed and hard to guess.** Every reading gets a random salt. Each hour the sensor signs one document over all its readings, linked to the hour before.
- **One proof an hour, if you want it.** With a Timestamped key set, the hour's fingerprint is recorded on the BSV blockchain. The fingerprint is all that leaves the sensor. Without the key nothing is sent. Buyers get the receipt with the data, and a warning for every hour that has none.
- **Buyers check before paying.** `check` tests the advert, the owners, the address, a free sample and the receipts. The sensor also signs a fresh random number, so a copy of old answers doesn't pass. It answers in JSON, so a program or an AI agent can use it, and it remembers the owners of sensors you checked before.
- **Little is given away.** The free sample is at least a week old. Bought readings are sealed for the buyer, so nobody on the way can read them. The area in an advert is about 5 km wide unless the seller sets `exact_area`.
- **It sells to people and programs in the same way.** A buyer asks for some hours, days or up to a month, gets a signed price, pays the owner directly from their own wallet, and collects the readings. No account, and no key of the owner on the sensor.

## Buying

```
python -m sensora_core quote http://[ADDRESS]:8291 2027-01-30 2027-01-31 --most 500   # pays nothing; prints what to pay
python -m sensora_core collect http://[ADDRESS]:8291 TRANSACTION_ID                   # after your wallet has paid
```

`verify FILE` tests a delivery that someone saved, for example from the marketplace page, and looks its receipts up.

The payment is one BSV transaction with two outputs: the price to the address, and `OP_FALSE OP_RETURN` with the memo. The wallet must be able to add such a data output, which many phone wallets can't. In ElectrumSV, enter two lines under "Pay to": `ADDRESS,AMOUNT` and `asm:OP_FALSE OP_RETURN MEMO_IN_HEX,0`. This code never makes or sends a payment. The steps and the checks on both sides are in `selling.py`; the web addresses are in `server.py`.

- A payment counts for one quote, one memo to a transaction, and only the buyer who asked for the quote can collect.
- The buyer's side refuses a quote that pays anyone but the owner, or goes over the buyer's limit, and checks that the delivery is exactly what was quoted.
- A payment over 1,000,000 satoshis (`wait_for_block_over_sats`) must be in a block before the sensor delivers.
- Selling is off until the settings name `price_sats_per_reading`.

## Buying through a payment channel

For a buyer that keeps buying: two transactions on the blockchain, one to open and one to close, however many readings are bought in between. The two programs talk straight to each other at the sensor's IPv6 address.

On the buyer's own computer, which needs IPv6:

```
python -m sensora_core.channel_buyer key              # for a sensor that sells to invited buyers only
python -m sensora_core.channel_buyer address          # send a little BSV there, from any wallet. It is the most you can lose
python -m sensora_core.channel_buyer open http://[ADDRESS]:8291 --back-to YOUR_WALLET --most-per-reading 2 --most-deposit 5000
python -m sensora_core.channel_buyer buy --count 12 --since 2027-01-30
python -m sensora_core.channel_buyer close            # what is left goes to YOUR_WALLET
```

On the sensor, in its settings. Without this part it opens no channels, and other selling is not touched by it:

```
"channel": {"price_sats_per_reading": 1, "only_buyers": ["PUBLIC_KEY"]}
```

`"only_buyers": "anyone"` lets everyone in. The rest has defaults: `least_sats` 200 and `most_sats` 100000 for a deposit, `lasts_seconds` 86400, `close_early_seconds` 10800, `wait_for_block_over_sats` 10000 and `fee_per_kb` 100. A misspelt or impossible setting keeps the sensor from starting. Take the part out, and nobody new gets in while the open channels go on to their end.

- **Before any money moves**, the sensor signs a refund of the whole deposit. If the sensor disappears, `refund` brings it back about two hours after the channel's end.
- **For each batch** the buyer signs a new closing payment, and the sensor answers with the readings, sealed for this buyer. At most one paid batch can go missing, so keep batches small with a sensor you don't know.
- **The updates never go to a miner.** Newer node software (Teranode) refuses a transaction whose lock time has not passed, so nothing here relies on nodes holding one or replacing one by its sequence number.
- **The sensor closes by itself** three hours before the refund can be used, and hands the closing payment to two services at the same time. A sensor that is off at that time loses what it earned in the channel.
- **The deposit is proved with SPV** (`spv.py`): the sensor gets the Merkle proof itself, checks it against the block's header and checks the work in that header. Up to `wait_for_block_over_sats` in each channel it sells before that, which is what a deposit that is spent twice could cost the owner.
- **Nothing in between.** A buyer connects to the address that was made from the sensor's key. Don't let a gateway, proxy or hosted wallet pass on, open or pay a channel for someone.
- Keep the buyer's folder. With `money.key` and `channel.json` gone, so is the money of an open channel.

Tested with made-up money only.

## Owning a sensor

These run on the owner's own computer. The simplest way keeps your wallet's key out of it: `--owner-key` signs with a key made only for this, which holds no money, and `--pay-to` names an address of any wallet of yours. Keep a copy of that file, since it is what makes the sensor yours. Without `--owner-key` they ask for the wallet key, and don't show or save it.

```
python -m sensora_core own SENSOR_KEY --owner-key owner.key --pay-to ADDRESS > owner.json
python -m sensora_core own SENSOR_KEY > owner.json                               # or: asks for your wallet key, and that wallet is paid
python -m sensora_core change owner.json --pay-to ADDRESS > owner-2.json         # be paid somewhere else
python -m sensora_core change owner.json --new-sensor-key KEY > owner-2.json     # a lost or stolen sensor key
python -m sensora_core change owner.json --new-wallet-key KEY --new-sensor-key KEY > offer.json    # sold
python -m sensora_core accept offer.json KEY > owner-2.json                      # run by the new owner, who made KEY on the sensor
python -m sensora_core withdraw owner.json > withdrawal.json                     # stop sales; send it to the indexer
```

A sale needs a new sensor key, because the old owner may have kept a copy of the old one, and the new owner's signature, so nobody can be named as owner without agreeing. Keep the newest owner file. A replaced sensor needs it, and so does the next change.

## Try it on one computer

```
python -m sensora_core key                          # the sensor's key; prints the public part
python -m sensora_core address 2001:db8:1:2::/64    # its address in that network
python -m sensora_core own SENSOR_KEY --owner-key owner.key --pay-to ADDRESS > owner.json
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
- Prices in dollars. For now they are in satoshis per reading.
- An address holds for one network. After a network change the settings need the new prefix.

## What a check does not show

That the sensor measures correctly, where it stands, or that nothing was left out before an hour was signed. `simulated` is what the seller says, not something a buyer can test. For receipts, the check is that the transaction carries the hour's hash and is in a block; Timestamped's own verifier checks the block itself.

## Keep the address plain

`address.py` follows RFC 3972 and nothing more: a hash of the modifier, the network prefix, the collision count and the public key. Keep signatures, transactions and other blockchain data out of it. Signing the advert is separate and happens after the address exists.

## Tests

```
python -m pytest -q tests/v3
```

They include the worked example of RFC 3972, appendix A. The test over IPv6 is skipped on a machine without IPv6. Nothing is sent to Timestamped.
