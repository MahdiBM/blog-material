import CIPv6Serializers
import IPv6Serializer
import Testing

#if os(Linux) || os(FreeBSD) || os(Android)

#if canImport(Glibc)
@preconcurrency import Glibc
#elseif canImport(Musl)
@preconcurrency import Musl
#elseif canImport(Android)
@preconcurrency import Android
#endif

#elseif os(Windows)
import ucrt
#elseif canImport(Darwin)
import Darwin
#elseif canImport(WASILibc)
@preconcurrency import WASILibc
#else
#error("The IPv6SerializerTests module was unable to identify your C library.")
#endif

@Suite
struct IPv6AddressTests {
    @Test func `IPv6Address byte order`() {
        let address: IPv6Address = 0x0102_0304_0506_0708_090A_0B0C_0D0E_0F10
        for index in address.storage.indices {
            #expect(address.storage[index] == UInt8(index + 1))
        }
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func ipv6AddressDescription_Try1(testCase: IPv6AddressTestCase) {
        let expected = testCase.uncompressedDescription
        let desc = Try1().makeDescription(source: testCase.address)
        #expect(desc == expected)
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func ipv6AddressDescription_Try2(testCase: IPv6AddressTestCase) {
        let expected = testCase.hexadecimalDescription
        let desc = Try2().makeDescription(source: testCase.address)
        #expect(desc == expected)
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func ipv6AddressDescription_Try3(testCase: IPv6AddressTestCase) {
        let expected = testCase.hexadecimalDescription
        let desc = Try3().makeDescription(source: testCase.address)
        #expect(desc == expected)
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func ipv6AddressDescription_Try4(testCase: IPv6AddressTestCase) {
        let expected = testCase.hexadecimalDescription
        let desc = Try4().makeDescription(source: testCase.address)
        #expect(desc == expected)
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func ipv6AddressDescription_Try5(testCase: IPv6AddressTestCase) {
        let expected = testCase.ipv4MappedDescription
        let desc = Try5().makeDescription(source: testCase.address)
        #expect(desc == expected)
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func ipv6AddressDescription_Try6(testCase: IPv6AddressTestCase) {
        let expected = testCase.ipv4MappedDescription
        let desc = Try6().makeDescription(source: testCase.address)
        #expect(desc == expected)
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func `C inet_ntop implementations work`(testCase: IPv6AddressTestCase) {
        let isIPv4Compatible = (0x1_0000...0xFFFF_FFFF).contains(testCase.address.asUInt128())
        let expected: String
        if isIPv4Compatible {
            let octets = (12..<16).map { String(testCase.address.storage[$0]) }
            expected = "::" + octets.joined(separator: ".")
        } else {
            expected = testCase.ipv4MappedDescription
        }
        #if canImport(Musl)
        let systemExpected = testCase.ipv4MappedDescription
        #else
        let systemExpected = expected
        #endif
        var bytes = unsafe unsafeBitCast(testCase.address.storage, to: in6_addr.self)
        let functions = unsafe [
            ("LLVM libc", llvm_libc_inet_ntop, expected),
            ("FRRouting", frr_inet_ntop, expected),
            ("inet_ntop", inet_ntop, systemExpected),
        ]
        for unsafe (name, serializer, expected) in unsafe functions {
            for size in 0...48 {
                withUnsafeTemporaryAllocation(of: CChar.self, capacity: max(size, 1)) { buffer in
                    unsafe buffer.initialize(repeating: 1)
                    let size: socklen_t = .init(size)
                    let result = unsafe serializer(AF_INET6, &bytes, buffer.baseAddress, size)
                    guard size > expected.utf8.count else {
                        let failed = unsafe result == nil
                        #expect(failed, "\(name), size \(size)")
                        return
                    }
                    let succeeded = unsafe result == UnsafePointer(buffer.baseAddress)
                    #expect(succeeded, "\(name), size \(size)")
                    guard succeeded else { return }
                    let output = UnsafeRawBufferPointer(buffer)
                    let description = unsafe String(
                        decoding: output[..<expected.utf8.count],
                        as: UTF8.self
                    )
                    #expect(description == expected, "\(name), size \(size)")
                    #expect(unsafe output[expected.utf8.count] == 0, "\(name), size \(size)")
                }
            }
        }
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func `Ada URL implementation works`(testCase: IPv6AddressTestCase) {
        let expected = "[\(testCase.hexadecimalDescription)]"
        var bytes = testCase.address.storage
        let address = unsafe ada_ipv6_address(&bytes)
        withUnsafeTemporaryAllocation(of: CChar.self, capacity: 48) { buffer in
            unsafe buffer.initialize(repeating: 1)
            let written = unsafe ada.serializers.ipv6(address, buffer.baseAddress)
            #expect(written == expected.utf8.count)
            let output = UnsafeRawBufferPointer(buffer)
            let description = unsafe String(decoding: output[..<expected.utf8.count], as: UTF8.self)
            #expect(description == expected)
            #expect(unsafe output[expected.utf8.count] == 1)
        }
    }

    @Test(arguments: IPv6AddressTestCase.all)
    func `IPv6Address isIPv4Mapped`(testCase: IPv6AddressTestCase) {
        #expect(testCase.address.isIPv4Mapped == testCase.isIPv4Mapped)
    }

    @Test(arguments: Array(0..<256))
    func `IPv6Address segments table contains correct values`(index: Int) throws {
        let (lowerBound, upperBound) = compressionRangeTable[index]
        let valueIndex = Int(IPv6Address.SegmentWriteTableEntry.indexTable[index])
        try #require(valueIndex < compressionRangesByRank.count)
        #expect(compressionRangesByRank[valueIndex] == (lowerBound, upperBound))

        var indices = [0, 1, 2, 3, 4, 5, 6, 7]
        var compressionSignIdx = 16
        var writeCsAtBeginning = false
        var shouldWriteCsAtEnd = false
        if upperBound != 16 {
            indices.removeSubrange(lowerBound...upperBound)
            if upperBound == 7 {
                shouldWriteCsAtEnd = true
                compressionSignIdx = 15
            } else if lowerBound == 0 {
                writeCsAtBeginning = true
                compressionSignIdx = upperBound &+ 1
            } else {
                compressionSignIdx = upperBound &+ 1
            }
        }
        var packedSegmentInfos: UInt64 = 0
        var colonsInSegmentInfos: UInt64 = 0
        for (offset, idx) in indices.enumerated() {
            let colons =
                UInt64(idx == compressionSignIdx ? 1 : 0)
                + UInt64(offset == 0 ? (writeCsAtBeginning ? 1 : 0) : 1)
            #expect(colons <= 3)
            colonsInSegmentInfos += colons
            packedSegmentInfos |= (UInt64(idx) | (colons &<< 3)) &<< (offset * 5)
        }
        let segmentsCount = UInt64(exactly: indices.count)!
        let colonsCount: UInt64
        if upperBound == 16 {
            colonsCount = segmentsCount - 1
        } else if writeCsAtBeginning || shouldWriteCsAtEnd {
            colonsCount = max(2, segmentsCount + 1)
        } else {
            colonsCount = segmentsCount
        }
        #expect(colonsCount == colonsInSegmentInfos + (shouldWriteCsAtEnd ? 2 : 0))
        var rawValue = packedSegmentInfos
        rawValue |= segmentsCount &<< 40
        rawValue |= (shouldWriteCsAtEnd ? 1 : 0) &<< 44
        let unpacked = IPv6Address.SegmentWriteTableEntry(forBitmap: UInt8(index))

        #expect(unpacked._rawValue == rawValue)
        #expect(unpacked.segmentsCount == indices.count)
        #expect(unpacked.shouldWriteCsAtEnd == shouldWriteCsAtEnd)
    }
}

/// 16 means no compression sign.
/// Each Element is a pair of (lowerBound, upperBound) of range of segments that should be compressed.
/// Each index of each element is the bitmap of the segments that are all-zero (1) or not (0).
/// For example the element at index 0b0011_1000 is `(3, 5)`, meaning segments 3, 4, 5 should be compressed.
private let compressionRangeTable: [(Int, Int)] = {
    var table = [(Int, Int)]()
    table.reserveCapacity(256)

    for index in 0..<256 {
        let bitmap = UInt8(index)

        var bestStart = -1
        var bestLength = 0
        var segment = 0
        while segment < 8 {
            if (bitmap >> segment) & 1 == 1 {
                var runEnd = segment
                while runEnd < 8 && (bitmap >> runEnd) & 1 == 1 {
                    runEnd += 1
                }
                let length = runEnd - segment
                if length > bestLength {
                    bestLength = length
                    bestStart = segment
                }
                segment = runEnd
            }
            segment += 1
        }

        let expected: (Int, Int)
        if bestLength >= 2 {
            expected = (bestStart, bestStart + bestLength - 1)
        } else {
            expected = (16, 16)
        }
        table.append(expected)
    }

    return table
}()

/// To move around `valueTable` entries in a way that's better for cache locality.
private let compressionRangesByRank: [29 of (Int, Int)] = [
    (16, 16), (3, 5), (4, 6), (3, 6), (3, 7), (3, 4), (4, 5), (2, 5),
    (4, 7), (2, 6), (2, 4), (5, 6), (2, 3), (1, 3), (5, 7), (6, 7),
    (0, 3), (1, 6), (0, 6), (1, 5), (1, 4), (1, 2), (2, 7), (1, 7),
    (0, 7), (0, 5), (0, 1), (0, 2), (0, 4),
]
