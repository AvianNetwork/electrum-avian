# Electrum - lightweight Bitcoin client
# Copyright (C) 2012 thomasv@ecdsa.org
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS
# BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN
# ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
import os
import threading
import time
import struct
from functools import lru_cache
from typing import Optional, Dict, Mapping, Sequence, TYPE_CHECKING, Tuple

from . import util
from .bitcoin import hash_encode, int_to_hex, rev_hex
from .crypto import sha256d
from . import constants
from .util import bfh, with_lock
from .logging import get_logger, Logger

import x16r_hash
import x16rt_hash
import minotaurx_hash
    
if TYPE_CHECKING:
    from .simple_config import SimpleConfig

_logger = get_logger(__name__)

MAX_TARGET = 0x00000fffffffffffffffffffffffffffffffffffffffffffffffffffffffffff

# X16R / X16RT Limit
X16R_LIMIT = 0x00000fffffffffffffffffffffffffffffffffffffffffffffffffffffffffff

# MinotaurX Limit
MINX_LIMIT = 0x000fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff

# core returns this for a header with an unrecognised pow type; it meets no target
HIGH_HASH = '0' + 'f' * 63

# CBlockHeader::GetPoWType() == (nVersion >> 16) & 0xFF
POW_TYPE_X16RT = 0
POW_TYPE_MINOTAURX = 1

# consensus.powTypeLimits, indexed by pow type
POW_TYPE_LIMITS = [X16R_LIMIT, MINX_LIMIT]

HEADER_SIZE = 80

DGW_PASTBLOCKS = 180

X16RTActivationTS = 1638847406
MINXActivationTS = 1638847407
MINXActivationBlock = 274564

def set_constants():
    global X16RTActivationTS, MINXActivationTS, MINXActivationBlock
    X16RTActivationTS = 1638847406
    MINXActivationTS = 1638847407
    MINXActivationBlock = 274564

class MissingHeader(Exception):
    pass

class InvalidHeader(Exception):
    pass

class NotEnoughHeaders(Exception):
    pass

def serialize_header(header_dict: dict) -> str:
    s = int_to_hex(header_dict['version'], 4) \
        + rev_hex(header_dict['prev_block_hash']) \
        + rev_hex(header_dict['merkle_root']) \
        + int_to_hex(int(header_dict['timestamp']), 4) \
        + int_to_hex(int(header_dict['bits']), 4) \
        + int_to_hex(int(header_dict['nonce']), 4)
    return s


def deserialize_header(s: bytes, height: int) -> dict:
    if not s:
        raise InvalidHeader('Invalid header: {}'.format(s))
    if len(s) != HEADER_SIZE:
        raise InvalidHeader('Invalid header length: {}'.format(len(s)))
    hex_to_int = lambda s: int.from_bytes(s, byteorder='little')
    h = {}
    h['version'] = hex_to_int(s[0:4])
    h['prev_block_hash'] = hash_encode(s[4:36])
    h['merkle_root'] = hash_encode(s[36:68])
    h['timestamp'] = hex_to_int(s[68:72])
    h['bits'] = hex_to_int(s[72:76])
    h['nonce'] = hex_to_int(s[76:80])
    h['block_height'] = height
    return h

# Block hash == PoW hash on Avian, so this is the only hash a header needs.
# MinotaurX costs ~1.3ms per call (yescrypt is memory-hard), so memoize on the
# raw 80 bytes: get_hash()/can_connect()/get_chainwork() all re-ask for the same
# headers repeatedly.
@lru_cache(maxsize=1 << 16)
def hash_raw_header(raw: bytes) -> str:
    assert len(raw) == HEADER_SIZE, len(raw)
    version = int.from_bytes(raw[0:4], 'little')
    timestamp = int.from_bytes(raw[68:72], 'little')
    # Mirrors CBlockHeader::ComputePoWHash in avian-core src/primitives/block.cpp.
    # Note the comparisons are strictly-greater there, not >=.
    if timestamp > X16RTActivationTS:
        if timestamp > MINXActivationTS:
            pow_type = (version >> 16) & 0xFF
            if pow_type == POW_TYPE_X16RT:
                raw_hash = x16rt_hash.getPoWHash(raw)
            elif pow_type == POW_TYPE_MINOTAURX:
                raw_hash = minotaurx_hash.getPoWHash(raw)
            else:
                # core returns HIGH_HASH for an unknown pow type, which cannot
                # meet any target. Don't accept what core would reject.
                return HIGH_HASH
        else:
            raw_hash = x16rt_hash.getPoWHash(raw)
    else:
        raw_hash = x16r_hash.getPoWHash(raw)
    return hash_encode(raw_hash)


