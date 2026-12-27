#if canImport(FoundationEssentials)
import FoundationEssentials
#else
/// We're in tests so should be fine
import Foundation
#endif

enum Resources: String {
    case ipv6SerializationTestCases = "IPv6SerializationTestCases.csv"

    func text() -> String {
        String(decoding: self.data(), as: UTF8.self)
    }

    func data() -> Data {
        try! Data(contentsOf: self.qualifiedURL())
    }

    private func qualifiedURL() -> URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("Resources")
            .appendingPathComponent("IPv6TestSuite")
            .appendingPathComponent(self.rawValue)
    }
}
