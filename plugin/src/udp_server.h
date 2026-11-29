// UDP 127.0.0.1. Поток только читает и кладёт кадр в очередь.
// XPLM отсюда не вызывается.

#pragma once

#include "protocol_queue.h"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <functional>
#include <mutex>
#include <string>
#include <thread>

namespace ruatc {

class UdpServer {
public:
    explicit UdpServer(int port);
    ~UdpServer();

    UdpServer(const UdpServer&) = delete;
    UdpServer& operator=(const UdpServer&) = delete;

    void Start(std::function<void(const std::string&, std::chrono::steady_clock::time_point)> on_schema);
    void Stop();

    int BoundPort() const { return bound_port_.load(); }
    bool Send(const Peer& peer, const std::string& bytes);

    IngressQueue& Queue() { return queue_; }

private:
    void Run();
    bool EnsureBound();
    void CloseSocket();
    // false — recvfrom вернул ошибку. Цикл при этом жив.
    bool ReceiveOne();

    int port_ = 0;
    std::atomic<int> bound_port_{0};
    std::atomic<bool> stop_{false};
    IngressQueue queue_;
    std::function<void(const std::string&, std::chrono::steady_clock::time_point)> on_schema_;
    std::thread thread_;
    std::mutex send_mu_;
    // Непрозрачный дескриптор, чтобы заголовок не тянул winsock.
    std::uintptr_t sock_ = static_cast<std::uintptr_t>(-1);
};

}  // namespace ruatc
