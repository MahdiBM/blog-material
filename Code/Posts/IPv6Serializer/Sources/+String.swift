extension String {
    /// Creates a new string with the specified capacity in UTF-8 code units, and
    /// then calls the given closure with an `OutputSpan` to initialize the string's
    /// contents.
    ///
    /// This initializer replaces ill-formed UTF-8 sequences with the Unicode
    /// replacement character (`"\u{FFFD}"`). This may require resizing
    /// the buffer beyond its original capacity.
    ///
    /// Proposed in [SE-0485](https://github.com/swiftlang/swift-evolution/blob/main/proposals/0485-outputspan.md?plain=1#L590-L603).
    /// Modified to use `OutputRawSpan` instead of `OutputSpan<UTF8.CodeUnit>`.
    @inlinable
    init<E: Error>(
        repairingUTF8WithCapacity capacity: Int,
        initializingUTF8With initializer: (inout OutputRawSpan) throws(E) -> Void
    ) throws(E) {
        try self.init(unsafeUninitializedCapacity: capacity) { buffer throws(E) in
            let buffer = UnsafeMutableRawBufferPointer(buffer)
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            try initializer(&outputSpan)
            return unsafe outputSpan.finalize(for: buffer)
        }
    }
}
