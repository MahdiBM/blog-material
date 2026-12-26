@usableFromInline
package struct Try6: Sendable {
    @inlinable
    package init() {}

    @inlinable
    public func makeDescription(source: IPv6Address) -> String {
        String(unsafeUninitializedCapacity: 48) { buffer in
            let rawBuffer = UnsafeMutableRawBufferPointer(buffer)
            return unsafe self.writeAsText(
                ipv6: source,
                writingInto: rawBuffer
            )
        }
    }

    @usableFromInline
    package func writeAsText(
        ipv6: IPv6Address,
        writingInto buffer: UnsafeMutableRawBufferPointer
    ) -> Int {
        var storage = ipv6.storage
        if ipv6.isIPv4Mapped {
            /// Store the prefix for IPv4-mapped IPv6 addresses `::ffff:`, plus a trailing 0 byte.
            /// Later overwrite the trailing 0 byte.
            let prefix: UInt64 = 0x003A_6666_6666_3A3A
            unsafe buffer.storeBytes(of: prefix.littleEndian, as: UInt64.self)
            let ipv4 = withUnsafeBytes(of: &storage) { bytes in
                unsafe IPv4Address(
                    storage: bytes.load(fromByteOffset: 12, as: [4 of UInt8].self)
                )
            }
            let ipv4Buffer = unsafe UnsafeMutableRawBufferPointer(rebasing: buffer[7..<22])
            return unsafe 7 &+ ipv4.writeAsText(into: ipv4Buffer)
        }

        var writerIdx = 0
        withUnsafeBytes(of: &storage) { bytes in
            let bitmap: UInt8 = unsafe self.makeSegmentsBitmap(address: bytes)
            let entry = IPv6Address.SegmentWriteTableEntry(forBitmap: bitmap)
            let twoColons: [2 of UInt8] = [UInt8(ascii: ":"), UInt8(ascii: ":")]

            for segmentIdxInTextForm in 0..<entry.segmentsCount {
                let (segmentIdx, colonsCount) = entry.segmentDetails(for: segmentIdxInTextForm)
                unsafe buffer.storeBytes(
                    of: twoColons,
                    toByteOffset: writerIdx,
                    as: [2 of UInt8].self
                )
                writerIdx &+= colonsCount

                let segment = unsafe self.readSegment(of: bytes, at: segmentIdx)
                unsafe writeSegmentAsText(twoBytes: segment, into: buffer, advancingIdx: &writerIdx)
            }

            unsafe buffer.storeBytes(
                of: twoColons,
                toByteOffset: writerIdx,
                as: [2 of UInt8].self
            )
            writerIdx &+= entry.shouldWriteCsAtEnd ? 2 : 0
        }

        return writerIdx
    }

    /// Returns a UInt8, each bit representing whether
    /// the corresponding IPv6 segment is all-zero (1) or not (0).
    @inlinable
    @inline(always)
    func makeSegmentsBitmap(address bytes: UnsafeRawBufferPointer) -> UInt8 {
        let firstNibble = self.makeNibbleFor4Segments(
            of: unsafe bytes.loadUnaligned(fromByteOffset: 0, as: UInt64.self)
        )
        let secondNibble = self.makeNibbleFor4Segments(
            of: unsafe bytes.loadUnaligned(fromByteOffset: 8, as: UInt64.self)
        )
        return firstNibble | (secondNibble << 4)
    }

    /// Makes a nibble for 4 segments of a 64-bit word loaded from a big-endian address, each bit
    /// representing whether the segment at that lane is all-zero (1) or not (0).
    @inlinable
    func makeNibbleFor4Segments(of word: UInt64) -> UInt8 {
        /// `.littleEndian` has no effect on most hosts where the native endianness is little-endian.
        let word = word.littleEndian
        /// 4x 16-bit lanes, each for a segment
        /// `0x7FFF` == `0b0111_1111_1111_1111`
        let m: UInt64 = 0x7FFF_7FFF_7FFF_7FFF
        /// For each lane, if the lane is all zeros, it will result in a 0x7FFF.
        /// Else it'll result in a value with the top bit set to 1, example: 0b1000_0010_1001_0100.
        /// The only exception is when the lane value is 0b1000_0000_0000_0000 which will be counted as zero.
        let partial_topBitsSetIfLaneNonZero = (word & m) &+ m
        /// Now we remove that exception by ORing the original word with the result.
        /// Now if a top bit in a lane/segment is set to 1, then the segment is not zero.
        let topBitsSetIfLaneNonZero = partial_topBitsSetIfLaneNonZero | word
        /// Make sure all bits are set to 0, other than the top bits, which are set to 1
        /// if the corresponding segment was zero.
        let topBitsSetIfLaneZero = ~topBitsSetIfLaneNonZero
        let m1111: UInt64 = 0b1000000000000000_1000000000000000_1000000000000000_1000000000000000
        let lowBitsSetIfLaneZero = ((topBitsSetIfLaneZero & m1111) >> 15)
        let mGatherLanes: UInt64 =
            0b0000000000000001_0000000000000010_0000000000000100_0000000000001000
        /// Puts each low bit of a lane, into bits 49th-52nd.
        /// Then we bit shift by 48 to get each lane's bits into bits 1st-4th.
        let mask = ((lowBitsSetIfLaneZero &* mGatherLanes) >> 48)
        return UInt8(truncatingIfNeeded: mask)
    }

    /// Reads one of 8 different IPv6 segments given the index of the segment.
    func readSegment(of bytes: UnsafeRawBufferPointer, at index: Int) -> UInt16 {
        unsafe bytes.loadUnaligned(fromByteOffset: index &* 2, as: UInt16.self)
    }

    /// Writes `twoBytes` (an IPv6 segment) as RFC 5952 formatted hexadecimal into the `buffer`.
    func writeSegmentAsText(
        twoBytes: UInt16,
        into buffer: UnsafeMutableRawBufferPointer,
        advancingIdx idx: inout Int
    ) {
        /// `.littleEndian` has no effect on most hosts where the native endianness is little-endian.
        var nibbles = UInt32(twoBytes.littleEndian)
        /// `nibbles` is in form `0x00_00_2d_1c` here, byte-swapped.
        /// We make it `0x01_0c_02_0d`, so each nibble is in its own 8-bit lane.
        nibbles = ((nibbles >> 8) | (nibbles << 16)) & 0x00FF_00FF
        nibbles = ((nibbles << 4) | nibbles) & 0x0F0F_0F0F

        /// Now we add 6 to each lane. If it overflows to more than 4 bits, we know the lane contained
        /// a hex digit in range 10...15 (a...f). Otherwise it contained a digit in range 0...9.
        /// For `0x01_0c_02_0d`, we'll have something in form `0x00_01_00_01` here.
        /// If 1, then the lane contained a to f.
        let above9Mask = ((nibbles &+ 0x0606_0606) & 0x1010_1010) >> 4
        /// 0x27
        let adjustment = UInt32(UInt8(ascii: "a") - UInt8(ascii: "0") - 10)
        /// This will make the a to f lanes contain 0x27, and the 0...9 lanes contain 0.
        /// 0x00_01_00_01 x 0x27 = 0x00_27_00_27
        let above9Base = above9Mask &* adjustment
        /// Now we add 0x30 (ASCII code of "0") to each lane. If the lane contained 0...9, we'll be all-good.
        /// Otherwise we add the 0x27s to the lanes, which adds to the 0x30s and to the 0-15 values and
        /// will be in range (0x30 + 0x27 + 10)...(0x30 + 0x27 + 15), which is 0x61...0x66,
        /// which is the range for ASCII codes of "a" to "f".
        let hexASCII = nibbles &+ 0x3030_3030 &+ above9Base

        /// Now let's take the leading 0s into account.
        /// We don't want to write any leading 0s.
        let reversedBytes = hexASCII.byteSwapped
        /// If all 4 digits are 0 we still need to write 1 zero, so we turn on the least significant bit.
        let zeroDigitsCountMax3 = (nibbles | 1).leadingZeroBitCount >> 3
        let toStore = reversedBytes &>> (zeroDigitsCountMax3 &* 8)

        /// `.littleEndian` has no effect on most hosts where the native endianness is little-endian.
        unsafe buffer.storeBytes(of: toStore.littleEndian, toByteOffset: idx, as: UInt32.self)
        idx &+= 4 &- zeroDigitsCountMax3
    }
}
