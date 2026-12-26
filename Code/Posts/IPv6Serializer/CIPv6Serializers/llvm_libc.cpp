//===----------------------------------------------------------------------===//
//
// Part of the LLVM Project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//

// https://github.com/llvm/llvm-project/tree/4db63ee847f2a9154a9869da51a8c575eb123923/libc/src
// arpa/inet/inet_ntop.cpp, __support/net/address.cpp, __support/ctype_utils.h
// Slightly modified for compilation purposes.

#include "CIPv6Serializers.h"
#include <arpa/inet.h>
#include <cassert>
#include <cerrno>
#include <cstring>

#if defined(__APPLE__) && !defined(s6_addr16)
#define s6_addr16 __u6_addr.__u6_addr16
#endif

namespace {
namespace internal {
inline __attribute__((always_inline)) constexpr char int_to_b36_char(int num) {
  // Can't actually use LIBC_ASSERT here because it depends on integer_to_string
  // which depends on this.

  // LIBC_ASSERT(num < 36);
  switch (num) {
  case 0:
    return '0';
  case 1:
    return '1';
  case 2:
    return '2';
  case 3:
    return '3';
  case 4:
    return '4';
  case 5:
    return '5';
  case 6:
    return '6';
  case 7:
    return '7';
  case 8:
    return '8';
  case 9:
    return '9';
  case 10:
    return 'a';
  case 11:
    return 'b';
  case 12:
    return 'c';
  case 13:
    return 'd';
  case 14:
    return 'e';
  case 15:
    return 'f';
  case 16:
    return 'g';
  case 17:
    return 'h';
  case 18:
    return 'i';
  case 19:
    return 'j';
  case 20:
    return 'k';
  case 21:
    return 'l';
  case 22:
    return 'm';
  case 23:
    return 'n';
  case 24:
    return 'o';
  case 25:
    return 'p';
  case 26:
    return 'q';
  case 27:
    return 'r';
  case 28:
    return 's';
  case 29:
    return 't';
  case 30:
    return 'u';
  case 31:
    return 'v';
  case 32:
    return 'w';
  case 33:
    return 'x';
  case 34:
    return 'y';
  case 35:
    return 'z';
  default:
    return '!';
  }
}
} // namespace internal

size_t ipv4_num_bytes(const uint8_t *src) {
  size_t result = 8; // four digits, three dots and '\0'
  for (unsigned i = 0; i < 4; ++i)
    result += (src[i] >= 10) + (src[i] >= 100);
  return result;
}

size_t ipv4_to_str_unchecked(const uint8_t *src, char *dst) {
  size_t pos = 0;
  for (unsigned i = 0; i < 4; ++i) {
    uint8_t val = src[i];
    if (val >= 100) {
      uint8_t cent = val / 100;
      uint8_t rem = val % 100;
      dst[pos++] = internal::int_to_b36_char(cent);
      dst[pos++] = internal::int_to_b36_char(rem / 10);
      dst[pos++] = internal::int_to_b36_char(rem % 10);
    } else if (val >= 10) {
      dst[pos++] = internal::int_to_b36_char(val / 10);
      dst[pos++] = internal::int_to_b36_char(val % 10);
    } else {
      dst[pos++] = internal::int_to_b36_char(val);
    }
    dst[pos++] = i < 3 ? '.' : '\0';
  }
  return pos;
}

size_t ipv6_to_str_unchecked(const struct in6_addr &src, char *dst) {
  // Find the longest run of zeroes to compress to "::"
  struct Run {
    unsigned start = 0;
    unsigned len = 0;
  };
  Run best, current;
  for (unsigned i = 0; i < 8; ++i) {
    uint16_t val = src.s6_addr16[i];
    if (val == 0) {
      ++current.len;
    } else {
      // In case of ties, the first sequence wins.
      if (current.len > best.len)
        best = current;
      current = {i + 1, 0};
    }
  }
  if (current.len > best.len)
    best = current;

  bool is_mapped =
      best.start == 0 &&
      (best.len == 6 || (best.len == 5 && src.s6_addr16[5] == 0xffff));
  unsigned num_words = is_mapped ? 6 : 8;

  size_t pos = 0;
  auto append_word = [&](unsigned i) {
    uint16_t word = ntohs(src.s6_addr16[i]);
    // This isn't using int_to_b36_char because it's large intermediate
    // representation prevents append_word from being inlined.
    static constexpr char DIGITS[] = "0123456789abcdef";
    if (word >= 0x1000) {
      dst[pos] = DIGITS[word >> 12];
      dst[pos + 1] = DIGITS[(word >> 8) & 0xf];
      dst[pos + 2] = DIGITS[(word >> 4) & 0xf];
      dst[pos + 3] = DIGITS[word & 0xf];
      pos += 4;
    } else if (word >= 0x100) {
      dst[pos] = DIGITS[word >> 8];
      dst[pos + 1] = DIGITS[(word >> 4) & 0xf];
      dst[pos + 2] = DIGITS[word & 0xf];
      pos += 3;
    } else if (word >= 0x10) {
      dst[pos] = DIGITS[(word >> 4) & 0xf];
      dst[pos + 1] = DIGITS[word & 0xf];
      pos += 2;
    } else {
      dst[pos] = DIGITS[word];
      pos += 1;
    }
  };

  if (best.len < 2) {
    // No compression
    for (unsigned i = 0; i < 7; ++i) {
      append_word(i);
      dst[pos++] = ':';
    }
    append_word(7);
    dst[pos++] = '\0';
    return pos;
  }

  // Left part
  for (unsigned i = 0; i < best.start; ++i) {
    append_word(i);
    dst[pos++] = ':';
  }
  // Compressed part
  if (best.start == 0)
    dst[pos++] = ':';
  dst[pos++] = ':';

  // Right part (if it exists)
  if (best.start + best.len < num_words) {
    unsigned end = num_words - 1;
    for (unsigned i = best.start + best.len; i < end; ++i) {
      append_word(i);
      dst[pos++] = ':';
    }
    append_word(end);
    if (num_words == 6)
      dst[pos++] = ':';
  }

  if (is_mapped) {
    pos += ipv4_to_str_unchecked(src.s6_addr + 12, dst + pos);
  } else {
    dst[pos++] = '\0';
  }

  return pos;
}

bool ipv4_to_str(const struct in_addr &src, char *dst, size_t size) {
  const auto *addr = reinterpret_cast<const uint8_t *>(&src);

  if (size < INET_ADDRSTRLEN) {
    if (size < ipv4_num_bytes(addr))
      return false;
  }

  ipv4_to_str_unchecked(addr, dst);
  return true;
}

bool ipv6_to_str(const struct in6_addr &src, char *dst, size_t size) {
  if (size >= INET6_ADDRSTRLEN) {
    ipv6_to_str_unchecked(src, dst);
    return true;
  }
  char buf[INET6_ADDRSTRLEN];
  size_t len = ipv6_to_str_unchecked(src, buf);
  assert(len < INET6_ADDRSTRLEN);
  if (len > size)
    return false;
  std::memcpy(dst, buf, len);
  return true;
}

} // namespace

const char *llvm_libc_inet_ntop(int af, const void *__restrict src,
                                char *__restrict dst, socklen_t size) {
  bool success;
  if (af == AF_INET) {
    success = ipv4_to_str(*reinterpret_cast<const struct in_addr *>(src),
                          dst, size);
  } else if (af == AF_INET6) {
    success = ipv6_to_str(*reinterpret_cast<const struct in6_addr *>(src),
                          dst, size);
  } else {
    errno = EAFNOSUPPORT;
    return nullptr;
  }

  if (!success) {
    errno = ENOSPC;
    return nullptr;
  }

  return dst;
}
