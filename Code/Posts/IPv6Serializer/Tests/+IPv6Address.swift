import IPv6Serializer

extension IPv6Address {
    func asUInt128() -> UInt128 {
        bitCast(self.storage, to: UInt128.self).bigEndian
    }
}
