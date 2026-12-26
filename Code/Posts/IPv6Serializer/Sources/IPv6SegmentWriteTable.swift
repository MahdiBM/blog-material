extension IPv6Address {
    @usableFromInline
    package struct SegmentWriteTableEntry: Sendable {
        /// - Bits 0-39: up to 8 segment-infos, 5 bits each. Bits 0-2 of each segment-info are the
        ///   segment index in the 16-byte 8-segment value, and bits 3-4 are how many colons precede
        ///   that segment. For example, bits 5-9 can correspond to segment at index 7 in the
        ///   16-byte 8-segment value, in which case the remaining 30 segment-info bits are ignored.
        /// - Bits 40-43: segments count.
        /// - Bit 44: whether to write the compression sign at the end.
        @usableFromInline
        package let _rawValue: UInt64
        /// The number of writable segments in the address.
        @inlinable
        package var segmentsCount: Int {
            Int((self._rawValue >> 40) & 0xF)
        }
        /// Write the compression sign at the end of the address.
        @inlinable
        package var shouldWriteCsAtEnd: Bool {
            (self._rawValue >> 44) & 1 == 1
        }

        /// Requires: index >=0, index < segmentsCount.
        /// Returns the segment index in the original segment-bytes of the IPv6 address and the number of colons preceding the segment at the given index.
        @inlinable
        func segmentDetails(for index: Int) -> (segmentIndex: Int, colonsCount: Int) {
            let segmentInfo = self._rawValue &>> (index &* 5)
            let segmentIdx = Int(truncatingIfNeeded: segmentInfo & 0x7)
            let colonsCount = Int(truncatingIfNeeded: (segmentInfo >> 3) & 0x3)
            return (segmentIdx, colonsCount)
        }

        /// The entry for the given all-zero-segments bitmap.
        @inline(always)
        package init(forBitmap bitmap: UInt8) {
            let valueIndex = Self.indexTable[Int(bitmap)]
            /// We know `indexTable` is a static table with values between 0 and 28.
            /// We also know `valueTable` has 29 elements.
            /// Therefore, the `unchecked:` subscript here is safe.
            self._rawValue = unsafe Self.valueTable[unchecked: Int(valueIndex)]
        }
    }
}

extension IPv6Address.SegmentWriteTableEntry {
    /// There are 256 different possible bitmaps, but only 29 distinct values for them.
    /// This table holds the index of each bitmap's entry in `valueTable` to keep `valueTable` compressed.
    @usableFromInline
    package static let indexTable: [256 of UInt8] = [
        0, 0, 0, 26, 0, 0, 21, 27, 0, 0, 0, 26, 12, 12, 13, 16,
        0, 0, 0, 26, 0, 0, 21, 27, 5, 5, 5, 26, 10, 10, 20, 28,
        0, 0, 0, 26, 0, 0, 21, 27, 0, 0, 0, 26, 12, 12, 13, 16,
        6, 6, 6, 26, 6, 6, 21, 27, 1, 1, 1, 1, 7, 7, 19, 25,
        0, 0, 0, 26, 0, 0, 21, 27, 0, 0, 0, 26, 12, 12, 13, 16,
        0, 0, 0, 26, 0, 0, 21, 27, 5, 5, 5, 26, 10, 10, 20, 28,
        11, 11, 11, 26, 11, 11, 21, 27, 11, 11, 11, 26, 12, 12, 13, 16,
        2, 2, 2, 2, 2, 2, 2, 27, 3, 3, 3, 3, 9, 9, 17, 18,
        0, 0, 0, 26, 0, 0, 21, 27, 0, 0, 0, 26, 12, 12, 13, 16,
        0, 0, 0, 26, 0, 0, 21, 27, 5, 5, 5, 26, 10, 10, 20, 28,
        0, 0, 0, 26, 0, 0, 21, 27, 0, 0, 0, 26, 12, 12, 13, 16,
        6, 6, 6, 26, 6, 6, 21, 27, 1, 1, 1, 1, 7, 7, 19, 25,
        15, 15, 15, 26, 15, 15, 21, 27, 15, 15, 15, 26, 12, 12, 13, 16,
        15, 15, 15, 26, 15, 15, 21, 27, 5, 5, 5, 26, 10, 10, 20, 28,
        14, 14, 14, 14, 14, 14, 14, 27, 14, 14, 14, 14, 14, 14, 13, 16,
        8, 8, 8, 8, 8, 8, 8, 8, 4, 4, 4, 4, 22, 22, 23, 24,
    ]

    /// The distinct entries of the IPv6 segment-write table.
    /// The format is documented in `SegmentWriteTableEntry._rawValue`.
    /// The values are ranked based on their approximate frequency of occurrence in real-world IPv6
    /// addresses so as to exploit cache locality.
    @usableFromInline
    static let valueTable: [29 of UInt64] = [
        0x0000_087B_9AC5_A920, 0x0000_0500_00FB_2920, 0x0000_0500_0175_A920, 0x0000_0400_000B_A920,
        0x0000_1300_0000_2920, 0x0000_0600_1EEA_A920, 0x0000_0600_1F65_A920, 0x0000_0400_0007_D920,
        0x0000_1400_0005_A920, 0x0000_0300_0000_5D20, 0x0000_0500_00F7_5520, 0x0000_0600_2EC5_A920,
        0x0000_0600_1EE6_D120, 0x0000_0500_00F7_3680, 0x0000_1500_00C5_A920, 0x0000_1600_1AC5_A920,
        0x0000_0400_0007_B9B4, 0x0000_0200_0000_02E0, 0x0000_0100_0000_0017, 0x0000_0300_0000_3EC0,
        0x0000_0400_0007_BAA0, 0x0000_0600_1EE6_B260, 0x0000_1200_0000_0120, 0x0000_1100_0000_0000,
        0x0000_1000_0000_0000, 0x0000_0200_0000_01F6, 0x0000_0600_1EE6_B172, 0x0000_0500_00F7_3593,
        0x0000_0300_0000_3DD5,
    ]
}
