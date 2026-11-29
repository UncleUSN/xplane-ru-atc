#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#endif

#include "udp_server.h"

#include "protocol_limits.h"
#include "protocol_parse.h"

#include <cerrno>
#include <cstdint>
#include <cstring>
#include <vector>

#if !defined(_WIN32)
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

namespace ruatc {
namespace {

#if defined(_WIN32)
using Socket = SOCKET;
constexpr Socket kInvalid = INVALID_SOCKET;

int LastNetError() {
    return WSAGetLastError();
}

void Close(Socket sock) {
    closesocket(sock);
}

bool Startup() {
    static bool ready = false;
    if (ready) {
        return true;
    }
    WSADATA data;
    if (WSAStartup(MAKEWORD(2, 2), &data) != 0) {
        return false;
    }
    ready = true;
    return true;
}
#else
using Socket = int;
constexpr Socket kInvalid = -1;

int LastNetError() {
    return errno;
}

void Close(Socket sock) {
    ::close(sock);
}

bool Startup() {
    return true;
}
#endif

Socket AsSocket(std::uintptr_t sock) {
    return static_cast<Socket>(sock);
}

std::uintptr_t FromSocket(Socket sock) {
    return static_cast<std::uintptr_t>(sock);
}

}  // namespace

UdpServer::UdpServer(int port) : port_(port) {}

UdpServer::~UdpServer() {
    Stop();
}

void UdpServer::Start(
    std::function<void(const std::string&, std::chrono::steady_clock::time_point)> on_schema) {
    Stop();
    stop_ = false;
    on_schema_ = std::move(on_schema);
    thread_ = std::thread([this] { Run(); });
}

void UdpServer::Stop() {
    stop_ = true;
    {
        std::lock_guard<std::mutex> lock(send_mu_);
        if (sock_ != FromSocket(kInvalid)) {
#if defined(_WIN32)
            shutdown(AsSocket(sock_), SD_BOTH);
#else
            shutdown(AsSocket(sock_), SHUT_RDWR);
#endif
        }
    }
    if (thread_.joinable()) {
        thread_.join();
    }
    CloseSocket();
    bound_port_ = 0;
}

bool UdpServer::Send(const Peer& peer, const std::string& bytes) {
    if (bytes.empty() || peer.port == 0) {
        return false;
    }
    std::lock_guard<std::mutex> lock(send_mu_);
    if (sock_ == FromSocket(kInvalid)) {
        return false;
    }
    sockaddr_in to{};
    to.sin_family = AF_INET;
    to.sin_addr.s_addr = peer.addr_be;
    to.sin_port = htons(peer.port);
#if defined(_WIN32)
    const int sent = sendto(AsSocket(sock_), bytes.data(), static_cast<int>(bytes.size()), 0,
                            reinterpret_cast<sockaddr*>(&to), sizeof(to));
    return sent == static_cast<int>(bytes.size());
#else
    const ssize_t sent = sendto(AsSocket(sock_), bytes.data(), bytes.size(), 0,
                                reinterpret_cast<sockaddr*>(&to), sizeof(to));
    return sent == static_cast<ssize_t>(bytes.size());
#endif
}

void UdpServer::CloseSocket() {
    std::lock_guard<std::mutex> lock(send_mu_);
    if (sock_ != FromSocket(kInvalid)) {
        Close(AsSocket(sock_));
        sock_ = FromSocket(kInvalid);
    }
}

bool UdpServer::EnsureBound() {
    if (sock_ != FromSocket(kInvalid)) {
        return true;
    }
    if (!Startup()) {
        queue_.PushLog("сокет: WSAStartup не удался");
        return false;
    }
    const Socket opened = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (opened == kInvalid) {
        queue_.PushLog("сокет не открыт, ошибка " + std::to_string(LastNetError()));
        return false;
    }
    const int buffer = kRecvBufferBytes;
#if defined(_WIN32)
    setsockopt(opened, SOL_SOCKET, SO_RCVBUF, reinterpret_cast<const char*>(&buffer), sizeof(buffer));
    setsockopt(opened, SOL_SOCKET, SO_SNDBUF, reinterpret_cast<const char*>(&buffer), sizeof(buffer));
    // ICMP «порт закрыт» иначе приходит как WSAECONNRESET (10054) и забивает recvfrom.
    // SIO_UDP_CONNRESET = _WSAIOW(IOC_VENDOR, 12).
    DWORD connreset_bytes = 0;
    BOOL report_connreset = FALSE;
    WSAIoctl(opened, 0x9800000Cu, &report_connreset, sizeof(report_connreset), nullptr, 0,
             &connreset_bytes, nullptr, nullptr);
#else
    setsockopt(opened, SOL_SOCKET, SO_RCVBUF, &buffer, sizeof(buffer));
    setsockopt(opened, SOL_SOCKET, SO_SNDBUF, &buffer, sizeof(buffer));
#endif
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(static_cast<std::uint16_t>(port_));
    if (inet_pton(AF_INET, kHost, &addr.sin_addr) != 1) {
        Close(opened);
        queue_.PushLog("адрес 127.0.0.1 не разобран");
        return false;
    }
    if (bind(opened, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
        Close(opened);
        queue_.PushLog("bind 127.0.0.1:" + std::to_string(port_) +
                       " не удался, ошибка " + std::to_string(LastNetError()) +
                       ", повтор через секунду");
        return false;
    }
    sockaddr_in bound{};
#if defined(_WIN32)
    int bound_len = sizeof(bound);
#else
    socklen_t bound_len = sizeof(bound);
#endif
    if (getsockname(opened, reinterpret_cast<sockaddr*>(&bound), &bound_len) == 0) {
        bound_port_ = ntohs(bound.sin_port);
    } else {
        bound_port_ = port_;
    }
    {
        std::lock_guard<std::mutex> lock(send_mu_);
        sock_ = FromSocket(opened);
    }
    queue_.PushLog("слушаю 127.0.0.1:" + std::to_string(bound_port_.load()));
    return true;
}

bool UdpServer::ReceiveOne() {
    std::vector<std::uint8_t> buffer(static_cast<std::size_t>(kRecvBufferBytes));
    sockaddr_in from{};
#if defined(_WIN32)
    int from_len = sizeof(from);
    const int got = recvfrom(AsSocket(sock_), reinterpret_cast<char*>(buffer.data()),
                             static_cast<int>(buffer.size()), 0, reinterpret_cast<sockaddr*>(&from),
                             &from_len);
    if (got == SOCKET_ERROR) {
        const int error = WSAGetLastError();
        // WSAEMSGSIZE: ядро обрезало кадр, ниже он уйдёт как too_large.
        // WSAECONNRESET (10054) — ICMP на sendto. Сокет не закрываем.
        if (error != WSAEMSGSIZE) {
            if (error == WSAENOTSOCK || error == WSAEBADF) {
                CloseSocket();
            }
            return false;
        }
    }
    const std::size_t size =
        got == SOCKET_ERROR ? buffer.size() : static_cast<std::size_t>(got);
#else
    socklen_t from_len = sizeof(from);
    const ssize_t got = recvfrom(AsSocket(sock_), buffer.data(), buffer.size(), 0,
                                 reinterpret_cast<sockaddr*>(&from), &from_len);
    if (got < 0) {
        // ECONNREFUSED — ICMP на наш sendto. Следующий кадр всё равно надо читать.
        if (errno == EBADF || errno == ENOTSOCK) {
            CloseSocket();
        }
        return false;
    }
    const std::size_t size = static_cast<std::size_t>(got);
#endif
    Peer peer;
    peer.addr_be = from.sin_addr.s_addr;
    peer.port = ntohs(from.sin_port);
    const auto received = std::chrono::steady_clock::now();
    ParseOutcome parsed = ParseDatagram(buffer.data(), size);
    if (parsed.ok) {
        if (on_schema_) {
            on_schema_(parsed.datagram.session, received);
        }
        QueuedDatagram item;
        item.datagram = std::move(parsed.datagram);
        item.received = received;
        item.peer = peer;
        std::optional<QueuedDatagram> dropped = queue_.PushDatagram(std::move(item));
        if (dropped) {
            QueuedFault fault;
            fault.outcome.code = "internal";
            fault.outcome.detail = "очередь";
            fault.outcome.session_ok = true;
            fault.outcome.session = dropped->datagram.session;
            fault.outcome.seq_ok = true;
            fault.outcome.seq = dropped->datagram.seq;
            fault.received = dropped->received;
            fault.peer = dropped->peer;
            queue_.PushFault(std::move(fault));
        }
        return true;
    }
    QueuedFault fault;
    fault.outcome = std::move(parsed);
    fault.received = received;
    fault.peer = peer;
    queue_.PushFault(std::move(fault));
    return true;
}

void UdpServer::Run() {
    while (!stop_) {
        try {
            if (!EnsureBound()) {
                for (int i = 0; i < 10 && !stop_; ++i) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(100));
                }
                continue;
            }
            fd_set read_set;
            FD_ZERO(&read_set);
            const Socket sock = AsSocket(sock_);
            if (sock == kInvalid) {
                continue;
            }
            FD_SET(sock, &read_set);
            timeval wait{};
            wait.tv_sec = 0;
            wait.tv_usec = 200000;
#if defined(_WIN32)
            const int ready = select(0, &read_set, nullptr, nullptr, &wait);
#else
            const int ready = select(static_cast<int>(sock) + 1, &read_set, nullptr, nullptr, &wait);
#endif
            if (ready > 0 && !stop_) {
                try {
                    if (!ReceiveOne()) {
                        // Ошибка сокета не должна крутить ядро: 10054 может сыпаться пачкой.
                        std::this_thread::sleep_for(std::chrono::milliseconds(20));
                    }
                } catch (const std::exception&) {
                    queue_.PushLog("кадр отброшен: исключение при разборе");
                } catch (...) {
                    queue_.PushLog("кадр отброшен: исключение при разборе");
                }
            }
        } catch (const std::exception&) {
            queue_.PushLog("поток сокета поймал исключение и продолжает");
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        } catch (...) {
            queue_.PushLog("поток сокета поймал исключение и продолжает");
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
    }
}

}  // namespace ruatc
