#!/usr/bin/env python
"""Generate electrum/checkpoints.json from an Avian node's RPC.

Electrum pins the hash and target of the last block of each 2016-block chunk,
i.e. heights 2015, 4031, 4031+2016, ... Headers at or below the last checkpoint
are never downloaded on a fresh sync, so keeping this file current is what makes
a fresh sync cheap: every block past the last checkpoint must be fetched and
proof-of-work verified, and on Avian that means x16rt or (expensively) MinotaurX
hashing per header.

Usage:
    checkpoint_generator.py <rpc_user> <rpc_pass> [host:port | port] [options]

    --lag N     stop this many blocks short of the tip (default 10000).
                Checkpoints are consensus for this client: a reorg deeper than
                the last one would wedge every wallet that shipped with it, so
                leave a margin well beyond any plausible reorg.
    --out FILE  output path (default checkpoints_output.json)
"""
import base64
import http.client
import json
import sys

INTERVAL = 2016
DEFAULT_LAG = 10000
BATCH = 200


def bits_to_target(bits):
    # arith_uint256::SetCompact, same as electrum's Blockchain.bits_to_target
    if not (0 <= bits < (1 << 32)):
        raise Exception(f"bits should be uint32. got {bits!r}")
    bitsN = (bits >> 24) & 0xff
    bitsBase = bits & 0x7fffff
    if bitsN <= 3:
        target = bitsBase >> (8 * (3 - bitsN))
    else:
        target = bitsBase << (8 * (bitsN - 3))
    if target != 0 and bits & 0x800000 != 0:
        raise Exception("target cannot be negative")
    if (target != 0 and
            (bitsN > 34 or
             (bitsN > 33 and bitsBase > 0xff) or
             (bitsN > 32 and bitsBase > 0xffff))):
        raise Exception("target has overflown")
    return target


class Rpc:
    """Minimal JSON-RPC client over one keep-alive connection, with batching.

    ~2700 checkpoints means ~5400 calls; a new TCP connection per call (as the
    previous version did via urllib) makes that needlessly slow.
    """

    def __init__(self, host, port, user, password):
        self.conn = http.client.HTTPConnection(host, int(port), timeout=60)
        cred = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Basic {cred}',
        }
        self.batch_ok = True

    def _post(self, payload):
        self.conn.request('POST', '/', json.dumps(payload), self.headers)
        resp = self.conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise Exception(f"RPC HTTP {resp.status}: {body[:200]!r}")
        return json.loads(body)

    def call(self, method, params):
        out = self._post({"jsonrpc": "1.0", "id": "1",
                          "method": method, "params": params})
        if out.get('error'):
            raise Exception(f"RPC error: {out['error']}")
        return out['result']

    def call_many(self, method, params_list):
        """One result per params entry, in order."""
        if not self.batch_ok:
            return [self.call(method, p) for p in params_list]
        results = []
        for i in range(0, len(params_list), BATCH):
            chunk = params_list[i:i + BATCH]
            payload = [{"jsonrpc": "1.0", "id": n, "method": method, "params": p}
                       for n, p in enumerate(chunk)]
            try:
                out = self._post(payload)
                if not isinstance(out, list) or len(out) != len(chunk):
                    raise Exception("malformed batch response")
                out.sort(key=lambda r: r['id'])
                for r in out:
                    if r.get('error'):
                        raise Exception(f"RPC error: {r['error']}")
                results.extend(r['result'] for r in out)
            except Exception as e:
                # node may not support batching; fall back for the rest
                print(f"  batch failed ({e}); falling back to single calls")
                self.batch_ok = False
                results.extend(self.call(method, p) for p in chunk)
        return results


def main(argv):
    if len(argv) < 3:
        print(__doc__)
        return 1
    user, password = argv[1], argv[2]

    host, port = '127.0.0.1', 7896
    lag, out_path = DEFAULT_LAG, 'checkpoints_output.json'

    rest = argv[3:]
    while rest:
        a = rest.pop(0)
        if a == '--lag':
            lag = int(rest.pop(0))
        elif a == '--out':
            out_path = rest.pop(0)
        elif ':' in a:                      # host:port
            host, port = a.rsplit(':', 1)
        elif a.isdigit():                   # bare port, as before
            port = a
        else:                               # bare host
            host = a

    print(f"connecting to {host}:{port}")
    rpc = Rpc(host, port, user, password)
    tip = int(rpc.call('getblockcount', []))
    safe_tip = tip - lag
    n = (safe_tip + 1) // INTERVAL
    if n < 1:
        print(f"tip {tip} with lag {lag} leaves nothing to checkpoint")
        return 1
    heights = [(k + 1) * INTERVAL - 1 for k in range(n)]
    print(f"tip {tip:,}, lag {lag:,} -> {n:,} checkpoints up to height "
          f"{heights[-1]:,}")

    print("fetching block hashes...")
    hashes = rpc.call_many('getblockhash', [[h] for h in heights])
    print("fetching block headers...")
    # getblockheader, not getblock: we only need 'bits', and getblock would drag
    # back every txid in every one of these blocks.
    headers = rpc.call_many('getblockheader', [[h] for h in hashes])

    checkpoints = []
    for h, hsh, hdr in zip(heights, hashes, headers):
        if hdr['hash'] != hsh or hdr['height'] != h:
            raise Exception(f"node returned inconsistent data at height {h}")
        checkpoints.append([hsh, bits_to_target(int(hdr['bits'], 16))])

    with open(out_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(json.dumps(checkpoints, indent=4, separators=(',', ':')))
    print(f"\nwrote {len(checkpoints):,} checkpoints to {out_path}")
    print(f"covers heights 0..{heights[-1]:,}; a fresh sync would then fetch "
          f"{tip - heights[-1]:,} headers to reach the current tip")
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
