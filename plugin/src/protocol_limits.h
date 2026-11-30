// Числа протокола v1. Текст договора — docs/wiki/Протокол-плагина.md,
// машина — plugin/protocol/v1/constants.json. Меняются только вместе.

#pragma once

#include <cstdint>

namespace ruatc {

constexpr int kProtocolVersion = 1;
constexpr int kPluginPort = 16420;
constexpr int kBrainPort = 16421;
constexpr int kMaxPacketBytes = 32768;
constexpr int kRecvBufferBytes = 65536;
constexpr int kMaxAircraft = 63;
constexpr int kMaxBatchMessages = 64;
constexpr int kMaxParts = 8;
constexpr int kMaxErrorsRetained = 8;
constexpr int kErrorDatagramsPerSec = 5;
constexpr int kLogLinesPerSec = 5;
constexpr int kQueueLimit = 256;
constexpr int kDetailMaxLen = 200;
constexpr int kCslNamesMax = 32;
constexpr int kCslNameMaxLen = 64;
constexpr double kHeartbeatTimeoutS = 3.0;
constexpr double kHoldAfterS = 0.5;
constexpr double kStatusPeriodS = 1.0;
constexpr double kTcasRetryS = 1.0;
constexpr std::uint64_t kSeqModulus = 4294967296ull;
constexpr std::uint64_t kSeqWindow = 2147483648ull;
constexpr std::uint32_t kSeqMax = 4294967295u;
constexpr int kModeSMin = 1;
constexpr int kModeSMax = 16777215;
constexpr double kAltFtMin = -2000.0;
constexpr double kAltFtMax = 200000.0;

constexpr const char* kAppName = "ru-atc";
constexpr const char* kPluginName = "ru-atc-traffic";
constexpr const char* kPluginVersion = "0.4.0-beta";
constexpr const char* kLogPrefix = "RU ATC Traffic";
constexpr const char* kHost = "127.0.0.1";

}  // namespace ruatc
