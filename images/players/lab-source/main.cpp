// Lab audio source: a Sendspin client with only the source role. It dials one server and, while
// that server has the input stream open, streams a steady sine the lab's capture analysis knows.
//
// Usage: lab-source --server HOST --name NAME --frequency HZ

#include "sendspin/client.h"
#include "sendspin/config.h"
#include "sendspin/source_role.h"

#include <getopt.h>

#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <numbers>
#include <string>
#include <thread>
#include <utility>

using namespace sendspin;

namespace {

constexpr uint32_t SAMPLE_RATE = 48000;
constexpr uint8_t CHANNELS = 2;
constexpr uint8_t BIT_DEPTH = 16;
constexpr auto CHUNK = std::chrono::milliseconds(20);
constexpr uint32_t CHUNK_FRAMES = SAMPLE_RATE / 50;
// quiet, and still far above the analyzer's -60 dBFS silence floor
constexpr double LEVEL_DBFS = -20.0;
constexpr uint16_t SERVER_PORT = 8927;
// how long the client stays without a connection before it dials the server again
constexpr auto REDIAL_INTERVAL = std::chrono::seconds(5);
constexpr auto DROP_REPORT_INTERVAL = std::chrono::seconds(5);

std::atomic<bool> running{true};

void stop_running(int /*sig*/) {
    running.store(false);
}

/// @brief Writes a sine to the source role in real time while the server has the stream open
class ToneGenerator {
public:
    ToneGenerator(SourceRole& source, double frequency_hz)
        : source_(source), phase_step_(2.0 * std::numbers::pi * frequency_hz / SAMPLE_RATE) {}

    ~ToneGenerator() {
        stop();
    }

    ToneGenerator(const ToneGenerator&) = delete;
    ToneGenerator& operator=(const ToneGenerator&) = delete;

    void start() {
        thread_ = std::thread([this] { run(); });
    }

    /// @brief Stops the writer thread; write_audio() is not called after this returns
    void stop() {
        stopping_.store(true);
        if (thread_.joinable()) {
            thread_.join();
        }
    }

    void set_streaming(bool streaming) {
        streaming_.store(streaming);
    }

    /// @brief The number of refused writes since the last call
    uint32_t take_dropped_writes() {
        return dropped_writes_.exchange(0);
    }

private:
    void run() {
        const double amplitude = 32767.0 * std::pow(10.0, LEVEL_DBFS / 20.0);
        std::array<int16_t, CHUNK_FRAMES * CHANNELS> chunk{};
        auto chunk_start = std::chrono::steady_clock::now();
        while (!stopping_.load()) {
            // a late wake-up writes the chunks it missed at once, so the stream stays real time
            const auto chunk_end = chunk_start + CHUNK;
            std::this_thread::sleep_until(chunk_end);
            if (streaming_.load()) {
                for (uint32_t frame = 0; frame < CHUNK_FRAMES; ++frame) {
                    const auto sample =
                        static_cast<int16_t>(std::lround(amplitude * std::sin(phase_)));
                    chunk[frame * CHANNELS] = sample;
                    chunk[frame * CHANNELS + 1] = sample;
                    phase_ = std::fmod(phase_ + phase_step_, 2.0 * std::numbers::pi);
                }
                // the client clock is another monotonic clock (CLOCK_MONOTONIC_RAW on Linux), so
                // the chunk's age carries the time of its first sample over to it
                const auto age = std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::steady_clock::now() - chunk_start);
                const int64_t capture_us = SendspinClient::now_us() - age.count();
                if (!source_.write_audio(reinterpret_cast<const uint8_t*>(chunk.data()),
                                         sizeof(chunk), capture_us)) {
                    dropped_writes_.fetch_add(1);
                }
            }
            chunk_start = chunk_end;
        }
    }

    SourceRole& source_;
    const double phase_step_;
    double phase_{0.0};
    std::thread thread_;
    std::atomic<bool> stopping_{false};
    std::atomic<bool> streaming_{false};
    std::atomic<uint32_t> dropped_writes_{0};
};

