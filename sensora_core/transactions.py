"""Makes and signs the few kinds of BSV transaction that a payment channel needs (see channel.py). Everything here is version 1,
because newer versions let others change a signature, and with it the transaction's id, on the way to a block."""
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from .encoding import sha256
from .keys import ORDER, Key, _public, bsv_address
from .payments import _number, pay_script

LAST = 0xFFFFFFFF   # the sequence number of an input that will not change any more
VERSION = (1).to_bytes(4, "little")
ALL = b"\x41"       # SIGHASH_ALL | SIGHASH_FORKID: the signature covers every input and output
_PREHASHED = ec.ECDSA(utils.Prehashed(hashes.SHA256()))


def _count(number: int) -> bytes:
    if number < 0xFD:
        return bytes([number])
    return b"\xfd" + number.to_bytes(2, "little") if number <= 0xFFFF else b"\xfe" + number.to_bytes(4, "little")


def _push(data: bytes) -> bytes:
    assert 0 < len(data) <= 75
    return bytes([len(data)]) + data


def _two(data: bytes) -> bytes:
    return sha256(sha256(data))


def txid(raw: bytes) -> str:
    return _two(raw)[::-1].hex()


def both_script(buyer: str, sensor: str) -> bytes:
    """Money that moves only with both signatures: OP_2 <buyer> <sensor> OP_2 OP_CHECKMULTISIG."""
    return b"\x52" + _push(bytes.fromhex(buyer)) + _push(bytes.fromhex(sensor)) + b"\x52\xae"


class Draft:
    """A transaction before its signatures are in. `coins` are [(transaction id, output number, satoshis, script)]."""

    def __init__(self, coins: list[tuple[str, int, int, bytes]], outputs: list[tuple[int, bytes]], sequence: int = LAST, lock_time: int = 0):
        self.coins, self.outputs, self.sequence, self.lock_time = coins, outputs, sequence, lock_time
        self._places = [bytes.fromhex(coin[0])[::-1] + coin[1].to_bytes(4, "little") for coin in coins]
        self._outs = b"".join(sats.to_bytes(8, "little") + _count(len(script)) + script for sats, script in outputs)

    def _digest(self, index: int) -> bytes:
        sequence, (_, _, sats, script) = self.sequence.to_bytes(4, "little"), self.coins[index]
        return _two(VERSION + _two(b"".join(self._places)) + _two(sequence * len(self.coins)) + self._places[index]
                    + _count(len(script)) + script + sats.to_bytes(8, "little") + sequence + _two(self._outs)
                    + self.lock_time.to_bytes(4, "little") + ALL + bytes(3))

    def sign(self, key: Key, index: int = 0) -> str:
        r, s = utils.decode_dss_signature(key._private.sign(self._digest(index), _PREHASHED))
        return (utils.encode_dss_signature(r, min(s, ORDER - s)) + ALL).hex()

    def signed_by(self, public: str, signature: str, index: int = 0) -> bool:
        """Only the one form that miners take, so that what passes here also passes there."""
        try:
            if not re.fullmatch(r"([0-9a-f]{2}){9,73}", signature) or bytes.fromhex(signature)[-1:] != ALL:
                return False
            der = bytes.fromhex(signature)[:-1]
            r, s = utils.decode_dss_signature(der)
            if s > ORDER // 2 or utils.encode_dss_signature(r, s) != der:
                return False
            _public(public).verify(der, self._digest(index), _PREHASHED)
            return True
        except (InvalidSignature, TypeError, ValueError):
            return False

    def raw(self, unlocks: list[bytes]) -> bytes:
        sequence = self.sequence.to_bytes(4, "little")
        return (VERSION + _count(len(self.coins))
                + b"".join(place + _count(len(unlock)) + unlock + sequence for place, unlock in zip(self._places, unlocks, strict=True))
                + _count(len(self.outputs)) + self._outs + self.lock_time.to_bytes(4, "little"))


def unlock_both(buyer_signature: str, sensor_signature: str) -> bytes:
    return b"\x00" + _push(bytes.fromhex(buyer_signature)) + _push(bytes.fromhex(sensor_signature))


def both_signatures(raw: bytes) -> tuple[str, str]:
    """The two signatures in a transaction whose one input `unlock_both` made."""
    unlock = raw[4 + 1 + 36 + 1:]
    first = unlock[1]
    return unlock[2:2 + first].hex(), unlock[3 + first:3 + first + unlock[2 + first]].hex()


def spent(raw: bytes) -> set[tuple[str, int]]:
    """The coins that a transaction spends, as (transaction id, output number)."""
    count, at = _number(raw, 4)
    found = set()
    for _ in range(count):
        found.add((raw[at:at + 32][::-1].hex(), int.from_bytes(raw[at + 32:at + 36], "little")))
        size, at = _number(raw, at + 36)
        at += size + 4
    return found


def spend_all(key: Key, coins: list[tuple[str, int, int]], outputs: list[tuple[int, bytes]]) -> bytes:
    """Spends coins of this key's own address."""
    script = pay_script(bsv_address(key.public))
    draft = Draft([(*coin, script) for coin in coins], outputs)
    return draft.raw([_push(bytes.fromhex(draft.sign(key, index))) + _push(bytes.fromhex(key.public)) for index in range(len(coins))])


def fee(size: int, per_kb: int) -> int:
    return max(1, -(-size * per_kb // 1000))
