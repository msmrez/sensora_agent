"""Shows that a transaction is in a block, without trusting whoever says so and without a full node.

A block's header holds one hash over all its transactions. A Merkle proof leads from the transaction to that hash, and the
header itself had to be mined: its own hash must be far below a target. So a false proof would cost as much as mining a block.
What this does not show is that the block is still part of the longest chain.
"""
import json
import re

from .documents import Refused, reads_strangers
from .encoding import sha256
from .payments import BROKEN, Unreachable, _ask

EASIEST = 1 << 196  # a header with a target above this took too little work to count (about 1/100 of the work in 2026)
BITAILS_PROOF = "https://api.bitails.io/tx/{}/proof/tsc"
BITAILS_HEADER = "https://api.bitails.io/block/{}/header"
WHATSONCHAIN_PROOF = "https://api.whatsonchain.com/v1/bsv/main/tx/{}/proof/tsc"
WHATSONCHAIN_HEADER = "https://api.whatsonchain.com/v1/bsv/main/block/{}/header"


def _two(data: bytes) -> bytes:
    return sha256(sha256(data))


@reads_strangers
def check(txid: str, proof: dict, header: str) -> int:
    """The time in the block's header, once the proof leads there. `proof` has the TSC form: index, nodes and target."""
    data, nodes, index = bytes.fromhex(header), proof["nodes"], proof["index"]
    if len(data) != 80:
        raise Refused("a block header is 80 bytes")
    if type(index) is not int or not isinstance(nodes, list) or len(nodes) > 40 or not 0 <= index < 1 << len(nodes):
        raise Refused("the proof is not in the right form")
    node = bytes.fromhex(txid)[::-1]
    for other in nodes:
        side = node if other == "*" else bytes.fromhex(other)[::-1]
        if len(side) != 32 or other == "*" and index & 1:
            raise Refused("the proof is not in the right form")
        node = _two(side + node) if index & 1 else _two(node + side)
        index >>= 1
    if node != data[36:68]:
        raise Refused("the proof does not lead to this block")
    bits = int.from_bytes(data[72:76], "little")
    size, digits = bits >> 24, bits & 0x7FFFFF
    target = digits << 8 * (size - 3) if size >= 3 else digits >> 8 * (3 - size)
    found = int.from_bytes(_two(data), "little")
    if not 0 < target <= EASIEST or found > target:
        raise Refused("this block header has not enough work in it")
    if proof.get("target") not in (None, _two(data)[::-1].hex()):
        raise Refused("the proof is about another block")
    return int.from_bytes(data[68:72], "little")


def _header(answer: dict) -> str:
    if "header" in answer:
        return answer["header"]
    return (int(answer["version"]).to_bytes(4, "little") + bytes.fromhex(answer["previousblockhash"])[::-1]
            + bytes.fromhex(answer["merkleroot"])[::-1] + int(answer["time"]).to_bytes(4, "little")
            + bytes.fromhex(answer["bits"])[::-1] + int(answer["nonce"]).to_bytes(4, "little")).hex()


def fetch(txid: str, ask=_ask) -> dict | None:
    """{"proof", "header", "time"} once the transaction is in a block, checked here. None when it isn't yet."""
    failed = 0
    for proof_at, header_at in ((BITAILS_PROOF, BITAILS_HEADER), (WHATSONCHAIN_PROOF, WHATSONCHAIN_HEADER)):
        try:
            answer = json.loads(ask(proof_at.format(txid)) or b"null")
            proof = answer[0] if isinstance(answer, list) and answer else answer
            if not proof:
                continue
            if not re.fullmatch(r"[0-9a-f]{64}", proof["target"]):
                raise ValueError("not a block")
            header = _header(json.loads(ask(header_at.format(proof["target"])) or b"null"))
            return {"proof": proof, "header": header, "time": check(txid, proof, header)}
        except (*BROKEN, IndexError, OverflowError, RecursionError):  # Refused is a ValueError: a false proof is as good as no answer
            failed += 1
    if failed:
        raise Unreachable
    return None
