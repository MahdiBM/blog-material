extension IPv4Address {
    /// Appends the textual representation of this address to `buffer`.
    /// Requires 15 bytes worth of room for the longest possible IPv4 address.
    @inline(always)
    package func writeAsText(into buffer: inout OutputRawSpan) {
        let bytes = self.storage.span.bytes
        let (paddedBytes, count) = bytes[0].asDecimal()
        /// The first segment has no leading `.`, so it writes the digits a byte lower.
        buffer.append((paddedBytes >> 8).littleEndian, as: UInt32.self)
        buffer.removeLast(4 - count)

        for idx in 1..<4 {
            let (paddedBytes, count) = bytes[idx].asDecimal()
            let withDot = paddedBytes | UInt32(UInt8(ascii: "."))
            buffer.append(withDot.littleEndian, as: UInt32.self)
            buffer.removeLast(3 - count)
        }
    }

    /// Writes the textual representation of this address into `buffer` and returns the number of
    /// bytes written.
    /// Requires 15 bytes worth of room for the longest possible IPv4 address.
    @inline(always)
    package func writeAsText(into buffer: UnsafeMutableRawBufferPointer) -> Int {
        let bytes = self.storage.span.bytes
        /// These are safe; We've already reserved max capacity needed for the longest possible
        /// IPv4 address, and only the last segment needs the 2 headroom bytes.
        let (paddedBytes, count) = bytes[0].asDecimal()
        /// The first segment has no leading `.`, so it writes the digits a byte lower.
        unsafe buffer.storeBytes(of: (paddedBytes >> 8).littleEndian, as: UInt32.self)
        var resultIdx = count

        for idx in 1..<4 {
            let (paddedBytes, count) = bytes[idx].asDecimal()
            unsafe buffer.storeBytes(
                of: (paddedBytes | UInt32(UInt8(ascii: "."))).littleEndian,
                toByteOffset: resultIdx,
                as: UInt32.self
            )
            resultIdx += count + 1
        }

        return resultIdx
    }
}
