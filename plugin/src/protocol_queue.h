// Очередь уже разобранных датаграмм между сокетом и полётным циклом.
// Подряд идущие update схлопываются, лимит — queue_limit.

#pragma once

#include "protocol_types.h"

#include <chrono>
#include <cstdint>
#include <deque>
#include <mutex>
#include <optional>
#include <string>
#include <vector>

namespace ruatc {

struct Peer {
    std::uint32_t addr_be = 0x0100007f;  // 127.0.0.1 в сетевом порядке на little-endian не обязателен
    std::uint16_t port = 0;
};

struct QueuedDatagram {
    Datagram datagram;
    std::chrono::steady_clock::time_point received;
    Peer peer;
};

struct QueuedFault {
    ParseOutcome outcome;
    std::chrono::steady_clock::time_point received;
    Peer peer;
};

class IngressQueue {
public:
    // nullopt — кадр в очереди. Иначе несбрасываемый кадр не поместился.
    std::optional<QueuedDatagram> PushDatagram(QueuedDatagram item);
    void PushFault(QueuedFault fault);
    void PushLog(std::string line);

    std::vector<QueuedDatagram> DrainDatagrams();
    std::vector<QueuedFault> DrainFaults();
    std::vector<std::string> DrainLogs();

    std::size_t DatagramCount() const;

private:
    void Compact();
    void DropOldestUpdates();

    mutable std::mutex mu_;
    std::deque<QueuedDatagram> datagrams_;
    std::deque<QueuedFault> faults_;
    std::deque<std::string> logs_;
};

bool IsUpdateOnly(const Datagram& datagram);

}  // namespace ruatc