/// @brief Plays the tone exactly while the server has the input stream open
class GeneratorListener : public SourceRoleListener {
public:
    explicit GeneratorListener(ToneGenerator& generator) : generator_(generator) {}

    void on_streaming_started() override {
        fprintf(stderr, "streaming started\n");
        generator_.set_streaming(true);
    }

    void on_streaming_stopped() override {
        fprintf(stderr, "streaming stopped\n");
        generator_.set_streaming(false);
    }

private:
    ToneGenerator& generator_;
};

struct HostNetworkProvider : SendspinNetworkProvider {
    bool is_network_ready() override {
        return true;
    }
};

void print_usage(const char* prog) {
    fprintf(stderr, "Usage: %s --server HOST --name NAME --frequency HZ\n", prog);
}

}  // namespace

int main(int argc, char* argv[]) {
    std::signal(SIGINT, stop_running);
    std::signal(SIGTERM, stop_running);

    std::string server;
    std::string name;
    double frequency_hz = 0.0;
    const option options[] = {
        {"server", required_argument, nullptr, 's'},
        {"name", required_argument, nullptr, 'n'},
        {"frequency", required_argument, nullptr, 'f'},
        {nullptr, 0, nullptr, 0},
    };
    int opt;
    while ((opt = getopt_long(argc, argv, "", options, nullptr)) != -1) {
        switch (opt) {
            case 's':
                server = optarg;
                break;
            case 'n':
                name = optarg;
                break;
            case 'f':
                frequency_hz = std::strtod(optarg, nullptr);
                break;
            default:
                print_usage(argv[0]);
                return 2;
        }
    }
    if (server.empty() || name.empty() || !(frequency_hz > 0.0 && frequency_hz < SAMPLE_RATE / 2)) {
        print_usage(argv[0]);
        return 2;
    }
    const std::string url = "ws://" + server + ":" + std::to_string(SERVER_PORT) + "/sendspin";

    SendspinClientConfig config;
    config.name = name;
    config.product_name = "lab-source";
    // it dials the run's server and must not be reachable by any other
    config.accept_inbound_connections = false;
    SendspinClient client(std::move(config));
    // the server's setup flow approves an unpaired client together with its input
    client.set_unpaired_access_enabled(true);

    SourceRoleConfig source_config;
    source_config.sample_rate = SAMPLE_RATE;
    source_config.channels = CHANNELS;
    source_config.bit_depth = BIT_DEPTH;
    source_config.codec = SendspinCodecFormat::PCM;
    SourceRole& source = client.add_source(std::move(source_config));

    ToneGenerator generator(source, frequency_hz);
    GeneratorListener listener(generator);
    HostNetworkProvider network_provider;
    source.set_listener(&listener);
    client.set_network_provider(&network_provider);
    if (!client.start()) {
        fprintf(stderr, "the Sendspin client failed to start\n");
        return 1;
    }
    fprintf(stderr, "client_id %s, %.5f Hz at %.0f dBFS, server %s\n", client.client_id().c_str(),
            frequency_hz, LEVEL_DBFS, url.c_str());
    generator.start();

    // no client callback reports a lost connection, so the loop dials again while unconnected
    auto next_dial = std::chrono::steady_clock::now();
    auto next_drop_report = next_dial + DROP_REPORT_INTERVAL;
    bool connected = false;
    while (running.load()) {
        client.loop();
        const auto now = std::chrono::steady_clock::now();
        if (client.is_connected() != connected) {
            connected = !connected;
            fprintf(stderr, "%s\n", connected ? "connected" : "disconnected");
        }
        if (!connected && now >= next_dial) {
            client.connect_to(url);
            next_dial = now + REDIAL_INTERVAL;
        }
        if (now >= next_drop_report) {
            next_drop_report += DROP_REPORT_INTERVAL;
            if (const uint32_t dropped = generator.take_dropped_writes(); dropped > 0) {
                fprintf(stderr, "refused %u writes in the last %lld s\n", dropped,
                        static_cast<long long>(DROP_REPORT_INTERVAL.count()));
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }

    generator.stop();
    client.stop();
    return 0;
}
