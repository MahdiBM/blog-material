/// An IPv4 address.
///
/// IPv4 addresses are defined as 32-bit integers in [IETF RFC 791].
/// They are usually represented as four bytes.
///
/// [IETF RFC 791]: https://datatracker.ietf.org/doc/html/rfc791
public struct IPv4Address: Sendable {
    /// The underlying 4 bytes representing this IPv4 address, in big-endian byte order.
    @usableFromInline
    package var storage: [4 of UInt8]
}

extension IPv4Address {
    /// Initialize an `IPv4Address` from its raw 32-bit unsigned integer representation.
    @inlinable
    public init(_ address: UInt32) {
        self.storage = bitCast(address.bigEndian, to: [4 of UInt8].self)
    }
}
