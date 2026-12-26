// https://github.com/ada-url/ada/blob/62daadd7348d76f870330d0f36162b1a74d99700/src/serializers.cpp
// Slightly modified to not be at a disadvantage of writing to std::string.
// SPDX-License-Identifier: Apache-2.0

#include "CIPv6Serializers.h"
#include <arpa/inet.h>
#include <cstring>

AdaIPv6Address ada_ipv6_address(const void *src) {
  AdaIPv6Address address;
  std::memcpy(address.data(), src, sizeof(uint16_t) * address.size());
  for (auto &word : address) {
    word = ntohs(word);
  }
  return address;
}

namespace ada::serializers {
namespace {

inline __attribute__((always_inline)) char* write_hex_u16(char* p, uint16_t v) noexcept {
  static constexpr char kHex[] = "0123456789abcdef";
  if (v >= 0x1000) {
    *p++ = kHex[(v >> 12) & 0xf];
    *p++ = kHex[(v >> 8) & 0xf];
    *p++ = kHex[(v >> 4) & 0xf];
    *p++ = kHex[v & 0xf];
  } else if (v >= 0x100) {
    *p++ = kHex[(v >> 8) & 0xf];
    *p++ = kHex[(v >> 4) & 0xf];
    *p++ = kHex[v & 0xf];
  } else if (v >= 0x10) {
    *p++ = kHex[(v >> 4) & 0xf];
    *p++ = kHex[v & 0xf];
  } else {
    *p++ = kHex[v & 0xf];
  }
  return p;
}

}  // namespace

void find_longest_sequence_of_ipv6_pieces(
    const std::array<uint16_t, 8>& address, size_t& compress,
    size_t& compress_length) noexcept {
  compress = 0;
  compress_length = 0;
  size_t i = 0;
  while (i < 8) {
    if (address[i] != 0) {
      ++i;
      continue;
    }
    size_t next = i + 1;
    while (next < 8 && address[next] == 0) {
      ++next;
    }
    const size_t count = next - i;
    if (count > compress_length) {
      compress_length = count;
      compress = i;
    }
    i = next;
  }
}

size_t ipv6(const std::array<uint16_t, 8>& address, char* output) noexcept {
  size_t compress = 0;
  size_t compress_length = 0;
  find_longest_sequence_of_ipv6_pieces(address, compress, compress_length);

  // Skip compression when the longest zero run is a single piece.
  if (compress_length <= 1) {
    compress = compress_length = 8;
  }

  // Max: '[' + 8*4 hex + 7 ':' + ']' = 41
  char* point = output;
  *point++ = '[';
  size_t piece_index = 0;
  while (true) {
    if (piece_index == compress) {
      *point++ = ':';
      // If we skip a value initially, we need to write '::'.
      if (piece_index == 0) {
        *point++ = ':';
      }
      piece_index += compress_length;
      if (piece_index == 8) {
        break;
      }
    }
    point = write_hex_u16(point, address[piece_index]);
    ++piece_index;
    if (piece_index == 8) {
      break;
    }
    *point++ = ':';
  }
  *point++ = ']';
  return static_cast<size_t>(point - output);
}

}  // namespace ada::serializers
