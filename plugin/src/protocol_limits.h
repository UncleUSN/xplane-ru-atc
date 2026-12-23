// Числа протокола v1. Текст договора — docs/wiki/Протокол-плагина.md,
// машина — plugin/protocol/v1/constants.json. Меняются только вместе.

#pragma once

#include "ru_atc_version.h"

#include <cstdint>

#ifndef RU_ATC_PLUGIN_VERSION
#error "RU_ATC_PLUGIN_VERSION задаёт CMake из ru_atc/__init__.py"
#endif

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
// Доли 0…1 в секунду сим-времени. Шасси около 8 с, закрылки около 5 с.
constexpr double kGearRate = 0.12;
constexpr double kFlapRate = 0.20;
constexpr double kSlatRate = 0.25;
constexpr double kSpoilerRate = 0.80;
constexpr double kSpeedbrakeRate = 0.50;
constexpr double kThrustRate = 0.40;
constexpr double kReverseRate = 0.50;
constexpr double kNoseWheelRateDeg = 40.0;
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
// Та же строка, что __version__ в ru_atc/__init__.py. CMake подставляет её в ru_atc_version.h.
constexpr const char* kPluginVersion = RU_ATC_PLUGIN_VERSION;
constexpr const char* kLogPrefix = "RU ATC Traffic";
constexpr const char* kHost = "127.0.0.1";

}  // namespace ruatc
