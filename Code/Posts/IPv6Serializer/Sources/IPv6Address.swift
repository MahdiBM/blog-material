/// An IPv6 address.
///
/// IPv6 addresses are defined as 128-bit integers in [IETF RFC 4291].
/// They are usually represented as eight 16-bit segments.
///
/// [IETF RFC 4291]: https://datatracker.ietf.org/doc/html/rfc4291
public struct IPv6Address: Sendable {
    /// The underlying 16 bytes representing this IPv6 address, in big-endian byte order.
    @usableFromInline
    package var storage: [16 of UInt8]

    /// Whether this address is an IPv4-mapped address, or not.
    /// Equivalent to `::FFFF:0:0/96` (aka `::FFFF:0.0.0.0/96`) in CIDR notation.
    ///
    /// Defined in [IETF RFC 4291].
    ///
    /// [IETF RFC 4291]: https://datatracker.ietf.org/doc/html/rfc4291
    @inlinable
    @inline(always)
    public var isIPv4Mapped: Bool {
        let bytes = self.storage.span.bytes
        return bytes.load(fromByteOffset: 0, as: UInt64.self) == 0
            && bytes.load(fromByteOffset: 8, as: UInt32.self) == UInt32(0x0000_FFFF).bigEndian
    }

    /// Initialize an `IPv6Address` from its raw 128-bit unsigned integer representation.
    /// For example `IPv6Address(0x0102_0304_0506_0708_090A_0B0C_0D0E_0F10)` will
    /// result in an IP address equal to `0102:0304:0506:0708:090A:0B0C:0D0E:0F10`.
    /// Or `IPv6Address(0x0102)` will result in an IP address equal to `::0102`.
    @inlinable
    public init(_ address: UInt128) {
        self.storage = bitCast(address.bigEndian, to: [16 of UInt8].self)
    }
}

extension IPv6Address: ExpressibleByIntegerLiteral {
    /// Initialize an `IPv6Address` from its raw 128-bit unsigned integer representation.
    /// For example `IPv6Address(0x0102_0304_0506_0708_090A_0B0C_0D0E_0F10)` will
    /// result in an IP address equal to `0102:0304:0506:0708:090A:0B0C:0D0E:0F10`.
    /// Or `IPv6Address(0x0102)` will result in an IP address equal to `::0102`.
    @inlinable
    public init(integerLiteral value: UInt128) {
        self.init(value)
    }
}