def hash_header(header: dict) -> str:
    if header is None:
        return '0' * 64
    if header.get('prev_block_hash') is None:
        header['prev_block_hash'] = '00' * 32
    return hash_raw_header(bfh(serialize_header(header)))


def pow_limit_for_header(header: dict) -> int:
    """PoW limit a header's target must not exceed.

    Mirrors CheckProofOfWork in avian-core src/pow.cpp: past powForkTime the
    limit is per-algorithm (powTypeLimits), before it the global powLimit.
    """
    if header['timestamp'] > MINXActivationTS:  # == consensus.powForkTime
        pow_type = (int(header['version']) >> 16) & 0xFF
        if pow_type >= len(POW_TYPE_LIMITS):
            # core's CheckProofOfWorkDualAlgo returns false for a pow type it
            # has no limit for, so the block is simply invalid.
            raise InvalidHeader(f"unknown pow type: {pow_type}")
        return POW_TYPE_LIMITS[pow_type]
    return MAX_TARGET


def revb(data):
    b = bytearray(data)
    b.reverse()
    return bytes(b)


# key: blockhash hex at forkpoint
# the chain at some key is the best chain that includes the given hash
blockchains = {}  # type: Dict[str, Blockchain]
blockchains_lock = threading.RLock()  # lock order: take this last; so after Blockchain.lock


def read_blockchains(config: 'SimpleConfig'):
    best_chain = Blockchain(config=config,
                            forkpoint=0,
                            parent=None,
                            forkpoint_hash=constants.net.GENESIS,
                            prev_hash=None)
    blockchains[constants.net.GENESIS] = best_chain
    # forks
    fdir = os.path.join(util.get_headers_dir(config), 'forks')
    util.make_dir(fdir)
    # files are named as: fork2_{forkpoint}_{prev_hash}_{first_hash}
    l = filter(lambda x: x.startswith('fork2_') and '.' not in x, os.listdir(fdir))
    l = sorted(l, key=lambda x: int(x.split('_')[1]))  # sort by forkpoint

    def delete_chain(filename, reason):
        _logger.info(f"[blockchain] deleting chain {filename}: {reason}")
        os.unlink(os.path.join(fdir, filename))

    def instantiate_chain(filename):
        __, forkpoint, prev_hash, first_hash = filename.split('_')
        forkpoint = int(forkpoint)
        prev_hash = (64 - len(prev_hash)) * "0" + prev_hash  # left-pad with zeroes
        first_hash = (64 - len(first_hash)) * "0" + first_hash
        # find parent (sorting by forkpoint guarantees it's already instantiated)
        for parent in blockchains.values():
            if parent.check_hash(forkpoint - 1, prev_hash):
                break
        else:
            delete_chain(filename, "cannot find parent for chain")
            return
        b = Blockchain(config=config,
                       forkpoint=forkpoint,
                       parent=parent,
                       forkpoint_hash=first_hash,
                       prev_hash=prev_hash)
        # consistency checks
        h = b.read_header(b.forkpoint)
        if first_hash != hash_header(h):
            delete_chain(filename, "incorrect first hash for chain")
            return
        if not b.parent.can_connect(h, check_height=False):
            delete_chain(filename, "cannot connect chain to parent")
            return
        chain_id = b.get_id()
        assert first_hash == chain_id, (first_hash, chain_id)
        blockchains[chain_id] = b

    for filename in l:
        instantiate_chain(filename)


def get_best_chain() -> 'Blockchain':
    return blockchains[constants.net.GENESIS]

