@usableFromInline
package struct Try1: Sendable {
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

        for segmentIdx in 0...7 {
            let segment = self.readSegment(of: bytes, at: segmentIdx)
            self.writeSegmentAsText(twoBytes: segment, into: &buffer)

            if segmentIdx != 7 {
                buffer.append(UInt8(ascii: ":"))
            }
        }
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
