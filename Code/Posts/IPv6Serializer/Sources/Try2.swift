@usableFromInline
package struct Try2: Sendable {
    @inlinable
    package init() {}

    @inlinable
    public func makeDescription(source: IPv6Address) -> String {
        String(repairingUTF8WithCapacity: 48) { buffer in
            self.writeAsText(ipv6: source, writingInto: &buffer)
        }
    }

    @usableFromInline
    package func writeAsText(ipv6: IPv6Address, writingInto buffer: inout OutputRawSpan) {
        let bytes = ipv6.storage.span.bytes
        let bitmap: UInt8 = self.makeSegmentsBitmap(address: bytes)
        let entry = IPv6Address.SegmentWriteTableEntry(forBitmap: bitmap)

        for segmentIdxInTextForm in 0..<entry.segmentsCount {
            let (segmentIdx, colonsCount) = entry.segmentDetails(for: segmentIdxInTextForm)
            buffer.append(repeating: UInt8(ascii: ":"), count: colonsCount, as: UInt8.self)

            let segment = self.readSegment(of: bytes, at: segmentIdx)
            self.writeSegmentAsText(twoBytes: segment, into: &buffer)
        }

        if entry.shouldWriteCsAtEnd {
            buffer.append(repeating: UInt8(ascii: ":"), count: 2, as: UInt8.self)
        }
    }

    /// Returns a UInt8, each bit representing whether
    /// the corresponding IPv6 segment is all-zero (1) or not (0).
    @inlinable
    @inline(always)
    func makeSegmentsBitmap(address bytes: RawSpan) -> UInt8 {
        let firstNibble = self.makeNibbleFor4Segments(
            of: bytes.load(fromByteOffset: 0, as: UInt64.self)
        )
        let secondNibble = self.makeNibbleFor4Segments(
            of: bytes.load(fromByteOffset: 8, as: UInt64.self)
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
    func readSegment(of bytes: RawSpan, at index: Int) -> UInt16 {
        bytes.load(fromByteOffset: index &* 2, as: UInt16.self)
    }

    /// Writes `twoBytes` (an IPv6 segment) as RFC 5952 formatted hexadecimal into the `buffer`.
    @inline(always)
    func writeSegmentAsText(
        twoBytes: UInt16,
        into buffer: inout OutputRawSpan
    ) {
        let number = twoBytes.bigEndian
        let hexadecimal = String(number, radix: 16, uppercase: false)
        for byte in hexadecimal.utf8 {
            buffer.append(byte)
        }
    }
}
