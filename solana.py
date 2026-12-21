"""Minimal Solana toolkit for the pump.fun bot wallet (no extra dependencies).

- Keys are Ed25519 (the `cryptography` package); an address is base58 of the
  32-byte public key.
- PumpPortal's Local API returns a serialized, unsigned transaction. We check
  that our wallet is the fee payer, sign the message bytes and send it through
  a Solana RPC. The private key never leaves this process.
- SOL transfers (withdrawals) and closing empty token accounts are built here.
"""
import base64
import logging
import os
import struct
import threading
import time

import requests
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

log = logging.getLogger("solana")

ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_INDEX = {c: i for i, c in enumerate(ALPHABET)}
LAMPORTS = 1_000_000_000
SYSTEM_PROGRAM = "11111111111111111111111111111111"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
WSOL = "So11111111111111111111111111111111111111112"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"


class RpcError(Exception):
    pass


# ---------------- base58 ----------------
def b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = ALPHABET[r] + out
    pad = len(b) - len(b.lstrip(b"\0"))
    return "1" * pad + out


def b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        if c not in _INDEX:
            raise ValueError("invalid base58 character")
        n = n * 58 + _INDEX[c]
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\0" * pad + body


def is_address(s) -> bool:
    if not isinstance(s, str) or not 32 <= len(s) <= 44:
        return False
    try:
        return len(b58decode(s)) == 32
    except ValueError:
        return False


# ---------------- keys ----------------
def new_seed() -> bytes:
    """A new 32-byte Ed25519 private key (seed)."""
    k = Ed25519PrivateKey.generate()
    return k.private_bytes(ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption())


def pubkey(seed: bytes) -> bytes:
    k = Ed25519PrivateKey.from_private_bytes(seed)
    return k.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)


def address(seed: bytes) -> str:
    return b58encode(pubkey(seed))


def export_secret(seed: bytes) -> str:
    """Standard Solana secret format (base58 of seed + public key), for storage."""
    return b58encode(seed + pubkey(seed))


def import_secret(text: str) -> bytes:
    raw = b58decode(text.strip())
    if len(raw) == 64:
        seed = raw[:32]
        if pubkey(seed) != raw[32:]:
            raise ValueError("secret key and public key do not match")
        return seed
    if len(raw) == 32:
        return raw
    raise ValueError("not a Solana secret key")


def looks_like_secret(text: str) -> bool:
    """A pasted Solana private key: base58 of 64 bytes (Phantom export) or a 64-number array."""
    t = (text or "").strip()
    if 80 <= len(t) <= 90 and " " not in t:
        try:
            return len(b58decode(t)) == 64
        except ValueError:
            return False
    if t.startswith("[") and t.endswith("]"):
        parts = [x.strip() for x in t[1:-1].split(",")]
        return len(parts) == 64 and all(x.isdigit() and int(x) < 256 for x in parts)
    return False


def sign(seed: bytes, message: bytes) -> bytes:
    return Ed25519PrivateKey.from_private_bytes(seed).sign(message)


