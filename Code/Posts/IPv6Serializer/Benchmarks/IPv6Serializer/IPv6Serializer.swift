import Benchmark
import CIPv6Serializers
import IPv6Serializer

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
#error("The IPv6SerializerBenchs module was unable to identify your C library.")
#endif

let benchmarks: @Sendable () -> Void = {
    Benchmark.defaultConfiguration.maxDuration = .seconds(5)
    Benchmark.defaultConfiguration.warmupIterations = 10
    Benchmark.defaultConfiguration.maxIterations = 10
    Benchmark.defaultConfiguration.units[.cpuUser] = .kilo

    let bigLoopIterations = 1_000_000

    // MARK: - Multiple_IPs

    // [
    //     "::1",
    //     "::",
    //     "2606:4700:4700::1111",
    //     "2606:4700:4700::1001",
    //     "2001:4860:4860::8888",
    //     "2001:4860:4860:0:0:0:0:8844",
    //     "2620:FE::FE",
    //     "2620:119:35::35",
    //     "2620:0:ccc::2",
    //     "2a03:2880:f177:185:face:b00c:0:25de",
    //     "2a03:2880:f177:185::",
    //     "2600:9000:2241:5800:0001:5a21:7c40:93a1",
    //     "2600:9000:2241:5800::",
    //     "::ffff:151.101.1.140",
    //     "64:ff9b::8.8.8.8",
    //     "2606:4700::6810:84e5",
    //     "2400:cb00:2049:1::a29f:1804",
    //     "2606:2800:220:1:248:1893:25c8:1946",
    //     "2001:0500:0002:0000:0000:0000:0000:000c",
    //     "2001:503:ba3e::2:30",
    //     "2001:7fd::1",
    //     "FE80::1FF:FE23:4567:890A",
    //     "fe80::200:5eff:fe00:5213",
    //     "fe80::",
    //     "ff02::1",
    //     "ff02::1:ff00:1",
    //     "ff05:0:0:0:0:0:1:3",
    //     "2001:41d0:302:2200::180",
    //     "2A01:4F8:C010:D56::1",
    //     "2a01:4f8:c010:d56::",
    //     "2a00:1450:4001:c15::8a",
    //     "fd00:ec2:0:0:0:0:0:254",
    // ]
    let ipv6MultipleIPs: [32 of IPv6Address] = [
        0x0000_0000_0000_0000_0000_0000_0000_0001,
        0x0000_0000_0000_0000_0000_0000_0000_0000,
        0x2606_4700_4700_0000_0000_0000_0000_1111,
        0x2606_4700_4700_0000_0000_0000_0000_1001,
        0x2001_4860_4860_0000_0000_0000_0000_8888,
        0x2001_4860_4860_0000_0000_0000_0000_8844,
        0x2620_00fe_0000_0000_0000_0000_0000_00fe,
        0x2620_0119_0035_0000_0000_0000_0000_0035,
        0x2620_0000_0ccc_0000_0000_0000_0000_0002,
        0x2a03_2880_f177_0185_face_b00c_0000_25de,
        0x2a03_2880_f177_0185_0000_0000_0000_0000,
        0x2600_9000_2241_5800_0001_5a21_7c40_93a1,
        0x2600_9000_2241_5800_0000_0000_0000_0000,
        0x0000_0000_0000_0000_0000_ffff_9765_018c,
        0x0064_ff9b_0000_0000_0000_0000_0808_0808,
        0x2606_4700_0000_0000_0000_0000_6810_84e5,
        0x2400_cb00_2049_0001_0000_0000_a29f_1804,
        0x2606_2800_0220_0001_0248_1893_25c8_1946,
        0x2001_0500_0002_0000_0000_0000_0000_000c,
        0x2001_0503_ba3e_0000_0000_0000_0002_0030,
        0x2001_07fd_0000_0000_0000_0000_0000_0001,
        0xfe80_0000_0000_0000_01ff_fe23_4567_890a,
        0xfe80_0000_0000_0000_0200_5eff_fe00_5213,
        0xfe80_0000_0000_0000_0000_0000_0000_0000,
        0xff02_0000_0000_0000_0000_0000_0000_0001,
        0xff02_0000_0000_0000_0000_0001_ff00_0001,
        0xff05_0000_0000_0000_0000_0000_0001_0003,
        0x2001_41d0_0302_2200_0000_0000_0000_0180,
        0x2a01_04f8_c010_0d56_0000_0000_0000_0001,
        0x2a01_04f8_c010_0d56_0000_0000_0000_0000,
        0x2a00_1450_4001_0c15_0000_0000_0000_008a,
        0xfd00_0ec2_0000_0000_0000_0000_0000_0254,
    ]

    // MARK: Try1_Multiple_IPs

    Benchmark(
        "Try1_Multiple_IPs_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try1().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try1_Multiple_IPs_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            for idx in ipv6MultipleIPs.indices {
                Try1().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try1_Multiple_IPs_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try1().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    // MARK: Try2_Multiple_IPs

    Benchmark(
        "Try2_Multiple_IPs_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try2().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try2_Multiple_IPs_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            for idx in ipv6MultipleIPs.indices {
                Try2().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try2_Multiple_IPs_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try2().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    // MARK: Try3_Multiple_IPs

    Benchmark(
        "Try3_Multiple_IPs_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try3().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try3_Multiple_IPs_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            for idx in ipv6MultipleIPs.indices {
                Try3().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try3_Multiple_IPs_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try3().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    // MARK: Try4_Multiple_IPs

    Benchmark(
        "Try4_Multiple_IPs_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try4().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try4_Multiple_IPs_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            for idx in ipv6MultipleIPs.indices {
                Try4().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try4_Multiple_IPs_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try4().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    // MARK: Try5_Multiple_IPs

    Benchmark(
        "Try5_Multiple_IPs_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try5().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try5_Multiple_IPs_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            for idx in ipv6MultipleIPs.indices {
                Try5().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    Benchmark(
        "Try5_Multiple_IPs_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var outputSpan = unsafe OutputRawSpan(buffer: buffer, initializedCount: 0)
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                Try5().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: &outputSpan
                )
                let written = outputSpan.byteCount
                unsafe blackHole(buffer)
                blackHole(written)
                outputSpan.removeLast(written)
            }
            _ = unsafe outputSpan.finalize(for: buffer)
        }
    }

    // MARK: Try6_Multiple_IPs

    Benchmark(
        "Try6_Multiple_IPs_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let written = unsafe Try6().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: buffer
                )
                unsafe blackHole(buffer)
                blackHole(written)
            }
        }
    }

    Benchmark(
        "Try6_Multiple_IPs_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            for idx in ipv6MultipleIPs.indices {
                let written = unsafe Try6().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: buffer
                )
                unsafe blackHole(buffer)
                blackHole(written)
            }
        }
    }

    Benchmark(
        "Try6_Multiple_IPs_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPs = ipv6MultipleIPs.span
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let written = unsafe Try6().writeAsText(
                    ipv6: ipv6MultipleIPs[idx],
                    writingInto: buffer
                )
                unsafe blackHole(buffer)
                blackHole(written)
            }
        }
    }

    // MARK: Multiple_IPs_inet_ntop

    let ipv6MultipleIPsInetNtop: [32 of in6_addr] = .init { idx in
        unsafe unsafeBitCast(ipv6MultipleIPs[idx].storage, to: in6_addr.self)
    }

    Benchmark(
        "Multiple_IPs_inet_ntop_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let result = unsafe inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    Benchmark(
        "Multiple_IPs_inet_ntop_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            for idx in ipv6MultipleIPs.indices {
                let result = unsafe inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    Benchmark(
        "Multiple_IPs_inet_ntop_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let result = unsafe inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    // MARK: Multiple_IPs_llvm_libc_inet_ntop

    Benchmark(
        "Multiple_IPs_llvm_libc_inet_ntop_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let result = unsafe llvm_libc_inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    Benchmark(
        "Multiple_IPs_llvm_libc_inet_ntop_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            for idx in ipv6MultipleIPs.indices {
                let result = unsafe llvm_libc_inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    Benchmark(
        "Multiple_IPs_llvm_libc_inet_ntop_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let result = unsafe llvm_libc_inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    // MARK: Multiple_IPs_frr_inet_ntop

    Benchmark(
        "Multiple_IPs_frr_inet_ntop_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let result = unsafe frr_inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    Benchmark(
        "Multiple_IPs_frr_inet_ntop_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            for idx in ipv6MultipleIPs.indices {
                let result = unsafe frr_inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    Benchmark(
        "Multiple_IPs_frr_inet_ntop_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            var addresses = ipv6MultipleIPsInetNtop
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPs.count))
                let result = unsafe frr_inet_ntop(
                    AF_INET6,
                    &addresses[idx],
                    buffer.baseAddress,
                    socklen_t(buffer.count)
                )
                unsafe blackHole(buffer)
                blackHole(Int(bitPattern: result))
            }
        }
    }

    // MARK: Multiple_IPs_ada_url

    let ipv6MultipleIPsAda: [32 of AdaIPv6Address] = .init { idx in
        var address = ipv6MultipleIPsInetNtop[idx]
        return unsafe ada_ipv6_address(&address)
    }

    Benchmark(
        "Multiple_IPs_ada_url_CPUUser_1M",
        configuration: .init(metrics: [.cpuUser])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPsAda = ipv6MultipleIPsAda.span
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPsAda.count))
                let written = unsafe ada.serializers.ipv6(
                    ipv6MultipleIPsAda[idx],
                    buffer.baseAddress
                )
                unsafe blackHole(buffer)
                blackHole(written)
            }
        }
    }

    Benchmark(
        "Multiple_IPs_ada_url_Malloc_32",
        configuration: .init(metrics: [.mallocCountTotal])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPsAda = ipv6MultipleIPsAda.span
            for idx in ipv6MultipleIPsAda.indices {
                let written = unsafe ada.serializers.ipv6(
                    ipv6MultipleIPsAda[idx],
                    buffer.baseAddress
                )
                unsafe blackHole(buffer)
                blackHole(written)
            }
        }
    }

    Benchmark(
        "Multiple_IPs_ada_url_PMU_1M",
        configuration: .init(metrics: [.instructions, .cycles, .branchMissRate])
    ) { benchmark in
        withUnsafeTemporaryAllocation(byteCount: 48, alignment: 16) { buffer in
            let ipv6MultipleIPsAda = ipv6MultipleIPsAda.span
            var rng = FastRNG()
            for _ in 0..<bigLoopIterations {
                let idx = Int(rng.next() % UInt64(ipv6MultipleIPsAda.count))
                let written = unsafe ada.serializers.ipv6(
                    ipv6MultipleIPsAda[idx],
                    buffer.baseAddress
                )
                unsafe blackHole(buffer)
                blackHole(written)
            }
        }
    }
}
