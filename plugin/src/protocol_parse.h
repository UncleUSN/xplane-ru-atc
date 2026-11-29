// Шаги 1–7 разбора датаграммы. Сессию и окно seq сюда не кладём:
// их решает полётный цикл, чтобы ошибка применения не сдвигала last.

#pragma once

#include "protocol_types.h"

#include <cstddef>
#include <cstdint>

namespace ruatc {

ParseOutcome ParseDatagram(const std::uint8_t* data, std::size_t size);

}  // namespace ruatc