def verify(pub: bytes, sig: bytes, message: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(pub).verify(sig, message)
        return True
    except Exception:
        return False


# ---------------- transactions ----------------
def compact_u16(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_compact_u16(buf: bytes, off: int) -> tuple[int, int]:
    n = shift = 0
    for i in range(3):
        b = buf[off + i]
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, off + i + 1
    raise ValueError("bad compact-u16")


def split_tx(raw: bytes) -> tuple[int, bytes]:
    """(number of signature slots, message bytes)."""
    n, off = read_compact_u16(raw, 0)
    return n, raw[off + 64 * n:]


def message_info(message: bytes) -> dict:
    """Header and static account keys of a legacy or v0 message."""
    off, version = 0, "legacy"
    if message[0] & 0x80:
        version = message[0] & 0x7F
        off = 1
    req, ro_signed, ro_unsigned = message[off], message[off + 1], message[off + 2]
    n, off = read_compact_u16(message, off + 3)
    keys = [b58encode(message[off + 32 * i: off + 32 * (i + 1)]) for i in range(n)]
    return {"version": version, "signers": req, "readonly_signed": ro_signed,
            "readonly_unsigned": ro_unsigned, "keys": keys}


def sign_tx(raw: bytes, seed: bytes) -> bytes:
    """Sign a serialized transaction whose only required signer is our wallet."""
    n, message = split_tx(raw)
    info = message_info(message)
    me = address(seed)
    if not info["keys"] or info["keys"][0] != me:
        raise ValueError("transaction fee payer is not the bot wallet")
    if info["signers"] != 1 or n != 1:
        raise ValueError(f"transaction needs {info['signers']} signatures, expected 1")
    return compact_u16(1) + sign(seed, message) + message


def tx_signature(raw: bytes) -> str:
    """The transaction id: base58 of the first signature."""
    _, off = read_compact_u16(raw, 0)
    return b58encode(raw[off:off + 64])


def _legacy_message(keys: list[str], header: tuple[int, int, int], blockhash: str,
                    instructions: list[tuple[int, list[int], bytes]]) -> bytes:
    msg = bytes(header) + compact_u16(len(keys)) + b"".join(b58decode(k).rjust(32, b"\0") for k in keys)
    bh = b58decode(blockhash)
    if len(bh) != 32:
        raise ValueError("bad blockhash")
    msg += bh + compact_u16(len(instructions))
    for prog, accts, data in instructions:
        msg += bytes([prog]) + compact_u16(len(accts)) + bytes(accts) + compact_u16(len(data)) + data
    return msg


def transfer_tx(seed: bytes, to: str, lamports: int, blockhash: str) -> bytes:
    """System Program transfer of SOL from the bot wallet."""
    me = address(seed)
    if not is_address(to) or to == me:
        raise ValueError("bad destination address")
    if lamports <= 0:
        raise ValueError("nothing to send")
    data = struct.pack("<IQ", 2, lamports)                       # Transfer = instruction 2
    msg = _legacy_message([me, to, SYSTEM_PROGRAM], (1, 0, 1), blockhash, [(2, [0, 1], data)])
    return compact_u16(1) + sign(seed, msg) + msg


def close_accounts_tx(seed: bytes, accounts: list[tuple[str, str]], blockhash: str) -> bytes:
    """Close empty token accounts [(account, token_program)], returning their rent to the wallet."""
    me = address(seed)
    accts = [a for a, _ in accounts]
    progs = sorted({p for _, p in accounts})
    keys = [me] + accts + progs
    ix = [(keys.index(p), [keys.index(a), 0, 0], bytes([9])) for a, p in accounts]   # CloseAccount = 9
    msg = _legacy_message(keys, (1, 0, len(progs)), blockhash, ix)
    return compact_u16(1) + sign(seed, msg) + msg


# ---------------- RPC ----------------
class RPC:
    def __init__(self, url: str | None = None, timeout: float = 20):
        self.url = url or os.getenv("SOLANA_RPC_URL") or DEFAULT_RPC
        self.timeout = timeout
        self._local = threading.local()
        self._id = 0

    @property
    def public(self) -> bool:
        return self.url == DEFAULT_RPC

    def _http(self) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None:
            s = self._local.s = requests.Session()
        return s

    def call(self, method: str, params: list | None = None, retries: int = 3):
        self._id += 1
        body = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or []}
        delay = 1.0
        for attempt in range(retries):
            try:
                r = self._http().post(self.url, json=body, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == retries - 1:
                    raise RpcError(f"{method}: {type(e).__name__}") from None
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == retries - 1:
                    raise RpcError(f"{method}: HTTP {r.status_code}")
                time.sleep(delay)
                delay *= 2
                continue
            if not r.ok:
                raise RpcError(f"{method}: HTTP {r.status_code}")
            out = r.json()
            if out.get("error"):
                err = out["error"]
                raise RpcError(f"{method}: {err.get('message', err)}"[:300])
            return out.get("result")
        raise RpcError(method)

    def balance(self, addr: str) -> int:
        return int(self.call("getBalance", [addr, {"commitment": "confirmed"}])["value"])

    def blockhash(self) -> str:
        return self.call("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]

    def simulate(self, raw: bytes, addr: str) -> dict:
        """Simulate a signed transaction; returns {"err", "lamports_after", "logs"}."""
        v = self.call("simulateTransaction", [base64.b64encode(raw).decode(), {
            "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": False,
            "commitment": "processed", "accounts": {"encoding": "base64", "addresses": [addr]}}])["value"]
        accts = v.get("accounts") or []
        after = accts[0]["lamports"] if accts and accts[0] else 0
        return {"err": v.get("err"), "lamports_after": int(after), "logs": v.get("logs") or []}

    def send(self, raw: bytes, skip_preflight: bool = True) -> str:
        return self.call("sendTransaction", [base64.b64encode(raw).decode(), {
            "encoding": "base64", "skipPreflight": skip_preflight, "preflightCommitment": "processed",
            "maxRetries": 3}], retries=1)

    def status(self, sig: str) -> dict | None:
        v = self.call("getSignatureStatuses", [[sig], {"searchTransactionHistory": False}])["value"]
        return v[0] if v else None

    def confirm(self, sig: str, timeout: float = 60) -> tuple[bool, object]:
        """Wait until the transaction is confirmed. (True, None) / (False, error or 'timeout')."""
        end = time.time() + timeout
        while time.time() < end:
            try:
                st = self.status(sig)
            except RpcError:
                st = None
            if st:
                if st.get("err"):
                    return False, st["err"]
                if st.get("confirmationStatus") in ("confirmed", "finalized"):
                    return True, None
            time.sleep(1.5)
        return False, "timeout"

    def token_accounts(self, owner: str) -> tuple[dict, list]:
        """({mint: {"amount": raw int, "decimals", "ui", "account", "program"}} for tokens held,
        [(account, program)] of empty token accounts), across both token programs."""
        held, empty = {}, []
        for prog in (TOKEN_PROGRAM, TOKEN_2022):
            v = self.call("getTokenAccountsByOwner", [owner, {"programId": prog},
                                                      {"encoding": "jsonParsed", "commitment": "confirmed"}])
            for item in v.get("value") or []:
                info = item["account"]["data"]["parsed"]["info"]
                amt = info["tokenAmount"]
                rec = {"amount": int(amt["amount"]), "decimals": int(amt["decimals"]),
                       "ui": float(amt.get("uiAmount") or 0), "account": item["pubkey"], "program": prog}
                if rec["amount"] == 0:
                    if info["mint"] != WSOL:
                        empty.append((item["pubkey"], prog))
                    continue
                cur = held.get(info["mint"])
                if cur is None or rec["amount"] > cur["amount"]:
                    held[info["mint"]] = rec
        return held, empty

    def signatures(self, addr: str, limit: int = 15, until: str | None = None) -> list[dict]:
        cfg = {"limit": limit, "commitment": "confirmed"}
        if until:
            cfg["until"] = until
        return self.call("getSignaturesForAddress", [addr, cfg]) or []

    def transaction(self, sig: str) -> dict | None:
        return self.call("getTransaction", [sig, {"encoding": "jsonParsed", "commitment": "confirmed",
                                                  "maxSupportedTransactionVersion": 0}])


# ---------------- reading trades from transactions ----------------
def trades_in_tx(tx: dict, owner: str) -> list[dict]:
    """Token buys/sells made by `owner` in a parsed transaction.

    A buy is: one token balance went up and SOL (incl. wrapped SOL) went down.
    Plain transfers (no SOL moving the other way) are ignored on purpose: copied
    wallets often show profits from transferred tokens that a copier cannot repeat.
    """
    if not tx or not tx.get("meta") or tx["meta"].get("err"):
        return []
    meta = tx["meta"]
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
    sol = 0.0
    if owner in keys:
        i = keys.index(owner)
        sol = (meta["postBalances"][i] - meta["preBalances"][i]) / LAMPORTS
    pre, post, dec = {}, {}, {}
    for side, store in (("preTokenBalances", pre), ("postTokenBalances", post)):
        for b in meta.get(side) or []:
            if b.get("owner") != owner:
                continue
            m = b["mint"]
            store[m] = store.get(m, 0) + int(b["uiTokenAmount"]["amount"])
            dec[m] = int(b["uiTokenAmount"]["decimals"])
    deltas = {m: post.get(m, 0) - pre.get(m, 0) for m in set(pre) | set(post)}
    sol += deltas.pop(WSOL, 0) / LAMPORTS
    moved = {m: d for m, d in deltas.items() if d}
    if len(moved) != 1:
        return []
    (mint, d), = moved.items()
    scale = 10 ** dec.get(mint, 6)
    when = tx.get("blockTime")
    if d > 0 and sol < 0:
        return [{"type": "buy", "mint": mint, "sol": -sol, "tokens": d / scale,
                 "before": pre.get(mint, 0) / scale, "time": when}]
    if d < 0 and sol > 0:
        return [{"type": "sell", "mint": mint, "sol": sol, "tokens": -d / scale,
                 "before": pre.get(mint, 0) / scale, "time": when}]
    return []
