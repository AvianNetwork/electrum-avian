"""Asset-name limits, checked against Avian Core's consensus rules.

electrum/asset.py is a transcription of src/assets/assets.cpp in Avian Core,
check for check. These tests pin the length boundaries to the numbers that
file uses, because a wallet that is more permissive than consensus builds
transactions the network will reject, and the user only finds out at
broadcast.

Core, in IsTypeCheckNameValid:

    static const auto MAX_NAME_LENGTH = 31;

    root and sub assets  reject if len > MAX_NAME_LENGTH - 1   -> 30 max
                         ("need to leave one extra char for OWNER indicator")
    every other type     reject if len > MAX_NAME_LENGTH       -> 31 max

    message channels additionally cap the part after '~' at
    MAX_CHANNEL_NAME_LENGTH = 12.
"""

import unittest

from electrum.asset import (
    get_error_for_asset_typed,
    AssetType,
    MAX_NAME_LENGTH,
    MAX_CHANNEL_NAME_LENGTH,
)


# The longest name Avian Core accepts for each type.
CORE_MAX_LENGTH = {
    AssetType.ROOT: 30,
    AssetType.SUB: 30,
    AssetType.OWNER: 31,
    AssetType.QUALIFIER: 31,
    AssetType.SUB_QUALIFIER: 31,
    AssetType.RESTRICTED: 31,
    AssetType.UNIQUE: 31,
}


def name_of_length(asset_type: AssetType, n: int) -> str:
    """A name of exactly n characters, valid in every respect but length."""
    if asset_type is AssetType.ROOT:
        return 'A' * n
    if asset_type is AssetType.SUB:
        return 'AAA/' + 'A' * (n - 4)
    if asset_type is AssetType.OWNER:
        return 'A' * (n - 1) + '!'
    if asset_type is AssetType.QUALIFIER:
        return '#' + 'A' * (n - 1)
    if asset_type is AssetType.SUB_QUALIFIER:
        return '#AAA/#' + 'A' * (n - 6)
    if asset_type is AssetType.RESTRICTED:
        return '$' + 'A' * (n - 1)
    if asset_type is AssetType.UNIQUE:
        return 'AAA#' + 'A' * (n - 4)
    raise AssertionError(asset_type)


class TestAssetNameLengthMatchesConsensus(unittest.TestCase):

    def test_max_name_length_constant_matches_core(self):
        # If this ever changes, every boundary below moves with it, so the
        # constant is worth pinning on its own.
        self.assertEqual(31, MAX_NAME_LENGTH)

    def test_max_channel_name_length_constant_matches_core(self):
        self.assertEqual(12, MAX_CHANNEL_NAME_LENGTH)

    def test_longest_accepted_name_per_type(self):
        for asset_type, core_max in CORE_MAX_LENGTH.items():
            with self.subTest(asset_type=asset_type.name):
                name = name_of_length(asset_type, core_max)
                self.assertEqual(core_max, len(name))
                self.assertIsNone(
                    get_error_for_asset_typed(name, asset_type),
                    f'{asset_type.name} of {core_max} chars should be valid',
                )

    def test_one_character_over_is_rejected_per_type(self):
        for asset_type, core_max in CORE_MAX_LENGTH.items():
            with self.subTest(asset_type=asset_type.name):
                name = name_of_length(asset_type, core_max + 1)
                self.assertEqual(core_max + 1, len(name))
                error = get_error_for_asset_typed(name, asset_type)
                self.assertIsNotNone(
                    error,
                    f'{asset_type.name} of {core_max + 1} chars must be '
                    f'rejected: Avian Core rejects it, so the network would '
                    f'too',
                )
                self.assertIn('max length', error)

    def test_root_leaves_room_for_the_owner_suffix(self):
        # This is why root and sub are one shorter than everything else: a
        # 30-character root asset implies a 31-character owner asset, which is
        # exactly at the limit.
        root = name_of_length(AssetType.ROOT, 30)
        self.assertIsNone(get_error_for_asset_typed(root, AssetType.ROOT))
        self.assertIsNone(get_error_for_asset_typed(root + '!', AssetType.OWNER))

    def test_message_channel_tag_is_capped_separately(self):
        # 'AAA~' plus a 12-character channel name is the longest Core takes,
        # even though 16 is well under MAX_NAME_LENGTH.
        self.assertIsNone(
            get_error_for_asset_typed('AAA~' + 'A' * 12, AssetType.MSG_CHANNEL))
        error = get_error_for_asset_typed('AAA~' + 'A' * 13, AssetType.MSG_CHANNEL)
        self.assertIsNotNone(error)
        self.assertIn('Channel name', error)


if __name__ == '__main__':
    unittest.main()
