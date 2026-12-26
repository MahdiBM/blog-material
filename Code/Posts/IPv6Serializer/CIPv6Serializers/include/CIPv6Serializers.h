#pragma once

#include <sys/socket.h>

#ifdef __cplusplus
extern "C" {
#endif

const char *llvm_libc_inet_ntop(int af, const void *src, char *dst, socklen_t size);
const char *frr_inet_ntop(int af, const void *src, char *dst, socklen_t size);

#ifdef __cplusplus
}

#include <array>
#include <cstddef>
#include <cstdint>

using AdaIPv6Address = std::array<uint16_t, 8>;
AdaIPv6Address ada_ipv6_address(const void *src);

namespace ada::serializers {
size_t ipv6(const AdaIPv6Address &address, char *output) noexcept;
}
#endif
