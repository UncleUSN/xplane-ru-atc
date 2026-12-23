#include "ini_config.h"
#include "protocol_emit.h"
#include "protocol_parse.h"
#include "protocol_queue.h"
#include "protocol_limits.h"
#include "protocol_session.h"
#include "udp_server.h"

#include <nlohmann/json.hpp>

#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <iterator>
#include <random>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#else
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

namespace {

int gFailed = 0;

void Expect(bool cond, const std::string& name) {
    if (!cond) {
        std::cerr << "FAIL " << name << "\n";
        ++gFailed;
    }
}

nlohmann::json LoadJson(const std::string& name) {
    const std::string path = std::string(RU_ATC_PROTOCOL_DIR) + "/" + name;
    std::ifstream input(path);
    if (!input) {
        throw std::runtime_error("нет файла " + path);
    }
    return nlohmann::json::parse(input);
}

std::string BytesOf(const nlohmann::json& message) {
    return message.dump(-1, ' ', false);
}

const std::string kSession = "a1b2c3d4e5f60718";
const std::string kOther = "0123456789abcdef";
const std::string kPlugin = "0f1e2d3c4b5a6978";

ruatc::Datagram Hello(std::uint32_t seq, const std::string& session = kSession) {
    ruatc::Datagram datagram;
    datagram.op = "hello";
    datagram.seq = seq;
    datagram.session = session;
    return datagram;
}

ruatc::Command SpawnCmd(const std::string& id, double lat, double lon, double alt, double heading) {
    ruatc::Command command;
    command.kind = ruatc::Command::Kind::Spawn;
    command.id = id;
    command.icao_type = "B738";
    command.callsign = "SBI213";
    command.lat = lat;
    command.lon = lon;
    command.alt_ft = alt;
    command.heading = heading;
    return command;
}

ruatc::Datagram One(const std::string& op, std::uint32_t seq, ruatc::Command command,
                    const std::string& session = kSession) {
    ruatc::Datagram datagram;
    datagram.op = op;
    datagram.seq = seq;
    datagram.session = session;
    datagram.commands.push_back(std::move(command));
    return datagram;
}

ruatc::ParseOutcome ParseText(const std::string& text) {
    return ruatc::ParseDatagram(reinterpret_cast<const std::uint8_t*>(text.data()), text.size());
}

void TestFraming() {
    const auto good = ParseText(
        "{\"v\":1,\"op\":\"hello\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\",\"app\":\"ru-atc\"}");
    Expect(good.ok, "hello parses");
    Expect(ParseText(std::string(ruatc::kMaxPacketBytes + 1, ' ')).code == "too_large", "too_large");
    std::string nul = "{\"v\":1}";
    nul.push_back('\0');
    Expect(ParseText(nul).code == "nul", "nul");
    Expect(ParseText("\xff").code == "bad_utf8", "bad_utf8");
    Expect(ParseText(" {\"v\":1}").code == "bad_json", "leading space");
    Expect(ParseText("\xef\xbb\xbf{\"v\":1}").code == "bad_json", "bom");
    Expect(ParseText("[]").code == "bad_json", "array");
    Expect(ParseText("{\"v\": NaN}").code == "bad_json", "nan");
    Expect(ParseText("{\"v\": Infinity}").code == "bad_json", "inf");
    Expect(ParseText("{\"v\":1}{\"v\":1}").code == "bad_json", "two values");
    Expect(ParseText("{\"v\":1,\"op\":\"hello\",\"seq\":1,\"session\":\"A1B2C3D4E5F60718\",\"app\":\"ru-atc\"}").code ==
               "schema",
           "uppercase session");
    auto mismatch = ParseText(
        "{\"v\":2,\"op\":\"hello\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\",\"app\":\"ru-atc\"}");
    Expect(mismatch.hello_version_mismatch && !mismatch.ok, "hello v2");
    Expect(ParseText("{\"v\":2,\"op\":\"heartbeat\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\"}").code == "version",
           "version");
    Expect(ParseText("{\"v\":1,\"op\":\"ping\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\"}").code == "unknown_op",
           "unknown op");
    auto dup = ParseText(
        "{\"v\":2,\"v\":1,\"op\":\"hello\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\",\"app\":\"ru-atc\",\"foo\":1}");
    Expect(dup.ok, "duplicate key last wins and unknown field ignored");
    std::string livery(64, 'A');
    Expect(ParseText("{\"v\":1,\"op\":\"spawn\",\"seq\":2,\"session\":\"a1b2c3d4e5f60718\",\"id\":\"sbi213\","
                     "\"icao_type\":\"B738\",\"callsign\":\"SBI213\",\"livery\":\"" +
                     livery + "\",\"lat\":55,\"lon\":37,\"alt_ft\":630,\"heading\":1}")
               .ok,
           "livery 64");
    Expect(!ParseText("{\"v\":1,\"op\":\"spawn\",\"seq\":2,\"session\":\"a1b2c3d4e5f60718\",\"id\":\"sbi213\","
                      "\"icao_type\":\"B738\",\"callsign\":\"SBI213\",\"livery\":\"" +
                      livery + "B\",\"lat\":55,\"lon\":37,\"alt_ft\":630,\"heading\":1}")
                .ok,
           "livery 65");
    auto batch = ParseText(
        "{\"v\":1,\"op\":\"batch\",\"seq\":4,\"session\":\"a1b2c3d4e5f60718\",\"msgs\":["
        "{\"op\":\"spawn\",\"id\":\"sbi213\",\"icao_type\":\"B738\",\"callsign\":\"SBI213\",\"lat\":1,\"lon\":2,"
        "\"alt_ft\":3,\"heading\":4},"
        "{\"op\":\"update\",\"lat\":1}]}");
    Expect(!batch.ok && batch.has_index && batch.index == 1, "batch second item rejects whole datagram");
    Expect(ParseText("{\"v\":1,\"op\":\"hello\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\",\"app\":\"ru-atc\","
                     "\"note\":\"{{{{{{{{{{{{\"}")
               .ok,
           "braces inside a string are not nesting");
    Expect(ParseText(std::string(40, '{')).code == "bad_json", "deep nesting is bad_json");
    Expect(ParseText(std::string(static_cast<std::size_t>(ruatc::kMaxPacketBytes), '[')).code == "bad_json",
           "max-size nesting does not crash");
    std::string too_deep(static_cast<std::size_t>(ruatc::kMaxPacketBytes) + 64, '[');
    Expect(ParseText(too_deep).code == "too_large", "deep oversize is too_large");
    const std::string parts8 =
        "{\"v\":1,\"op\":\"batch\",\"seq\":4,\"session\":\"a1b2c3d4e5f60718\",\"part\":8,\"parts\":8,\"msgs\":["
        "{\"op\":\"remove\",\"id\":\"sbi213\"}]}";
    Expect(ParseText(parts8).ok, "parts 8");
    Expect(!ParseText("{\"v\":1,\"op\":\"batch\",\"seq\":4,\"session\":\"a1b2c3d4e5f60718\",\"part\":1,\"parts\":9,"
                      "\"msgs\":[{\"op\":\"remove\",\"id\":\"sbi213\"}]}")
                .ok,
           "parts 9");
    std::mt19937 rng(7);
    for (int i = 0; i < 200; ++i) {
        const std::size_t n = static_cast<std::size_t>(rng() % 300);
        std::string blob(n, '\0');
        for (char& ch : blob) {
            ch = static_cast<char>(rng() & 0xFF);
        }
        if (i == 3 && !blob.empty()) {
            blob[blob.size() / 2] = '\0';
        }
        if (i == 4) {
            blob = "\xc0\x80";
        }
        if (i == 5) {
            blob = "{\"v\":1";
        }
        try {
            ruatc::ParseDatagram(reinterpret_cast<const std::uint8_t*>(blob.data()), blob.size());
        } catch (...) {
            Expect(false, "fuzz parser threw");
        }
    }
    Expect(ParseText("{\"v\":1,\"op\":\"hello\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\",\"app\":\"ru-atc\"}").ok,
           "parser still accepts hello after fuzz");
}

void TestExamples() {
    const auto examples = LoadJson("examples.json");
    const std::set<std::string> incoming = {"hello", "spawn", "update", "remove", "heartbeat",
                                            "bye", "status_req", "batch"};
    for (const auto& item : examples["valid"]) {
        const auto& message = item["message"];
        if (!incoming.count(message["op"].get<std::string>())) {
            continue;
        }
        const auto parsed = ParseText(BytesOf(message));
        Expect(parsed.ok, "valid " + item["name"].get<std::string>());
    }
    for (const auto& item : examples["invalid"]) {
        std::string raw;
        if (item["message"].is_array() || item["message"].is_object()) {
            raw = BytesOf(item["message"]);
        } else {
            raw = "null";
        }
        const auto parsed = ParseText(raw);
        Expect(!parsed.ok, "invalid " + item["name"].get<std::string>());
    }
}

void TestSeqCases() {
    const auto constants = LoadJson("constants.json");
    for (const auto& item : constants["seq_cases"]) {
        if (item.contains("part")) {
            continue;
        }
        ruatc::Session session(kPlugin);
        const bool has_last = !item["last"].is_null();
        const auto neu = item["new"].get<std::uint64_t>();
        const bool accept = item["accept"].get<bool>();
        if (!has_last) {
            auto result = session.Ingest(Hello(static_cast<std::uint32_t>(neu)), 0, ruatc::TcasState::Owned);
            Expect(result.send_hello_ack && session.LastSeq() == neu, "seq open");
            Expect(accept, "seq null accepts");
            continue;
        }
        const auto last = item["last"].get<std::uint64_t>();
        session.Ingest(Hello(static_cast<std::uint32_t>(last)), 0, ruatc::TcasState::Owned);
        ruatc::Datagram beat;
        beat.op = "heartbeat";
        beat.seq = static_cast<std::uint32_t>(neu);
        beat.session = kSession;
        auto result = session.Ingest(beat, 0, ruatc::TcasState::Owned);
        Expect(!result.send_error, "seq heartbeat is silent");
        if (accept) {
            Expect(session.LastSeq() == neu, "seq advanced");
        } else {
            Expect(session.LastSeq() == last, "seq kept");
        }
    }

    ruatc::Session parts(kPlugin);
    parts.Ingest(Hello(9), 0, ruatc::TcasState::Owned);
    ruatc::Datagram part1;
    part1.op = "batch";
    part1.seq = 10;
    part1.part = 1;
    part1.parts = 2;
    part1.session = kSession;
    part1.commands.push_back(SpawnCmd("a", 1, 2, 3, 4));
    Expect(!parts.Ingest(part1, 0, ruatc::TcasState::Owned).send_error, "part 1");
    Expect(parts.Aircraft().size() == 1 && parts.LastSeq() == 10, "part 1 applied");
    ruatc::Datagram part2 = part1;
    part2.part = 2;
    part2.commands[0] = SpawnCmd("b", 1, 2, 3, 4);
    part2.commands[0].id = "b";
    Expect(!parts.Ingest(part2, 0, ruatc::TcasState::Owned).send_error, "part 2");
    Expect(parts.Aircraft().size() == 2 && parts.LastSeq() == 10, "part 2 same seq");
    Expect(!parts.Ingest(part1, 0, ruatc::TcasState::Owned).send_error, "duplicate part silent");
    Expect(parts.Aircraft().size() == 2, "duplicate part not applied twice");
    ruatc::Datagram mismatch = part2;
    mismatch.parts = 3;
    auto bad = parts.Ingest(mismatch, 0, ruatc::TcasState::Owned);
    Expect(bad.send_error && bad.error.code == "schema", "parts mismatch");
    Expect(parts.LastSeq() == 10 && parts.Aircraft().size() == 2, "mismatch keeps state");
    ruatc::Datagram newer = part1;
    newer.seq = 11;
    newer.part = 1;
    newer.parts = 2;
    newer.commands[0].id = "c";
    Expect(!parts.Ingest(newer, 0, ruatc::TcasState::Owned).send_error, "newer seq");
    ruatc::Datagram late = part2;
    auto dropped = parts.Ingest(late, 0, ruatc::TcasState::Owned);
    Expect(!dropped.send_error && parts.Aircraft().size() == 3, "old part abandoned");
}

void TestHelloCases() {
    const auto constants = LoadJson("constants.json");
    for (const auto& item : constants["hello_cases"]) {
        ruatc::Session session(kPlugin);
        const bool has_session = item["has_session"].get<bool>();
        const bool same = item["same_session"].get<bool>();
        const std::string kind = item["seq_class"].get<std::string>();
        const std::string effect = item["effect"].get<std::string>();
        if (has_session) {
            session.Ingest(Hello(10), 0, ruatc::TcasState::Owned);
            auto spawned = One("spawn", 11, SpawnCmd("sbi213", 55, 37, 630, 260));
            Expect(!session.Ingest(spawned, 1, ruatc::TcasState::Owned).send_error, "hello setup spawn");
        }
        std::uint32_t seq = 12;
        if (kind == "duplicate") {
            seq = 11;
        } else if (kind == "older") {
            seq = 9;
        } else if (kind == "newer") {
            seq = 12;
        } else {
            seq = 4;
        }
        const std::string session_id = !has_session || !same ? (has_session ? kOther : kSession) : kSession;
        if (!has_session) {
            seq = 4;
        }
        const ruatc::TcasState tcas =
            effect == "open" ? ruatc::TcasState::Released : ruatc::TcasState::Owned;
        auto result = session.Ingest(Hello(seq, session_id), 2, tcas);
        Expect(result.send_hello_ack, "hello always acked " + effect);
        if (effect == "open") {
            Expect(session.HasSession() && session.Aircraft().empty() && result.acquire_tcas, "open");
        } else if (effect == "replace") {
            Expect(session.Aircraft().empty() && !result.release_tcas && !result.acquire_tcas, "replace");
            Expect(session.LastSeq() == seq, "replace resets window");
        } else if (effect == "ack_advance") {
            Expect(session.Aircraft().size() == 1 && session.LastSeq() == seq, "ack advance");
        } else if (effect == "ack_keep_last") {
            Expect(session.Aircraft().size() == 1 && session.LastSeq() == 11, "ack keep");
        } else {
            Expect(false, "unknown hello effect");
        }
    }
}

void TestApplyRules() {
    ruatc::Session session(kPlugin);
    session.Ingest(Hello(1), 0, ruatc::TcasState::Released);
    auto denied = One("spawn", 2, SpawnCmd("a", 1, 2, 3, 4));
    auto busy = session.Ingest(denied, 0, ruatc::TcasState::Pending);
    Expect(busy.send_error && busy.error.code == "tcas_busy" && session.Aircraft().empty(), "tcas busy");
    Expect(session.LastSeq() == 1, "failed spawn does not move last");

    auto again = session.Ingest(denied, 0, ruatc::TcasState::Owned);
    Expect(!again.send_error && session.Aircraft().size() == 1, "retry same seq after failure");

    ruatc::Command full = SpawnCmd("sbi213", 55.97, 37.41, 630, 263);
    full.mode_s = 1234567;
    full.on_ground = true;
    full.flaps = 0.4;
    full.lights.taxi = false;
    auto spawned = One("spawn", 3, full);
    Expect(!session.Ingest(spawned, 10, ruatc::TcasState::Owned).send_error, "spawn full");
    Expect(session.Aircraft().back().gear == 1, "gear follows on_ground when omitted");
    Expect(session.Aircraft().back().light_taxi == false, "spawn light overlay");
    Expect(session.Aircraft().back().light_beacon == true, "spawn light default");

    ruatc::Command repeat = SpawnCmd("sbi213", 55, 37, 700, 10);
    auto replaced = One("spawn", 4, repeat);
    Expect(!session.Ingest(replaced, 11, ruatc::TcasState::Owned).send_error, "respawn");
    const auto& aircraft = session.Aircraft().back();
    Expect(aircraft.mode_s == 1234567 && aircraft.mode_s_explicit, "mode_s kept");
    Expect(aircraft.flaps == 0 && aircraft.on_ground == false && aircraft.gear == 0, "respawn defaults");

    ruatc::Command other = SpawnCmd("other", 1, 2, 3, 4);
    other.mode_s = 1234567;
    auto clash = session.Ingest(One("spawn", 5, other), 12, ruatc::TcasState::Owned);
    Expect(clash.send_error && clash.error.code == "mode_s_busy", "mode_s busy");
    Expect(session.Aircraft().size() == 2 && session.LastSeq() == 4, "busy keeps previous");

    ruatc::Command pose = SpawnCmd("sbi213", 56, 38, 1000, 20);
    pose.kind = ruatc::Command::Kind::Update;
    pose.lights.nav = false;
    Expect(!session.Ingest(One("update", 5, pose), 13, ruatc::TcasState::Owned).send_error, "update");
    Expect(session.Aircraft()[1].gear == 0 && session.Aircraft()[1].light_nav == false, "update keeps gear");
    Expect(session.Aircraft()[1].light_beacon == true, "update keeps other lights");

    ruatc::Datagram batch;
    batch.op = "batch";
    batch.seq = 6;
    batch.session = kSession;
    batch.commands.push_back(SpawnCmd("good", 1, 2, 3, 4));
    ruatc::Command missing = pose;
    missing.id = "nope";
    batch.commands.push_back(missing);
    batch.commands.push_back(SpawnCmd("later", 1, 2, 3, 4));
    auto rolled = session.Ingest(batch, 14, ruatc::TcasState::Owned);
    Expect(rolled.send_error && rolled.error.code == "unknown_id" && rolled.error.index == 1, "atomic index");
    Expect(session.Aircraft().size() == 2 && session.LastSeq() == 5, "atomic rollback");

    ruatc::Command gone = SpawnCmd("nope", 1, 2, 3, 4);
    gone.kind = ruatc::Command::Kind::Remove;
    Expect(!session.Ingest(One("remove", 6, gone), 15, ruatc::TcasState::Owned).send_error, "remove unknown");

    auto wrong = One("update", 7, pose, kOther);
    auto foreign = session.Ingest(wrong, 16, ruatc::TcasState::Owned);
    Expect(foreign.send_error && foreign.error.code == "wrong_session", "wrong session");
    Expect(session.Aircraft().size() == 2 && session.HasSession() && session.LastSeq() == 6, "wrong session keeps");

    for (int i = 0; i < 61; ++i) {
        auto cmd = SpawnCmd("n" + std::to_string(i), 1, 2, 3, 4);
        cmd.mode_s = static_cast<std::uint32_t>(1000 + i);
        Expect(!session.Ingest(One("spawn", static_cast<std::uint32_t>(8 + i), cmd), 0, ruatc::TcasState::Owned)
                    .send_error,
               "fill");
    }
    Expect(session.Aircraft().size() == 63, "63 aircraft");
    auto extra = session.Ingest(One("spawn", 100, SpawnCmd("overflow", 1, 2, 3, 4)), 0, ruatc::TcasState::Owned);
    Expect(extra.send_error && extra.error.code == "too_many" && session.Aircraft().size() == 63, "64th");

    ruatc::Session fresh(kPlugin);
    fresh.Ingest(Hello(1), 0, ruatc::TcasState::Owned);
    ruatc::Datagram many;
    many.op = "batch";
    many.seq = 2;
    many.session = kSession;
    for (int i = 0; i < 64; ++i) {
        auto cmd = SpawnCmd("b" + std::to_string(i), 1, 2, 3, 4);
        cmd.mode_s = static_cast<std::uint32_t>(2000 + i);
        many.commands.push_back(cmd);
    }
    auto all = fresh.Ingest(many, 0, ruatc::TcasState::Owned);
    Expect(all.send_error && all.error.code == "too_many" && fresh.Aircraft().empty(), "batch of 64 rolls back");

    // Часть 1 уже легла. Часть 2 с ошибкой не откатывает её и сама не применяется.
    ruatc::Session split(kPlugin);
    split.Ingest(Hello(1), 0, ruatc::TcasState::Owned);
    ruatc::Datagram good_part;
    good_part.op = "batch";
    good_part.seq = 2;
    good_part.part = 1;
    good_part.parts = 2;
    good_part.session = kSession;
    good_part.commands.push_back(SpawnCmd("keep", 1, 2, 3, 4));
    Expect(!split.Ingest(good_part, 0, ruatc::TcasState::Owned).send_error, "split part 1");
    ruatc::Datagram bad_part = good_part;
    bad_part.part = 2;
    bad_part.commands.clear();
    bad_part.commands.push_back(SpawnCmd("also", 1, 2, 3, 4));
    ruatc::Command unknown = SpawnCmd("missing", 9, 9, 9, 9);
    unknown.kind = ruatc::Command::Kind::Update;
    bad_part.commands.push_back(unknown);
    auto rejected = split.Ingest(bad_part, 0, ruatc::TcasState::Owned);
    Expect(rejected.send_error && rejected.error.code == "unknown_id" && rejected.error.index == 1,
           "bad part rejected");
    Expect(split.Aircraft().size() == 1 && split.Aircraft()[0].id == "keep", "earlier part stays");
    Expect(split.LastSeq() == 2, "failed part does not move last");
    ruatc::Datagram retry = bad_part;
    retry.commands.pop_back();
    Expect(!split.Ingest(retry, 0, ruatc::TcasState::Owned).send_error, "part retry");
    Expect(split.Aircraft().size() == 2, "retried part applied");
}

void TestTimeoutAndPose() {
    ruatc::Session session(kPlugin);
    const auto t0 = std::chrono::steady_clock::now();
    Expect(!session.PollTimeout(t0 + std::chrono::seconds(10)), "no session no timeout");
    session.NoteSchemaRx(kSession, t0);
    session.Ingest(Hello(1), 10, ruatc::TcasState::Owned);
    auto spawned = One("spawn", 2, SpawnCmd("sbi213", 10, 20, 100, 350));
    spawned.commands[0].t_s = 10;
    session.NoteSchemaRx(kSession, t0);
    Expect(!session.Ingest(spawned, 10, ruatc::TcasState::Owned).send_error, "pose spawn");
    Expect(!session.PollTimeout(t0 + std::chrono::milliseconds(2999)), "2.999s keeps");
    Expect(session.HasSession(), "still up");
    Expect(session.PollTimeout(t0 + std::chrono::milliseconds(3000)), "3s timeout");
    Expect(!session.HasSession() && session.Aircraft().empty() && session.TerminalLink() == "timeout",
           "timeout clears");

    ruatc::Session live(kPlugin);
    live.NoteSchemaRx(kSession, t0);
    live.Ingest(Hello(1), 0, ruatc::TcasState::Owned);
    ruatc::Command from = SpawnCmd("sbi213", 55, 170, 0, 350);
    from.pitch = 0;
    from.roll = -170;
    from.t_s = 10;
    Expect(!live.Ingest(One("spawn", 2, from), 10, ruatc::TcasState::Owned).send_error, "arc spawn");
    ruatc::Command to = from;
    to.kind = ruatc::Command::Kind::Update;
    to.lat = 57;
    to.lon = -170;
    to.alt_ft = 1000;
    to.heading = 10;
    to.pitch = 10;
    to.roll = 170;
    to.t_s = 12;
    live.NoteSchemaRx(kSession, t0 + std::chrono::milliseconds(100));
    Expect(!live.Ingest(One("update", 3, to), 12, ruatc::TcasState::Owned).send_error, "arc update");
    ruatc::RenderPose pose;
    Expect(live.SamplePose("sbi213", 11, false, pose), "sample");
    Expect(std::abs(pose.lat - 56) < 1e-6, "lat lerp");
    Expect(std::abs(pose.alt_ft - 500) < 1e-6, "alt lerp");
    Expect(std::abs(pose.pitch - 5) < 1e-6, "pitch lerp");
    Expect(std::abs(pose.heading - 0) < 1e-4, "heading short arc");
    Expect(std::abs(std::abs(pose.lon) - 180) < 1e-3, "lon short arc");
    Expect(std::abs(std::abs(pose.roll) - 180) < 1e-3, "roll short arc");
    Expect(live.SamplePose("sbi213", 11, true, pose) && std::abs(pose.heading - 0) < 1e-4, "pause holds");
    Expect(live.SamplePose("sbi213", 13, false, pose) && std::abs(pose.heading - 10) < 1e-4, "hold after");
    Expect(std::abs(pose.lat - 57) < 1e-6, "hold last lat");
    Expect(!live.PollTimeout(t0 + std::chrono::milliseconds(200)), "fresh stamp ignores sim jump");

    ruatc::Session wrap(kPlugin);
    wrap.NoteSchemaRx(kSession, t0);
    wrap.Ingest(Hello(1), 0, ruatc::TcasState::Owned);
    ruatc::Command west = SpawnCmd("sbi213", 10, 179, 100, 359);
    west.roll = -170;
    west.on_ground = false;
    west.t_s = 0;
    Expect(!wrap.Ingest(One("spawn", 2, west), 0, ruatc::TcasState::Owned).send_error, "wrap spawn");
    ruatc::Command east = west;
    east.kind = ruatc::Command::Kind::Update;
    east.lat = 12;
    east.lon = -179;
    east.heading = 1;
    east.roll = 170;
    east.on_ground = true;
    east.t_s = 2;
    Expect(!wrap.Ingest(One("update", 3, east), 2, ruatc::TcasState::Owned).send_error, "wrap update");
    Expect(wrap.SamplePose("sbi213", 1, false, pose), "wrap sample");
    Expect(std::abs(pose.heading) < 1e-3 || std::abs(pose.heading - 360) < 1e-3, "heading 359 to 1");
    Expect(std::abs(std::abs(pose.lon) - 180) < 1e-2, "lon 179 to -179 short arc");
    Expect(std::abs(pose.lat - 11) < 1e-6, "lat stays linear");
    Expect(pose.on_ground, "on_ground jumps while the pose interpolates");
    const double frozen_heading = pose.heading;
    ruatc::Command later = east;
    later.lat = 40;
    later.heading = 90;
    later.t_s = 1;
    Expect(!wrap.Ingest(One("update", 4, later), 1, ruatc::TcasState::Owned).send_error, "same tick update");
    Expect(wrap.SamplePose("sbi213", 1, true, pose) && std::abs(pose.heading - frozen_heading) < 1e-4,
           "pause does not step onto the new pose");
    Expect(wrap.SamplePose("sbi213", 1, false, pose) && std::abs(pose.lat - 40) < 1e-4,
           "same sim tick shows the new pose");

    auto bye = Hello(4);
    bye.op = "bye";
    auto end = live.Ingest(bye, 20, ruatc::TcasState::Owned);
    Expect(end.release_tcas && end.send_status && !live.HasSession() && live.TerminalLink() == "idle", "bye");
    Expect(live.Aircraft().empty(), "bye removes");
    auto again = live.Ingest(Hello(1), 21, ruatc::TcasState::Released);
    Expect(again.send_hello_ack && again.acquire_tcas && live.LastSeq() == 1, "hello after bye reopens");
}

void TestLimits() {
    ruatc::Session session(kPlugin);
    const auto t0 = std::chrono::steady_clock::now();
    int emitted = 0;
    for (int i = 0; i < 10; ++i) {
        if (session.AdmitLog(t0, "e" + std::to_string(i)).emit) {
            ++emitted;
        }
    }
    Expect(emitted == ruatc::kLogLinesPerSec, "log cap");
    Expect(!session.AdmitLog(t0, "e0").emit, "same error within a second");
    auto later = session.AdmitLog(t0 + std::chrono::milliseconds(1100), "e0");
    Expect(later.emit && later.suppressed >= 1, "same error after a second");
    int errors = 0;
    for (int i = 0; i < 6; ++i) {
        if (session.AdmitErrorDatagram(t0)) {
            ++errors;
        }
    }
    Expect(errors == ruatc::kErrorDatagramsPerSec, "error datagram cap");

    ruatc::IngressQueue queue;
    for (int i = 1; i <= 300; ++i) {
        ruatc::QueuedDatagram item;
        item.datagram = One("update", static_cast<std::uint32_t>(i), SpawnCmd("sbi213", i, 2, 3, 4));
        item.datagram.commands[0].kind = ruatc::Command::Kind::Update;
        Expect(!queue.PushDatagram(std::move(item)), "update fits");
    }
    Expect(queue.DatagramCount() == 1, "updates coalesced");
    auto drained = queue.DrainDatagrams();
    Expect(drained.size() == 1 && drained[0].datagram.seq == 300, "latest update kept");

    ruatc::QueuedDatagram left;
    left.datagram = One("update", 1, SpawnCmd("a", 1, 2, 3, 4));
    left.datagram.commands[0].kind = ruatc::Command::Kind::Update;
    ruatc::QueuedDatagram mid;
    mid.datagram = One("spawn", 2, SpawnCmd("a", 1, 2, 3, 4));
    ruatc::QueuedDatagram right;
    right.datagram = One("update", 3, SpawnCmd("a", 9, 2, 3, 4));
    right.datagram.commands[0].kind = ruatc::Command::Kind::Update;
    queue.PushDatagram(std::move(left));
    queue.PushDatagram(std::move(mid));
    queue.PushDatagram(std::move(right));
    Expect(queue.DatagramCount() == 3, "spawn breaks coalesce");

    ruatc::IngressQueue full;
    for (int i = 1; i <= ruatc::kQueueLimit; ++i) {
        ruatc::QueuedDatagram hello;
        hello.datagram = Hello(static_cast<std::uint32_t>(i));
        Expect(!full.PushDatagram(std::move(hello)), "hello queued");
    }
    ruatc::QueuedDatagram overflow;
    overflow.datagram = Hello(1);
    auto dropped = full.PushDatagram(std::move(overflow));
    Expect(dropped.has_value() && full.DatagramCount() == static_cast<std::size_t>(ruatc::kQueueLimit),
           "non-droppable over limit");
}

void TestStockAtcField() {
    auto mute = ParseText(
        R"({"v":1,"op":"hello","seq":1,"session":"a1b2c3d4e5f60718","app":"ru-atc","stock_atc":"mute"})");
    Expect(mute.ok && mute.datagram.has_stock_atc && mute.datagram.mute_stock_atc, "stock mute");
    auto leave = ParseText(
        R"({"v":1,"op":"heartbeat","seq":2,"session":"a1b2c3d4e5f60718","stock_atc":"leave"})");
    Expect(leave.ok && leave.datagram.has_stock_atc && !leave.datagram.mute_stock_atc, "stock leave");
    auto absent = ParseText(
        R"({"v":1,"op":"hello","seq":3,"session":"a1b2c3d4e5f60718","app":"ru-atc"})");
    Expect(absent.ok && !absent.datagram.has_stock_atc, "stock absent");
    auto bad = ParseText(
        R"({"v":1,"op":"hello","seq":4,"session":"a1b2c3d4e5f60718","app":"ru-atc","stock_atc":"no"})");
    Expect(!bad.ok && bad.code == "schema" && bad.detail == "stock_atc", "stock bad");
}

void TestEmitAndPort() {
    const auto ack = nlohmann::json::parse(ruatc::EmitHelloAck(kSession, kPlugin, 2, false));
    Expect(ack["op"] == "hello_ack" && ack["v"] == 1 && ack["v_ok"] == false, "hello_ack");
    Expect(ack["plugin_version"] == ruatc::kPluginVersion && ack["supported"][0] == 1, "version in ack");
    {
        std::ifstream version_file(RU_ATC_INIT_PY, std::ios::binary);
        Expect(static_cast<bool>(version_file), "ru_atc/__init__.py");
        const std::string version_text((std::istreambuf_iterator<char>(version_file)),
                                        std::istreambuf_iterator<char>());
        const std::string marker = "__version__ = \"";
        const auto at = version_text.find(marker);
        Expect(at != std::string::npos, "__version__ assignment");
        std::string program;
        if (at != std::string::npos) {
            const auto begin = at + marker.size();
            const auto end = version_text.find('"', begin);
            if (end != std::string::npos) {
                program = version_text.substr(begin, end - begin);
            }
        }
        Expect(!program.empty() && program == ruatc::kPluginVersion, "plugin_version is ru_atc __version__");
    }
    Expect(ack["plugin"] == "ru-atc-traffic", "plugin name");

    ruatc::StatusView view;
    view.session = kSession;
    view.plugin_session = kPlugin;
    view.seq = 3;
    view.link = "timeout";
    view.tcas = ruatc::TcasState::Owned;
    view.aircraft_ids = {"sbi213"};
    view.csl_packages = 2;
    view.sim_time_s = 4;
    const auto status = nlohmann::json::parse(ruatc::EmitStatus(view));
    Expect(status["link"] == "timeout" && status["aircraft"] == 0 && status["tcas"] == "released",
           "timeout status");
    Expect(status["aircraft_ids"].empty(), "timeout ids");

    view.link = "up";
    view.tcas = ruatc::TcasState::Busy;
    view.tcas_owner.clear();
    view.csl_packages = 0;
    view.aircraft_ids = {"sbi213"};
    const auto busy = nlohmann::json::parse(ruatc::EmitStatus(view));
    Expect(busy["tcas_owner"] == "unknown" && busy["csl"] == "none" && busy["csl_packages"] == 0, "busy owner");
    Expect(busy["csl_names"].empty(), "none clears names");

    view.csl_packages = 2;
    view.csl_names = {"BB_Airbus", "BB_Boeing"};
    view.tcas = ruatc::TcasState::Owned;
    view.tcas_owner.clear();
    const auto named = nlohmann::json::parse(ruatc::EmitStatus(view));
    Expect(named["csl"] == "ok" && named["csl_packages"] == 2, "named packages");
    Expect(named["csl_names"].size() == 2 && named["csl_names"][0] == "BB_Airbus" &&
               named["csl_names"][1] == "BB_Boeing",
           "csl names");
    std::string long_name(80, 'B');
    view.csl_names = {long_name, ""};
    view.csl_packages = 1;
    const auto clipped = nlohmann::json::parse(ruatc::EmitStatus(view));
    Expect(clipped["csl_names"].size() == 1 && clipped["csl_names"][0].get<std::string>().size() == 64,
           "csl name clipped");

    auto port = ruatc::ListenPortFromText("# comment\nlisten_port=16420\n");
    Expect(port.port == 16420 && !port.used_default, "cfg port");
    auto missing = ruatc::ListenPortFromText("\n");
    Expect(missing.used_default && missing.port == 16420, "cfg default");
    auto bad = ruatc::ListenPortFromText("listen_port=70000\n");
    Expect(bad.used_default && !bad.reason.empty(), "cfg range");
    auto last = ruatc::ListenPortFromText("listen_port=1\nlisten_port=9\n");
    Expect(last.port == 9, "cfg last key");
}

void TestUdp() {
    ruatc::UdpServer server(0);
    ruatc::Session session(kPlugin);
    server.Start([&](const std::string& id, std::chrono::steady_clock::time_point stamp) {
        session.NoteSchemaRx(id, stamp);
    });
    int port = 0;
    for (int i = 0; i < 50 && port == 0; ++i) {
        port = server.BoundPort();
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    Expect(port != 0, "udp bound");
    if (port == 0) {
        server.Stop();
        return;
    }
#if defined(_WIN32)
    WSADATA data;
    WSAStartup(MAKEWORD(2, 2), &data);
    SOCKET sock = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
#else
    int sock = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
#endif
    sockaddr_in to{};
    to.sin_family = AF_INET;
    to.sin_port = htons(static_cast<std::uint16_t>(port));
    inet_pton(AF_INET, "127.0.0.1", &to.sin_addr);
    const std::string hello =
        "{\"v\":1,\"op\":\"hello\",\"seq\":1,\"session\":\"a1b2c3d4e5f60718\",\"app\":\"ru-atc\"}";
    sendto(sock, hello.data(),
#if defined(_WIN32)
           static_cast<int>(hello.size()),
#else
           hello.size(),
#endif
           0, reinterpret_cast<sockaddr*>(&to), sizeof(to));
    const std::string junk = "\xff\xfe";
    sendto(sock, junk.data(),
#if defined(_WIN32)
           static_cast<int>(junk.size()),
#else
           junk.size(),
#endif
           0, reinterpret_cast<sockaddr*>(&to), sizeof(to));
    bool saw_hello = false;
    bool saw_utf8 = false;
    for (int i = 0; i < 50 && !(saw_hello && saw_utf8); ++i) {
        for (const auto& item : server.Queue().DrainDatagrams()) {
            if (item.datagram.op == "hello" && item.datagram.session == kSession) {
                saw_hello = true;
            }
        }
        for (const auto& fault : server.Queue().DrainFaults()) {
            if (fault.outcome.code == "bad_utf8") {
                saw_utf8 = true;
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    Expect(saw_hello, "udp hello");
    Expect(saw_utf8, "udp garbage");
    std::mt19937 rng(1);
    for (int i = 0; i < 30; ++i) {
        std::string blob(static_cast<std::size_t>(rng() % 80), '\0');
        for (char& ch : blob) {
            ch = static_cast<char>(rng() & 0xFF);
        }
        try {
            ruatc::ParseDatagram(reinterpret_cast<const std::uint8_t*>(blob.data()), blob.size());
        } catch (...) {
            Expect(false, "parser threw");
        }
    }
    ruatc::Peer nowhere;
    inet_pton(AF_INET, "127.0.0.1", &nowhere.addr_be);
    nowhere.port = 1;
    server.Send(nowhere, "x");
    std::this_thread::sleep_for(std::chrono::milliseconds(50));
    const std::string again =
        "{\"v\":1,\"op\":\"heartbeat\",\"seq\":2,\"session\":\"a1b2c3d4e5f60718\"}";
    sendto(sock, again.data(),
#if defined(_WIN32)
           static_cast<int>(again.size()),
#else
           again.size(),
#endif
           0, reinterpret_cast<sockaddr*>(&to), sizeof(to));
    bool saw_beat = false;
    for (int i = 0; i < 50 && !saw_beat; ++i) {
        for (const auto& item : server.Queue().DrainDatagrams()) {
            if (item.datagram.op == "heartbeat") {
                saw_beat = true;
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    Expect(saw_beat, "recv error does not stop the socket thread");

#if defined(_WIN32)
    closesocket(sock);
#else
    ::close(sock);
#endif
    server.Stop();
    server.Start([&](const std::string& id, std::chrono::steady_clock::time_point stamp) {
        session.NoteSchemaRx(id, stamp);
    });
    port = 0;
    for (int i = 0; i < 50 && port == 0; ++i) {
        port = server.BoundPort();
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    Expect(port != 0, "udp rebind after stop");
    server.Stop();
}

void TestGroundSpawnStays() {
    ruatc::Session session(kPlugin);
    const auto t0 = std::chrono::steady_clock::now();
    session.NoteSchemaRx(kSession, t0);
    session.Ingest(Hello(1), 100, ruatc::TcasState::Owned);
    ruatc::Command spawn = SpawnCmd("sbi213", 55.96479444444445, 37.397525, 628, 263);
    spawn.on_ground = true;
    spawn.gear = 1;
    spawn.gs_kt = 180;
    spawn.vs_fpm = 24000;
    spawn.t_s = 100;
    Expect(!session.Ingest(One("spawn", 2, spawn), 100, ruatc::TcasState::Owned).send_error,
           "ground spawn");
    ruatc::RenderPose pose;
    Expect(session.SamplePose("sbi213", 100, false, pose), "sample spawn");
    Expect(std::abs(pose.lat - 55.96479444444445) < 1e-9, "spawn lat");
    Expect(std::abs(pose.lon - 37.397525) < 1e-9, "spawn lon");
    Expect(std::abs(pose.alt_ft - 628) < 1e-9, "spawn alt");
    Expect(std::abs(pose.heading - 263) < 1e-9, "spawn heading");
    Expect(pose.on_ground, "spawn on ground");
    Expect(session.SamplePose("sbi213", 102, false, pose), "hold past 0.5s");
    Expect(std::abs(pose.lat - 55.96479444444445) < 1e-9 && std::abs(pose.lon - 37.397525) < 1e-9,
           "hold keeps the point");
    Expect(std::abs(pose.alt_ft - 628) < 1e-9, "hold does not climb");
    Expect(pose.on_ground, "hold stays on ground");

    ruatc::Command update = spawn;
    update.kind = ruatc::Command::Kind::Update;
    update.lat = 55.966;
    update.lon = 37.390;
    update.alt_ft = 800;
    update.heading = 270;
    update.on_ground = false;
    update.t_s = 103;
    Expect(!session.Ingest(One("update", 3, update), 103, ruatc::TcasState::Owned).send_error,
           "move all axes");
    Expect(session.SamplePose("sbi213", 103, false, pose), "sample update");
    Expect(std::abs(pose.lat - 55.966) < 1e-9, "update lat");
    Expect(std::abs(pose.lon - 37.390) < 1e-9, "update lon");
    Expect(std::abs(pose.alt_ft - 800) < 1e-9, "update alt");
    Expect(!pose.on_ground, "update leaves the ground");
}

void TestSpeedsDoNotClimb() {
    // 24 000 фут/мин — это 400 фут/с, как в старом скрипте. Позу везут только
    // координаты. Шаг +25 футов за 1 с — это 1500 фут/мин, и высота делится тем
    // же alpha, что широта. Футы в метры здесь не переводятся: SetLocation
    // принимает футы и переводит их уже XPMP2.
    ruatc::Session session(kPlugin);
    const auto t0 = std::chrono::steady_clock::now();
    session.NoteSchemaRx(kSession, t0);
    session.Ingest(Hello(1), 0, ruatc::TcasState::Owned);
    const double lat = 55.96479444444445;
    const double lon = 37.397525;
    ruatc::Command spawn = SpawnCmd("sbi213", lat, lon, 628, 263);
    spawn.on_ground = true;
    spawn.gear = 1;
    spawn.gs_kt = 180;
    spawn.vs_fpm = 24000;
    spawn.t_s = 1000;
    Expect(!session.Ingest(One("spawn", 2, spawn), 1000, ruatc::TcasState::Owned).send_error,
           "spawn feet");
    ruatc::RenderPose pose;
    Expect(session.SamplePose("sbi213", 1000, false, pose), "sample spawn");
    Expect(std::abs(pose.alt_ft - 628) < 1e-9, "altitude stays in feet");
    Expect(std::abs(pose.alt_ft - 628 * 0.3048) > 1, "altitude is not stored as meters");
    Expect(session.SamplePose("sbi213", 1002, false, pose), "hold with rocket vs");
    Expect(std::abs(pose.alt_ft - 628) < 1e-6, "vs does not climb");
    Expect(std::abs(pose.lat - lat) < 1e-12 && std::abs(pose.lon - lon) < 1e-12, "gs does not move");
    Expect(pose.on_ground, "still on ground");

    ruatc::Command speeds;
    speeds.kind = ruatc::Command::Kind::Update;
    speeds.id = "sbi213";
    speeds.gs_kt = 180;
    speeds.vs_fpm = 24000;
    speeds.t_s = 1004;
    Expect(!session.Ingest(One("update", 3, speeds), 1004, ruatc::TcasState::Owned).send_error,
           "speed only");
    Expect(session.SamplePose("sbi213", 1002, false, pose), "between speed stamps");
    Expect(std::abs(pose.alt_ft - 628) < 1e-6 && std::abs(pose.lat - lat) < 1e-12,
           "lerp of a still pose stays");

    ruatc::Command move = SpawnCmd("sbi213", lat + 0.01, lon + 0.01, 653, 270);
    move.kind = ruatc::Command::Kind::Update;
    move.on_ground = false;
    move.gs_kt = 180;
    move.vs_fpm = 24000;
    move.t_s = 1005;
    Expect(!session.Ingest(One("update", 4, move), 1005, ruatc::TcasState::Owned).send_error,
           "formed step");
    Expect(session.SamplePose("sbi213", 1004.5, false, pose), "shared alpha");
    Expect(std::abs(pose.alt_ft - 640.5) < 1e-6, "25 ft in 1 s is halved");
    Expect(std::abs(pose.lat - (lat + 0.005)) < 1e-9, "latitude uses the same alpha");
    Expect(std::abs(pose.lon - (lon + 0.005)) < 1e-9, "longitude uses the same alpha");
    Expect(session.SamplePose("sbi213", 1006, false, pose), "hold after the step");
    Expect(std::abs(pose.alt_ft - 653) < 1e-6, "hold adds no extra vs");
    Expect(std::abs(pose.lat - (lat + 0.01)) < 1e-12, "hold adds no extra gs");
    Expect(!pose.on_ground, "airborne flag follows the update");
}

void TestSurfaceSlew() {
    ruatc::Session session(kPlugin);
    const auto t0 = std::chrono::steady_clock::now();
    session.NoteSchemaRx(kSession, t0);
    session.Ingest(Hello(1), 100, ruatc::TcasState::Owned);
    ruatc::Command spawn = SpawnCmd("sbi213", 55.97, 37.41, 630, 263);
    spawn.on_ground = true;
    spawn.gear = 1;
    spawn.flaps = 0.4;
    spawn.spoilers = 0;
    spawn.reverse = 0;
    spawn.t_s = 100;
    Expect(!session.Ingest(One("spawn", 2, spawn), 100, ruatc::TcasState::Owned).send_error,
           "surface spawn");
    ruatc::RenderPose pose;
    Expect(session.SamplePose("sbi213", 100, false, pose), "sample spawn surfaces");
    Expect(std::abs(pose.gear - 1) < 1e-9, "spawn snaps gear");
    Expect(std::abs(pose.flaps - 0.4) < 1e-9, "spawn snaps flaps");

    ruatc::Command update = spawn;
    update.kind = ruatc::Command::Kind::Update;
    update.gear = 0;
    update.flaps = 0;
    update.spoilers = 1;
    update.reverse = 1;
    update.lights.strobe = true;
    update.lights.landing = true;
    update.t_s = 101;
    Expect(!session.Ingest(One("update", 3, update), 101, ruatc::TcasState::Owned).send_error,
           "surface update");
    Expect(session.Aircraft().back().gear == 0, "commanded gear is the target");
    Expect(session.SamplePose("sbi213", 101, false, pose), "sample one second");
    Expect(std::abs(pose.gear - (1.0 - ruatc::kGearRate)) < 1e-9, "gear slews, does not jump");
    Expect(std::abs(pose.flaps - (0.4 - ruatc::kFlapRate)) < 1e-9, "flaps slew");
    Expect(std::abs(pose.spoilers - ruatc::kSpoilerRate) < 1e-9, "spoilers slew");
    Expect(std::abs(pose.reverse - ruatc::kReverseRate) < 1e-9, "reverse slews");
    Expect(pose.light_strobe && pose.light_landing, "lights jump to the target");

    const double held_gear = pose.gear;
    Expect(session.SamplePose("sbi213", 101, true, pose), "pause sample");
    Expect(std::abs(pose.gear - held_gear) < 1e-9, "pause holds surfaces");
    Expect(session.SamplePose("sbi213", 102, true, pose), "pause later");
    Expect(std::abs(pose.gear - held_gear) < 1e-9, "pause does not keep slewing");

    Expect(session.SamplePose("sbi213", 110, false, pose), "catch up");
    Expect(std::abs(pose.gear - 0) < 1e-9, "gear reaches the target");
    Expect(std::abs(pose.flaps - 0) < 1e-9, "flaps reach the target");
    Expect(std::abs(pose.spoilers - 1) < 1e-9, "spoilers reach the target");
    Expect(std::abs(pose.reverse - 1) < 1e-9, "reverse reaches the target");

    ruatc::Command again = spawn;
    again.gear = 1;
    again.flaps = 0.4;
    Expect(!session.Ingest(One("spawn", 4, again), 111, ruatc::TcasState::Owned).send_error,
           "respawn snaps");
    Expect(session.SamplePose("sbi213", 111, false, pose), "sample respawn");
    Expect(std::abs(pose.gear - 1) < 1e-9 && std::abs(pose.flaps - 0.4) < 1e-9,
           "respawn does not slew from the old pose");
}

void TestSurfaceSlewEdges() {
    const auto constants = LoadJson("constants.json");
    Expect(std::abs(constants["gear_rate"].get<double>() - ruatc::kGearRate) < 1e-12, "gear_rate matches");
    Expect(std::abs(constants["flap_rate"].get<double>() - ruatc::kFlapRate) < 1e-12, "flap_rate matches");
    Expect(std::abs(constants["slat_rate"].get<double>() - ruatc::kSlatRate) < 1e-12, "slat_rate matches");
    Expect(std::abs(constants["spoiler_rate"].get<double>() - ruatc::kSpoilerRate) < 1e-12, "spoiler_rate matches");
    Expect(std::abs(constants["speedbrake_rate"].get<double>() - ruatc::kSpeedbrakeRate) < 1e-12,
           "speedbrake_rate matches");
    Expect(std::abs(constants["thrust_rate"].get<double>() - ruatc::kThrustRate) < 1e-12, "thrust_rate matches");
    Expect(std::abs(constants["reverse_rate"].get<double>() - ruatc::kReverseRate) < 1e-12, "reverse_rate matches");
    Expect(std::abs(constants["nose_wheel_rate_deg"].get<double>() - ruatc::kNoseWheelRateDeg) < 1e-12,
           "nose_wheel_rate_deg matches");

    auto omitted = ParseText(
        "{\"v\":1,\"op\":\"spawn\",\"seq\":2,\"session\":\"a1b2c3d4e5f60718\",\"id\":\"sbi213\","
        "\"icao_type\":\"B738\",\"callsign\":\"SBI213\",\"lat\":55.97,\"lon\":37.41,\"alt_ft\":630,"
        "\"heading\":263,\"on_ground\":true}");
    Expect(omitted.ok, "spawn without surface fields parses");
    Expect(!omitted.datagram.commands.empty() && !omitted.datagram.commands[0].gear.has_value(),
           "omitted gear stays empty");

    auto high = ParseText(
        "{\"v\":1,\"op\":\"update\",\"seq\":5,\"session\":\"a1b2c3d4e5f60718\",\"id\":\"sbi213\","
        "\"lat\":55.99,\"lon\":37.45,\"alt_ft\":4000,\"heading\":265,\"gear\":1.5}");
    Expect(!high.ok && high.code == "schema" && high.detail == "gear", "gear above 1 rejected");
    auto low = ParseText(
        "{\"v\":1,\"op\":\"update\",\"seq\":5,\"session\":\"a1b2c3d4e5f60718\",\"id\":\"sbi213\","
        "\"lat\":55.99,\"lon\":37.45,\"alt_ft\":4000,\"heading\":265,\"flaps\":-0.1}");
    Expect(!low.ok && low.code == "schema" && low.detail == "flaps", "flaps below 0 rejected");
    auto reverse_bool = ParseText(
        "{\"v\":1,\"op\":\"update\",\"seq\":5,\"session\":\"a1b2c3d4e5f60718\",\"id\":\"sbi213\","
        "\"lat\":55.99,\"lon\":37.45,\"alt_ft\":4000,\"heading\":265,\"reverse\":true}");
    Expect(!reverse_bool.ok && reverse_bool.code == "schema" && reverse_bool.detail == "reverse",
           "reverse as bool rejected");

    ruatc::Session session(kPlugin);
    const auto t0 = std::chrono::steady_clock::now();
    session.NoteSchemaRx(kSession, t0);
    session.Ingest(Hello(1), 50, ruatc::TcasState::Owned);
    ruatc::Command spawn = SpawnCmd("sbi213", 55.97, 37.41, 630, 263);
    spawn.on_ground = true;
    spawn.gear = 1;
    spawn.flaps = 0.4;
    spawn.slats = 0.4;
    spawn.speedbrakes = 0;
    spawn.thrust = 0.2;
    spawn.nose_wheel_deg = 10;
    spawn.t_s = 50;
    Expect(!session.Ingest(One("spawn", 2, spawn), 50, ruatc::TcasState::Owned).send_error,
           "edge spawn");
    ruatc::RenderPose pose;
    Expect(session.SamplePose("sbi213", 50, false, pose), "sample spawn");
    Expect(std::abs(pose.gear - 1) < 1e-9 && std::abs(pose.slats - 0.4) < 1e-9, "spawn snaps slats");
    Expect(std::abs(pose.thrust - 0.2) < 1e-9 && std::abs(pose.nose_wheel_deg - 10) < 1e-9,
           "spawn snaps thrust and nose wheel");

    Expect(session.SamplePose("sbi213", 50, false, pose), "same sim_now");
    Expect(std::abs(pose.gear - 1) < 1e-9, "zero dt does not slew");

    ruatc::Command update = spawn;
    update.kind = ruatc::Command::Kind::Update;
    update.gear = 0;
    update.flaps.reset();
    update.slats = 0;
    update.speedbrakes = 1;
    update.thrust = 0.8;
    update.nose_wheel_deg = -50;
    update.t_s = 51;
    Expect(!session.Ingest(One("update", 3, update), 51, ruatc::TcasState::Owned).send_error,
           "partial surface update");
    Expect(session.Aircraft().back().flaps == 0.4, "omitted flaps keep the previous target");
    Expect(session.SamplePose("sbi213", 51, false, pose), "sample after partial update");
    Expect(std::abs(pose.gear - (1.0 - ruatc::kGearRate)) < 1e-9, "gear still slews");
    Expect(std::abs(pose.flaps - 0.4) < 1e-9, "held flaps do not jump");
    Expect(std::abs(pose.slats - (0.4 - ruatc::kSlatRate)) < 1e-9, "slats slew");
    Expect(std::abs(pose.speedbrakes - ruatc::kSpeedbrakeRate) < 1e-9, "speedbrakes slew");
    Expect(std::abs(pose.thrust - (0.2 + ruatc::kThrustRate)) < 1e-9, "thrust slews");
    Expect(std::abs(pose.nose_wheel_deg - (10.0 - ruatc::kNoseWheelRateDeg)) < 1e-9, "nose wheel slews");
    Expect(std::abs(pose.nose_wheel_deg - (-50)) > 1e-6, "nose wheel does not jump to the target");

    const double held = pose.gear;
    Expect(session.SamplePose("sbi213", 50.5, false, pose), "sim_now went backwards");
    Expect(std::abs(pose.gear - held) < 1e-9, "negative dt does not slew backward");

    ruatc::Command wild = spawn;
    wild.gear = 1.7;
    wild.flaps = -0.4;
    wild.reverse = 2.0;
    wild.nose_wheel_deg = 140;
    Expect(!session.Ingest(One("spawn", 4, wild), 60, ruatc::TcasState::Owned).send_error,
           "unparsed out-of-range spawn");
    Expect(session.SamplePose("sbi213", 60, false, pose), "sample clamped spawn");
    Expect(std::abs(pose.gear - 1) < 1e-9 && std::abs(pose.flaps - 0) < 1e-9, "spawn clamps ratios");
    Expect(std::abs(pose.reverse - 1) < 1e-9, "spawn clamps reverse");
    Expect(std::abs(pose.nose_wheel_deg - 90) < 1e-9, "spawn clamps nose wheel");
    Expect(pose.gear >= 0 && pose.gear <= 1 && pose.flaps >= 0 && pose.flaps <= 1, "shown ratios stay in range");
}

}  // namespace

int main() {
    try {
        TestFraming();
        TestExamples();
        TestSeqCases();
        TestHelloCases();
        TestApplyRules();
        TestTimeoutAndPose();
        TestGroundSpawnStays();
        TestSpeedsDoNotClimb();
        TestSurfaceSlew();
        TestSurfaceSlewEdges();
        TestLimits();
        TestStockAtcField();
        TestEmitAndPort();
        TestUdp();
    } catch (const std::exception& ex) {
        std::cerr << "FAIL exception " << ex.what() << "\n";
        return 1;
    }
    if (gFailed != 0) {
        std::cerr << gFailed << " failed\n";
        return 1;
    }
    std::cout << "ok\n";
    return 0;
}