# block hash -> chain work; up to and including that block.
# Only populated above max_checkpoint(); the checkpointed prefix is a constant.
_CHAINWORK_CACHE = {}  # type: Dict[str, int]

def init_headers_file_for_best_chain():
    b = get_best_chain()
    filename = b.path()
    # We want to start with one less than the checkpoint so we have headers to calculate the new
    # Chainwork from
    length = HEADER_SIZE*  len(constants.net.CHECKPOINTS) * 2016
    if not os.path.exists(filename) or os.path.getsize(filename) < length:
        with open(filename, 'wb') as f:
            if length > 0:
                f.seek(length - 1)
                f.write(b'\x00')
        util.ensure_sparse_file(filename)
    with b.lock:
        b.update_size()


class Blockchain(Logger):
    """
    Manages blockchain headers and their verification
    """

    def __init__(self, config: 'SimpleConfig', forkpoint: int, parent: Optional['Blockchain'],
                 forkpoint_hash: str, prev_hash: Optional[str]):
        assert isinstance(forkpoint_hash, str) and len(forkpoint_hash) == 64, forkpoint_hash
        assert (prev_hash is None) or (isinstance(prev_hash, str) and len(prev_hash) == 64), prev_hash
        # assert (parent is None) == (forkpoint == 0)
        Logger.__init__(self)
        self.config = config
        self.forkpoint = forkpoint  # height of first header
        self.parent = parent
        self._forkpoint_hash = forkpoint_hash  # blockhash at forkpoint. "first hash"
        self._prev_hash = prev_hash  # blockhash immediately before forkpoint
        self.lock = threading.RLock()
        self.update_size()

    @property
    def checkpoints(self):
        return constants.net.CHECKPOINTS
        
    def get_max_child(self) -> Optional[int]:
        children = self.get_direct_children()
        return max([x.forkpoint for x in children]) if children else None

    def get_max_forkpoint(self) -> int:
        """Returns the max height where there is a fork
        related to this chain.
        """
        mc = self.get_max_child()
        return mc if mc is not None else self.forkpoint

    def get_direct_children(self) -> Sequence['Blockchain']:
        with blockchains_lock:
            return list(filter(lambda y: y.parent==self, blockchains.values()))

    def get_parent_heights(self) -> Mapping['Blockchain', int]:
        """Returns map: (parent chain -> height of last common block)"""
        with self.lock, blockchains_lock:
            result = {self: self.height()}
            chain = self
            while True:
                parent = chain.parent
                if parent is None: break
                result[parent] = chain.forkpoint - 1
                chain = parent
            return result

    def get_height_of_last_common_block_with_chain(self, other_chain: 'Blockchain') -> int:
        last_common_block_height = 0
        our_parents = self.get_parent_heights()
        their_parents = other_chain.get_parent_heights()
        for chain in our_parents:
            if chain in their_parents:
                h = min(our_parents[chain], their_parents[chain])
                last_common_block_height = max(last_common_block_height, h)
        return last_common_block_height

    @with_lock
    def get_branch_size(self) -> int:
        return self.height() - self.get_max_forkpoint() + 1

    def get_name(self) -> str:
        try:
            return self.get_hash(self.get_max_forkpoint()).lstrip('0')[0:10]
        except Exception:
            # Don't crash the GUI if this chain is missing its headers file.
            return "unknown"

    def check_header(self, header: dict) -> bool:
        header_hash = hash_header(header)
        height = header.get('block_height')
        return self.check_hash(height, header_hash)

    def check_hash(self, height: int, header_hash: str) -> bool:
        """Returns whether the hash of the block at given height
        is the given hash.
        """
        assert isinstance(header_hash, str) and len(header_hash) == 64, header_hash  # hex
        try:
            return header_hash == self.get_hash(height)
        except Exception:
            return False

    def fork(parent, header: dict) -> 'Blockchain':
        if not parent.can_connect(header, check_height=False):
            raise Exception("forking header does not connect to parent chain")
        forkpoint = header.get('block_height')
        self = Blockchain(config=parent.config,
                          forkpoint=forkpoint,
                          parent=parent,
                          forkpoint_hash=hash_header(header),
                          prev_hash=parent.get_hash(forkpoint-1))
        self.assert_headers_file_available(parent.path())
        open(self.path(), 'w+').close()
        self.save_header(header)
        # put into global dict. note that in some cases
        # save_header might have already put it there but that's OK
        chain_id = self.get_id()
        with blockchains_lock:
            blockchains[chain_id] = self
        return self

    @with_lock
    def height(self) -> int:
        return self.forkpoint + self.size() - 1

    @with_lock
    def size(self) -> int:
        return self._size

    @with_lock
    def update_size(self) -> None:
        p = self.path()
        self._size = os.path.getsize(p)//HEADER_SIZE if os.path.exists(p) else 0

    @classmethod
    def verify_header(cls, header: dict, prev_hash: str, target: int,
                      expected_header_hash: str = None) -> str:
        """Returns the header hash, so callers don't have to hash it again."""
        # On Avian the block hash IS the PoW hash, so this single value serves
        # both the identity check and the work check.
        _hash = hash_header(header)
        if expected_header_hash and expected_header_hash != _hash:
            raise InvalidHeader("hash mismatches with expected: {} vs {}".format(expected_header_hash, _hash))
        if prev_hash != header.get('prev_block_hash'):
            raise InvalidHeader("prev hash mismatch: %s vs %s" % (prev_hash, header.get('prev_block_hash')))
        if constants.net.TESTNET:
            return _hash
        # `target` comes from the header's own bits, bounded by its algorithm's
        # pow limit (see get_target), so this is core's "proof of work matches
        # claimed amount" check.
        if int.from_bytes(bfh(_hash), 'big') > target:
            raise InvalidHeader(
                f"insufficient proof of work at height {header.get('block_height')}: "
                f"{_hash} vs target {target:#x}")
        return _hash

    def verify_chunk(self, start_height: int, data: bytes) -> None:
        # note: start_height is a block height, not a 2016-chunk index.
        num = len(data) // HEADER_SIZE
        prev_hash = self.get_hash(start_height - 1)
        headers = {}
        for i in range(num):
            height = start_height + i
            try:
                expected_header_hash = self.get_hash(height)
            except MissingHeader:
                expected_header_hash = None
            raw_header = data[i*HEADER_SIZE : (i+1)*HEADER_SIZE]
            header = deserialize_header(raw_header, height)
            headers[height] = header
            target = self.get_target(height, headers)
            # verify_header hands back the hash; hashing it again here would
            # double the cost of a chunk (MinotaurX is ~1.3ms a header).
            prev_hash = self.verify_header(header, prev_hash, target, expected_header_hash)

    @with_lock
    def path(self):
        d = util.get_headers_dir(self.config)
        if self.parent is None:
            filename = 'blockchain_headers'
        else:
            assert self.forkpoint > 0, self.forkpoint
            # Defensive: there have been reports of fork chains with missing prev_hash.
            # We can usually reconstruct it from the parent chain.
            if self._prev_hash is None:
                try:
                    self._prev_hash = self.parent.get_hash(self.forkpoint - 1)
                except Exception as e:
                    self.logger.warning(
                        f"Cannot reconstruct prev_hash for fork (forkpoint={self.forkpoint}). {e!r}"
                    )
                    self._prev_hash = '0' * 64

            # Preserve historical filename format: values are left-stripped of zeroes,
            # and can become empty (resulting in consecutive underscores).
            prev_hash = self._prev_hash.lstrip('0')
            first_hash = self._forkpoint_hash.lstrip('0')
            basename = f'fork2_{self.forkpoint}_{prev_hash}_{first_hash}'
            filename = os.path.join('forks', basename)
        return os.path.join(d, filename)


    @with_lock
    def save_chunk(self, start_height: int, chunk: bytes):
        # note: start_height is a block height, not a 2016-chunk index.
        assert start_height >= 0, start_height
        chunk_within_checkpoint_region = start_height <= constants.net.max_checkpoint()
        # chunks in checkpoint region are the responsibility of the 'main chain'
        if chunk_within_checkpoint_region and self.parent is not None:
            main_chain = get_best_chain()
            main_chain.save_chunk(start_height, chunk)
            return

        delta_height = (start_height - self.forkpoint)
        delta_bytes = delta_height * HEADER_SIZE
        # if this chunk contains our forkpoint, only save the part after forkpoint
        # (the part before is the responsibility of the parent)
        if delta_bytes < 0:
            chunk = chunk[-delta_bytes:]
            delta_bytes = 0
        truncate = not chunk_within_checkpoint_region
        self.write(chunk, delta_bytes, truncate)
        self.swap_with_parent()

    def swap_with_parent(self) -> None:
        with self.lock, blockchains_lock:
            # do the swap; possibly multiple ones
            cnt = 0
            while True:
                old_parent = self.parent
                if not self._swap_with_parent():
                    break
                # make sure we are making progress
                cnt += 1
                if cnt > len(blockchains):
                    raise Exception(f'swapping fork with parent too many times: {cnt}')
                # we might have become the parent of some of our former siblings
                for old_sibling in old_parent.get_direct_children():
                    if self.check_hash(old_sibling.forkpoint - 1, old_sibling._prev_hash):
                        old_sibling.parent = self

    def _swap_with_parent(self) -> bool:
        """Check if this chain became stronger than its parent, and swap
        the underlying files if so. The Blockchain instances will keep
        'containing' the same headers, but their ids change and so
        they will be stored in different files."""
        if self.parent is None:
            return False
        if self.parent.get_chainwork() >= self.get_chainwork():
            return False
        self.logger.info(f"swapping {self.forkpoint} {self.parent.forkpoint}")
        parent_branch_size = self.parent.height() - self.forkpoint + 1
        forkpoint = self.forkpoint  # type: Optional[int]
        parent = self.parent  # type: Optional[Blockchain]
        child_old_id = self.get_id()
        parent_old_id = parent.get_id()
        # swap files
        # child takes parent's name
        # parent's new name will be something new (not child's old name)
        self.assert_headers_file_available(self.path())
        child_old_name = self.path()
        with open(self.path(), 'rb') as f:
            my_data = f.read()
        self.assert_headers_file_available(parent.path())
        assert forkpoint > parent.forkpoint, (f"forkpoint of parent chain ({parent.forkpoint}) "
                                              f"should be at lower height than children's ({forkpoint})")
        with open(parent.path(), 'rb') as f:
            f.seek((forkpoint - parent.forkpoint)*HEADER_SIZE)
            parent_data = f.read(parent_branch_size*HEADER_SIZE)
        self.write(parent_data, 0)
        parent.write(my_data, (forkpoint - parent.forkpoint)*HEADER_SIZE)
        # swap parameters
        self.parent, parent.parent = parent.parent, self  # type: Tuple[Optional[Blockchain], Optional[Blockchain]]
        self.forkpoint, parent.forkpoint = parent.forkpoint, self.forkpoint
        self._forkpoint_hash, parent._forkpoint_hash = parent._forkpoint_hash, hash_raw_header(
            parent_data[:HEADER_SIZE])
        self._prev_hash, parent._prev_hash = parent._prev_hash, self._prev_hash
        # parent's new name
        os.replace(child_old_name, parent.path())
        self.update_size()
        parent.update_size()
        # update pointers
        blockchains.pop(child_old_id, None)
        blockchains.pop(parent_old_id, None)
        blockchains[self.get_id()] = self
        blockchains[parent.get_id()] = parent
        return True

    def get_id(self) -> str:
        return self._forkpoint_hash

    def assert_headers_file_available(self, path):
        if os.path.exists(path):
            return
        elif not os.path.exists(util.get_headers_dir(self.config)):
            raise FileNotFoundError('Electrum headers_dir does not exist. Was it deleted while running?')
        else:
            raise FileNotFoundError('Cannot find headers file but headers_dir is there. Should be at {}'.format(path))

    @with_lock
    def write(self, data: bytes, offset: int, truncate: bool=True) -> None:
        filename = self.path()
        self.assert_headers_file_available(filename)
        with open(filename, 'rb+') as f:
            if truncate and offset != self._size * HEADER_SIZE:
                f.seek(offset)
                f.truncate()
            f.seek(offset)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        self.update_size()

    @with_lock
    def save_header(self, header: dict) -> None:
        delta = header.get('block_height') - self.forkpoint
        data = bfh(serialize_header(header))
        # headers are only _appended_ to the end:
        assert delta == self.size(), (delta, self.size())
        assert len(data) == HEADER_SIZE
        self.write(data, delta*HEADER_SIZE)
        self.swap_with_parent()

    @with_lock
    def read_header(self, height: int) -> Optional[dict]:
        if height < 0:
            return
        if height < self.forkpoint:
            return self.parent.read_header(height)
        if height > self.height():
            return
        delta = height - self.forkpoint
        name = self.path()
        self.assert_headers_file_available(name)
        with open(name, 'rb') as f:
            f.seek(delta * HEADER_SIZE)
            h = f.read(HEADER_SIZE)
            if len(h) < HEADER_SIZE:
                raise Exception('Expected to read a full header. This was only {} bytes'.format(len(h)))
        if h == bytes([0])*HEADER_SIZE:
            return None
        return deserialize_header(h, height)

    def header_at_tip(self) -> Optional[dict]:
        """Return latest header."""
        height = self.height()
        return self.read_header(height)

    def is_tip_stale(self) -> bool:
        STALE_DELAY = 8 * 60 * 60  # in seconds
        header = self.header_at_tip()
        if not header:
            return True
        # note: We check the timestamp only in the latest header.
        #       The Bitcoin consensus has a lot of leeway here:
        #       - needs to be greater than the median of the timestamps of the past 11 blocks, and
        #       - up to at most 2 hours into the future compared to local clock
        #       so there is ~2 hours of leeway in either direction
        if header['timestamp'] + STALE_DELAY < time.time():
            return True
        return False

    def get_hash(self, height: int) -> str:
        def is_height_checkpoint():
            within_cp_range = height <= constants.net.max_checkpoint()
            at_chunk_boundary = (height+1) % 2016 == 0
            return within_cp_range and at_chunk_boundary

        if height == -1:
            return '0000000000000000000000000000000000000000000000000000000000000000'
        elif height == 0:
            return constants.net.GENESIS
        elif is_height_checkpoint():
            index = height // 2016
            return self.checkpoints[index][0]
        else:
            header = self.read_header(height)
            if header is None:
                raise MissingHeader(height)
            return hash_header(header)

    def get_target(self, height: int, chain=None) -> int:
        """The target the header at `height` must beat.

        Port of CheckProofOfWorkDualAlgo / CheckProofOfWorkImpl in avian-core
        src/pow.cpp: the header's own bits-derived target, rejected if it
        exceeds the PoW limit for its algorithm.

        note: `height` is a block height. `chain` is an in-flight
        {height: header} map for headers not yet written to disk.

        This does NOT re-derive the difficulty from the retarget schedule
        (DGW before powForkTime, per-algorithm LWMA after). Doing so needs a
        long window of prior headers per block and is far too slow for bulk
        sync. So this confirms the work claimed by a header was actually done
        and that the claim is within the algorithm's limit; it does not
        confirm the claim is the one the schedule demanded.
        """
        if height < 0:
            return MAX_TARGET
        # checkpoints[k] is (hash, target) for the block at height k*2016+2015.
        # Prefer the pinned value, and it is the only one available for the
        # checkpointed prefix, whose headers are not stored on disk.
        if height <= constants.net.max_checkpoint() and (height + 1) % 2016 == 0:
            return self.checkpoints[height // 2016][1]
        header = (chain or {}).get(height)
        if header is None:
            header = self.read_header(height)
        if header is None:
            raise MissingHeader(height)
        return self.target_from_header(header)

    @classmethod
    def target_from_header(cls, header: dict) -> int:
        target = cls.bits_to_target(header['bits'])  # raises if negative/overflowing
        if target == 0:
            raise InvalidHeader("target is zero")
        limit = pow_limit_for_header(header)
        if target > limit:
            raise InvalidHeader(f"target {target:#x} exceeds pow limit {limit:#x}")
        return target

    def convbignum(self, bits):
        MM = 256 * 256 * 256
        a = bits % MM
        if a < 0x8000:
            a *= 256
        target = a * pow(2, 8 * (bits // MM - 3))
        return target

    # DGW (Dark Wave Gravity Difficulty)
    def get_target_dgwv3(self, height, chain=None) -> int:

        def get_block_reading_from_height(height):
            last = None
            try:
                last = chain.get(height)
            except Exception:
                pass
            if last is None:
                last = self.read_header(height)
            if last is None:
                raise NotEnoughHeaders()
            return last

        # params
        BlockReading = get_block_reading_from_height(height - 1)
        nActualTimespan = 0
        LastBlockTime = 0
        PastBlocksMin = DGW_PASTBLOCKS
        PastBlocksMax = DGW_PASTBLOCKS
        CountBlocks = 0
        PastDifficultyAverage = 0
        PastDifficultyAveragePrev = 0

        for _ in range(PastBlocksMax):
            CountBlocks += 1

            if CountBlocks <= PastBlocksMin:
                if CountBlocks == 1:
                    PastDifficultyAverage = self.convbignum(BlockReading.get('bits'))
                else:
                    bnNum = self.convbignum(BlockReading.get('bits'))
                    PastDifficultyAverage = ((PastDifficultyAveragePrev * CountBlocks) + (bnNum)) // (CountBlocks + 1)
                PastDifficultyAveragePrev = PastDifficultyAverage

            if LastBlockTime > 0:
                Diff = (LastBlockTime - BlockReading.get('timestamp'))
                nActualTimespan += Diff
            LastBlockTime = BlockReading.get('timestamp')

            BlockReading = get_block_reading_from_height((height - 1) - CountBlocks)

        bnNew = PastDifficultyAverage
        nTargetTimespan = CountBlocks * 30  # 30 second

        nActualTimespan = max(nActualTimespan, nTargetTimespan // 3)
        nActualTimespan = min(nActualTimespan, nTargetTimespan * 3)

        # retarget
        bnNew *= nActualTimespan
        bnNew //= nTargetTimespan
        bnNew = min(bnNew, MAX_TARGET)

        return bnNew

    @classmethod
    def bits_to_target(cls, bits: int) -> int:
        # arith_uint256::SetCompact in Bitcoin Core
        if not (0 <= bits < (1 << 32)):
            raise InvalidHeader(f"bits should be uint32. got {bits!r}")
        bitsN = (bits >> 24) & 0xff
        bitsBase = bits & 0x7fffff
        if bitsN <= 3:
            target = bitsBase >> (8 * (3-bitsN))
        else:
            target = bitsBase << (8 * (bitsN-3))
        if target != 0 and bits & 0x800000 != 0:
            # Bit number 24 (0x800000) represents the sign of N
            raise InvalidHeader("target cannot be negative")
        if (target != 0 and
                (bitsN > 34 or
                 (bitsN > 33 and bitsBase > 0xff) or
                 (bitsN > 32 and bitsBase > 0xffff))):
            raise InvalidHeader("target has overflown")
        return target

    @classmethod
    def target_to_bits(cls, target: int) -> int:
        # arith_uint256::GetCompact in Bitcoin Core
        # see https://github.com/bitcoin/bitcoin/blob/7fcf53f7b4524572d1d0c9a5fdc388e87eb02416/src/arith_uint256.cpp#L223
        c = target.to_bytes(length=32, byteorder='big')
        bitsN = len(c)
        while bitsN > 0 and c[0] == 0:
            c = c[1:]
            bitsN -= 1
            if len(c) < 3:
                c += b'\x00'
        bitsBase = int.from_bytes(c[:3], byteorder='big')
        if bitsBase >= 0x800000:
            bitsN += 1
            bitsBase >>= 8
        return bitsN << 24 | bitsBase

    def chainwork_of_header_at_height(self, height: int) -> int:
        """Work done by a single header.

        Matches GetBlockProof in avian-core src/chain.cpp, which is what
        nChainWork accumulates (src/node/blockstorage.cpp): derived from the
        block's own nBits with no per-algorithm normalisation, so X16RT and
        MinotaurX work are directly comparable.
        """
        try:
            target = self.get_target(height)
        except (MissingHeader, InvalidHeader):
            # core returns 0 work for a block whose bits don't derive a target
            return 0
        return ((2 ** 256 - target - 1) // (target + 1)) + 1

    @with_lock
    def get_chainwork(self, height=None) -> int:
        if height is None:
            height = max(0, self.height())
        if constants.net.TESTNET:
            # On testnet/regtest, difficulty works somewhat different.
            # It's out of scope to properly implement that.
            return height

        # The checkpointed prefix is pinned by checkpoints.json, so every chain
        # this could be compared against shares it and its work cancels out.
        # Most of its headers aren't even stored on disk. Count it as a flat
        # minimum rather than reading millions of headers to sum a constant.
        max_cp = constants.net.max_checkpoint()
        min_work = ((2 ** 256 - MAX_TARGET - 1) // (MAX_TARGET + 1)) + 1
        if height <= max_cp:
            return (height + 1) * min_work

        # Keyed on the block hash, so a reorg that rewrites these heights gets
        # a different key rather than a stale total. One (memoized) PoW hash.
        cache_key = self.get_hash(height)
        cached = _CHAINWORK_CACHE.get(cache_key)
        if cached is not None:
            return cached

        running_total = (max_cp + 1) * min_work
        for h in range(max_cp + 1, height + 1):
            running_total += self.chainwork_of_header_at_height(h)
        _CHAINWORK_CACHE[cache_key] = running_total
        return running_total

    def can_connect(self, header: dict, check_height: bool=True) -> bool:
        if header is None:
            return False
        height = header['block_height']
        if check_height and self.height() != height - 1:
            return False
        if height == 0:
            return hash_header(header) == constants.net.GENESIS
        try:
            prev_hash = self.get_hash(height - 1)
        except Exception:
            return False
        if prev_hash != header.get('prev_block_hash'):
            return False
        headers = {header.get('block_height'): header}
        try:
            target = self.get_target(height, headers)
        except (MissingHeader, InvalidHeader):
            return False
        try:
            self.verify_header(header, prev_hash, target)
        except BaseException as e:
            return False
        return True

    async def connect_chunk(self, start_height: int, hexdata: str) -> bool:
        assert start_height >= 0, start_height
        try:
            data = bfh(hexdata)
            # This is computationally intensive (thanks DGW)
            self.verify_chunk(start_height, data)
            self.save_chunk(start_height, data)
            return True
        except BaseException as e:
            self.logger.info(f'verify_chunk from height {start_height} failed: {repr(e)}')
            return False

    def get_checkpoints(self):
        # For each 2016-block chunk: the hash and target of its LAST block,
        # i.e. heights 2015, 4031, ... -- matching contrib/checkpoint_generator.py.
        # Targets are per-block on Avian, so this is that block's own target,
        # not a value that applies to the chunk.
        cp = []
        n = self.height() // 2016
        for index in range(n):
            h = self.get_hash((index+1) * 2016 - 1)
            target = self.get_target((index+1) * 2016 - 1)
            cp.append((h, target))
        return cp


def check_header(header: dict) -> Optional[Blockchain]:
    """Returns any Blockchain that contains header, or None."""
    if type(header) is not dict:
        return None
    with blockchains_lock: chains = list(blockchains.values())
    for b in chains:
        if b.check_header(header):
            return b
    return None


def can_connect(header: dict) -> Optional[Blockchain]:
    """Returns the Blockchain that has a tip that directly links up
    with header, or None.
    """
    with blockchains_lock: chains = list(blockchains.values())
    for b in chains:
        if b.can_connect(header):
            return b
    return None


def get_chains_that_contain_header(height: int, header_hash: str) -> Sequence[Blockchain]:
    """Returns a list of Blockchains that contain header, best chain first."""
    with blockchains_lock: chains = list(blockchains.values())
    chains = [chain for chain in chains
              if chain.check_hash(height=height, header_hash=header_hash)]
    chains = sorted(chains, key=lambda x: x.get_chainwork(), reverse=True)
    return chains
