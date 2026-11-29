#include "protocol_queue.h"

#include "protocol_limits.h"

namespace ruatc {
namespace {

bool SameSession(const QueuedDatagram& left, const QueuedDatagram& right) {
    return left.datagram.session == right.datagram.session;
}

void MergeInto(QueuedDatagram& dest, QueuedDatagram& src) {
    std::vector<Command> merged;
    auto take = [&](std::vector<Command>& commands) {
        for (auto& command : commands) {
            bool replaced = false;
            for (auto& kept : merged) {
                if (kept.id == command.id) {
                    kept = std::move(command);
                    replaced = true;
                    break;
                }
            }
            if (!replaced) {
                merged.push_back(std::move(command));
            }
        }
    };
    take(dest.datagram.commands);
    take(src.datagram.commands);
    dest.datagram.commands = std::move(merged);
    dest.datagram.seq = src.datagram.seq;
    dest.datagram.part = 1;
    dest.datagram.parts = 1;
    dest.datagram.op = dest.datagram.commands.size() == 1 ? "update" : "batch";
    dest.received = src.received;
    dest.peer = src.peer;
}

}  // namespace

bool IsUpdateOnly(const Datagram& datagram) {
    if (datagram.parts != 1 || datagram.part != 1) {
        return false;
    }
    if (datagram.op == "update") {
        return datagram.commands.size() == 1 &&
               datagram.commands[0].kind == Command::Kind::Update;
    }
    if (datagram.op != "batch") {
        return false;
    }
    if (datagram.commands.empty()) {
        return false;
    }
    for (const auto& command : datagram.commands) {
        if (command.kind != Command::Kind::Update) {
            return false;
        }
    }
    return true;
}

std::optional<QueuedDatagram> IngressQueue::PushDatagram(QueuedDatagram item) {
    std::lock_guard<std::mutex> lock(mu_);
    datagrams_.push_back(std::move(item));
    Compact();
    DropOldestUpdates();
    if (datagrams_.size() > static_cast<std::size_t>(kQueueLimit)) {
        QueuedDatagram dropped = std::move(datagrams_.back());
        datagrams_.pop_back();
        return dropped;
    }
    return std::nullopt;
}

void IngressQueue::Compact() {
    if (datagrams_.size() < 2) {
        return;
    }
    std::deque<QueuedDatagram> out;
    for (auto& item : datagrams_) {
        if (!out.empty() && IsUpdateOnly(out.back().datagram) && IsUpdateOnly(item.datagram) &&
            SameSession(out.back(), item)) {
            MergeInto(out.back(), item);
        } else {
            out.push_back(std::move(item));
        }
    }
    datagrams_.swap(out);
}

void IngressQueue::DropOldestUpdates() {
    while (datagrams_.size() > static_cast<std::size_t>(kQueueLimit)) {
        auto it = datagrams_.begin();
        bool dropped = false;
        for (; it != datagrams_.end(); ++it) {
            if (IsUpdateOnly(it->datagram)) {
                datagrams_.erase(it);
                dropped = true;
                break;
            }
        }
        if (!dropped) {
            break;
        }
    }
}

void IngressQueue::PushFault(QueuedFault fault) {
    std::lock_guard<std::mutex> lock(mu_);
    faults_.push_back(std::move(fault));
    if (faults_.size() > 64) {
        faults_.pop_front();
    }
}

void IngressQueue::PushLog(std::string line) {
    std::lock_guard<std::mutex> lock(mu_);
    logs_.push_back(std::move(line));
    if (logs_.size() > 64) {
        logs_.pop_front();
    }
}

std::vector<QueuedDatagram> IngressQueue::DrainDatagrams() {
    std::lock_guard<std::mutex> lock(mu_);
    std::vector<QueuedDatagram> out;
    out.reserve(datagrams_.size());
    for (auto& item : datagrams_) {
        out.push_back(std::move(item));
    }
    datagrams_.clear();
    return out;
}

std::vector<QueuedFault> IngressQueue::DrainFaults() {
    std::lock_guard<std::mutex> lock(mu_);
    std::vector<QueuedFault> out;
    out.reserve(faults_.size());
    for (auto& item : faults_) {
        out.push_back(std::move(item));
    }
    faults_.clear();
    return out;
}

std::vector<std::string> IngressQueue::DrainLogs() {
    std::lock_guard<std::mutex> lock(mu_);
    std::vector<std::string> out(logs_.begin(), logs_.end());
    logs_.clear();
    return out;
}

std::size_t IngressQueue::DatagramCount() const {
    std::lock_guard<std::mutex> lock(mu_);
    return datagrams_.size();
}

}  // namespace ruatc
