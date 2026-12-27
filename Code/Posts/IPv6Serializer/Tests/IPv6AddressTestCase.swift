import IPv6Serializer

struct IPv6AddressTestCase: Sendable {
    let address: IPv6Address
    let hexadecimalDescription: String
    let ipv4MappedDescription: String
    let uncompressedDescription: String
    let isIPv4Mapped: Bool
}

extension IPv6AddressTestCase {
    static let all: [Self] = {
        var rows = Resources.ipv6SerializationTestCases.text().split(
            omittingEmptySubsequences: false,
            whereSeparator: \.isNewline
        )
        if rows.last?.isEmpty == true {
            rows.removeLast()
        }
        precondition(rows.first == "address,hexadecimal,ipv4Mapped" && rows.count > 1)
        var addresses: Set<UInt128> = []
        return rows.dropFirst().map { row in
            let columns = row.split(separator: ",", omittingEmptySubsequences: false)
            guard columns.count == 3, columns[0].hasPrefix("0x"), !columns[1].isEmpty else {
                fatalError("Malformed test case row: \(row)")
            }

            let segments = columns[0].dropFirst(2).split(
                separator: "_",
                omittingEmptySubsequences: false
            )
            guard
                segments.count == 8,
                segments.allSatisfy({ $0.count == 4 && $0.allSatisfy(\.isHexDigit) }),
                let address = UInt128(segments.joined(), radix: 16)
            else {
                fatalError("Malformed test case address: \(columns[0])")
            }
            precondition(
                addresses.insert(address).inserted,
                "Duplicate test case address: \(columns[0])"
            )

            let isIPv4Mapped = address >> 32 == 0xFFFF
            let expectedMapped: String
            if isIPv4Mapped {
                let octets = [24, 16, 8, 0].map { String(UInt8(truncatingIfNeeded: address >> $0)) }
                expectedMapped = "::ffff:" + octets.joined(separator: ".")
            } else {
                expectedMapped = String(columns[1])
            }
            precondition(
                columns[2] == expectedMapped,
                "Inconsistent IPv4-mapped description: \(row)"
            )

            let uncompressedDescription = segments.map { segment in
                let digits = segment.drop(while: { $0 == "0" })
                return digits.isEmpty ? "0" : digits.lowercased()
            }.joined(separator: ":")

            return IPv6AddressTestCase(
                address: IPv6Address(address),
                hexadecimalDescription: String(columns[1]),
                ipv4MappedDescription: String(columns[2]),
                uncompressedDescription: uncompressedDescription,
                isIPv4Mapped: isIPv4Mapped
            )
        }
    }()
}
