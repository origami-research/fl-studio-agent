// Host-shim test for bridge_core: drives PollOnce over a fake v2 spool
// (commands/queue.json + per-id command files, as mcp-server/src/fl_mcp/core/carriers/spool.py
// writes them) against a mock TFruityPlugHost, and asserts the exact
// TNotesParams the Bridge would hand FHD_AddNotesToPR plus the consumed-ledger
// / response-file / tombstone protocol.
// Built with ASan+UBSan (see the bridge_core_test target in
// native/CMakeLists.txt).
//
// Hand-rolled asserts, no test framework - dependency-free convention.

#if defined(_WIN32)
#include <windows.h>
#else
#include <unistd.h>
#endif
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include "bridge_core.h"
#include "bridge_capture.h"
#include "bridge_files.h"
#include "fl_dispatch_ledger.h"
#include "fl_host_abi.h"
#include FL_MCP_PLUGIN_API_HEADER
#include "mock_host.h"
#include "protocol_cases.h"

namespace bridge_core {
std::string SelectUserDataDir(const std::string &home, const std::string &registry, const std::string &cloud);
}

namespace {

using bridge_mock::CapturedChord;
using bridge_mock::InTurn;
using bridge_mock::MockHost;

int g_failures = 0;

#define CHECK(cond)                                                        \
  do {                                                                     \
    if (!(cond)) {                                                         \
      fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);      \
      g_failures++;                                                        \
    }                                                                      \
  } while (0)

bool MakeDirs(const std::string &path) {
  std::error_code error;
  std::filesystem::create_directories(std::filesystem::u8path(path), error);
  return !error;
}

std::string TempDir(const char *name) {
  std::error_code error;
  const auto path = std::filesystem::temp_directory_path(error) /
      (std::string(name) + "_" + std::to_string(
          std::chrono::steady_clock::now().time_since_epoch().count()));
  if (error || !std::filesystem::create_directory(path, error)) return {};
  return path.u8string();
}

void WriteFile(const std::string &path, const std::string &text) {
  std::ofstream f(std::filesystem::u8path(path), std::ios::trunc);
  f << text;
}

std::string ReadFile(const std::string &path) {
  std::ifstream f(std::filesystem::u8path(path), std::ios::binary);
  std::stringstream ss;
  ss << f.rdbuf();
  return ss.str();
}

bool Contains(const std::string &haystack, const std::string &needle) {
  return haystack.find(needle) != std::string::npos;
}

std::string ZeroPadded(int id) {
  char name[32];
  snprintf(name, sizeof(name), "%06d.json", id);
  return name;
}

std::string CmdPath(const std::string &root, int id) { return root + "/commands/" + ZeroPadded(id); }

class FakeCapture final : public bridge_core::CaptureControl {
 public:
  bridge_core::CaptureReceipt Start(double seconds, int sample_rate_hint, const std::string &, int) override {
    started_seconds = seconds;
    started_rate = sample_rate_hint;
    return {true, "/tmp/capture.wav", 0, 0, 0, 48000, ""};
  }
  bridge_core::CaptureReceipt Stop() override { return {true, "/tmp/capture.wav", 12, 12, 0, 48000, ""}; }
  bridge_core::CaptureReceipt StreamStart(int) override { return {true, "", 0, 0, 0, 48000, ""}; }
  bridge_core::CaptureReceipt StreamStop() override { return {true, "", 0, 0, 0, 48000, ""}; }
  bool streaming() const override { return false; }
  std::uint64_t stream_chunks_sent() const override { return 0; }
  std::uint64_t stream_chunks_dropped() const override { return 0; }
  int stream_sample_rate() const override { return 48000; }
  double started_seconds = 0;
  int started_rate = 0;
};

// Little-endian writers for the byte-exact TNotesParams expectation. FL 2026
// runs on x86_64 and arm64, both little-endian, so the record RTTI's offsets
// plus these are the whole wire form.
void PutI32(unsigned char *at, int value) { memcpy(at, &value, sizeof(value)); }
void PutI16(unsigned char *at, short value) { memcpy(at, &value, sizeof(value)); }
void PutF32(unsigned char *at, float value) { memcpy(at, &value, sizeof(value)); }

bool AllZero(const void *at, size_t bytes) {
  const unsigned char *p = static_cast<const unsigned char *>(at);
  for (size_t i = 0; i < bytes; ++i) {
    if (p[i] != 0) return false;
  }
  return true;
}

// The HostCallTrace sink is a plain function pointer (it is installed once by
// the plugin shell and never captures), so the recorder it feeds is file-scope.
std::vector<std::string> g_trace;

void RecordTrace(const char *phase, int id, int notes) {
  g_trace.push_back(std::string(phase) + " id=" + std::to_string(id) + " notes=" +
                    std::to_string(notes));
}

std::string RespPath(const std::string &root, int id) { return root + "/responses/" + ZeroPadded(id); }

// The server's queue index ({"proto": 2, "ids": [...]}).
void WriteQueue(const std::string &root, const std::vector<int> &ids) {
  std::string json = "{\"proto\": 2, \"ids\": [";
  for (size_t i = 0; i < ids.size(); ++i) {
    if (i != 0) json += ", ";
    json += std::to_string(ids[i]);
  }
  json += "]}";
  WriteFile(root + "/commands/queue.json", json);
}

}  // namespace

static void TestSettingsPrecedence() {
  const auto home = TempDir("bridge_settings");
  CHECK(!home.empty());
  if (home.empty()) return;
  const auto documents = home + "/Documents/Image-Line";
  const auto alternate = home + "/Image-Line";
  const auto cloud = home + u8"/OneDrive - \u97f3\u697d";
  const auto redirected = cloud + "/Documents/Image-Line";
  const auto migrated = home + "/OneDrive/Documents/Image-Line";
  auto select = [&](const std::string &one_drive, const std::string &registry = "") {
    return bridge_core::SelectUserDataDir(home, registry, one_drive);
  };
  auto settings = [](const std::string &root) { CHECK(MakeDirs(root + "/FL Studio/Settings")); };

  // A synced copy in ~/OneDrive is never a macOS default. A Windows
  // ONEDRIVE override replaces ~/OneDrive, even while it is unavailable.
  settings(migrated);
  settings(alternate);
  CHECK(select("") == alternate);
  CHECK(select(cloud) == documents);
  settings(documents);
  CHECK(select("") == documents);
  CHECK(select(cloud) == documents);
  CHECK(select(home + "/OneDrive") == migrated);
  CHECK(MakeDirs(redirected));
  CHECK(select(cloud) == documents);  // library alone is not initialized
  settings(redirected);
  CHECK(select(cloud) == redirected);
  CHECK(select("") == documents);

  // A moved library owns the session even if missing. Neither a stale
  // default nor a stale reg.xml can displace an explicit registry path.
  const auto prefs = home + "/Library/Preferences/Image-Line";
  CHECK(MakeDirs(prefs));
  WriteFile(prefs + "/reg.xml", "<Value Name=\"Shared data\">" + home + "/A &amp; B/</Value>");
  CHECK(select("") == home + "/A & B");
  CHECK(select(cloud) == home + "/A & B");
  const auto registry = home + u8"/\u5f55\u97f3 &amp; studio";
  CHECK(select(cloud, registry) == registry);  // registry values are not XML
  settings(registry);
  CHECK(select(cloud, registry) == registry);
  WriteFile(prefs + "/reg.xml", "<Value Name=\"Shared data\">broken<Key>");
  CHECK(select(cloud).empty());
  CHECK(select(cloud, registry) == registry);
  std::error_code ec;
  std::filesystem::remove_all(std::filesystem::u8path(home), ec);
}

static long ProcessId() {
#if defined(_WIN32)
  return static_cast<long>(GetCurrentProcessId());
#else
  return static_cast<long>(getpid());
#endif
}

static void SetEnvironment(const char *name, const std::string &value) {
#if defined(_WIN32)
  CHECK(_wputenv_s(std::filesystem::u8path(name).c_str(), std::filesystem::u8path(value).c_str()) == 0);
#else
  CHECK(setenv(name, value.c_str(), 1) == 0);
#endif
}

static bool Exists(const std::string &path) {
  std::error_code ec;
  return std::filesystem::exists(std::filesystem::u8path(path), ec);
}

static void AddCommand(const std::string &mailbox, int id) {
  CHECK(MakeDirs(mailbox + "/commands"));
  WriteFile(CmdPath(mailbox, id), bridge_mock::Mutation(id) + R"(,"op":"add_notes","args":{"ppq":96,)"
            R"("target":{"pattern":1,"channel":0},"notes":[{"key":60,"start":0,"length":1}]}})");
  WriteQueue(mailbox, {id});
}

// Takes one command, or none, from this process's own mailbox.
static int TakeOne() {
  MockHost host;
  return bridge_core::PollOnce(host.as_host(), 0, bridge_core::LiveSpoolRoots(), bridge_mock::kProject,
                               bridge_core::kDefaultPPQ).id;
}

static void TestMailboxCleanup() {
  const auto root = TempDir("bridge_mailbox");
  CHECK(!root.empty());
  if (root.empty()) return;
  const std::string own = root + "/" + std::to_string(ProcessId()), dead = root + "/999999999";
  SetEnvironment("FLMCP_SPOOL_ROOT", root);
  const auto start = [] {
    SetEnvironment("FLMCP_MAILBOX_PID", "");
    return bridge_core::LiveSpoolRoots();
  };

  // A user's folders, one named for a process that is gone and one for this process.
  for (const std::string &folder : {dead, own, root + "/notes"}) {
    CHECK(MakeDirs(folder + "/captures"));
    WriteFile(folder + "/song.txt", "mine");
    WriteFile(folder + "/captures/take.wav", "mine");
  }
  CHECK(start() == std::vector<std::string>{own});
  for (const std::string &folder : {dead, own, root + "/notes"}) {
    CHECK(ReadFile(folder + "/song.txt") == "mine");
    CHECK(ReadFile(folder + "/captures/take.wav") == "mine");
  }

  // The same two folders once a Bridge has used them: only the Bridge's files go.
  for (const std::string &folder : {dead, own}) {
    WriteFile(folder + "/bridge_heartbeat.txt", "old");
    WriteFile(folder + "/consumed.json", "old");
    CHECK(MakeDirs(folder + "/commands"));
  }
  CHECK(start().size() == 1);
  for (const std::string &folder : {dead, own}) {
    CHECK(ReadFile(folder + "/song.txt") == "mine");
    for (const char *file : {"/bridge_heartbeat.txt", "/consumed.json", "/commands"}) CHECK(!Exists(folder + file));
  }

  // With nothing else in it a dead mailbox goes. A plugin reload keeps this process's own.
  std::error_code ec;
  std::filesystem::remove(std::filesystem::u8path(dead + "/song.txt"), ec);
  for (const std::string &folder : {dead, own}) WriteFile(folder + "/bridge_heartbeat.txt", "now");
  CHECK(bridge_core::LiveSpoolRoots().size() == 1);
  CHECK(!Exists(dead));
  CHECK(ReadFile(own + "/bridge_heartbeat.txt") == "now");
  SetEnvironment("FLMCP_SPOOL_ROOT", "");
  std::filesystem::remove_all(std::filesystem::u8path(root), ec);
}

// An engine from before each FL had its own mailbox wrote to the shared folder. Nothing there
// is read, and a mailbox left by an FL that has exited changes nothing.
static void TestOldLayoutIsNeverRead() {
  const auto root = TempDir("bridge_old_layout");
  CHECK(!root.empty());
  if (root.empty()) return;
  SetEnvironment("FLMCP_SPOOL_ROOT", root);
  AddCommand(root, 11);
  AddCommand(root + "/999999999", 12);
  for (const std::string &folder : {root, root + "/999999999"}) {
    WriteFile(folder + "/bridge_heartbeat.txt", "proto=4");
    WriteFile(folder + "/consumed.json", "{\"proto\": 2, \"ids\": [13]}");
  }
  const int before = g_failures;
  CHECK(TakeOne() == 0);
  CHECK(Exists(CmdPath(root, 11)));
  CHECK(!Exists(root + "/responses/000011.json"));
  CHECK(ReadFile(root + "/bridge_heartbeat.txt") == "proto=4");
  AddCommand(bridge_core::LiveSpoolRoots().front(), 13);
  CHECK(TakeOne() == 13);  // nor does the old ledger decide what this mailbox has taken
  printf("%s mailbox, A old layout never routed\n", g_failures == before ? "PASS" : "FAIL");
  SetEnvironment("FLMCP_SPOOL_ROOT", "");
  std::error_code ec;
  std::filesystem::remove_all(std::filesystem::u8path(root), ec);
}

static void TestOtherReleases() {
  const auto root = TempDir("bridge_other_releases");
  CHECK(!root.empty());
  if (root.empty()) return;
  SetEnvironment("FLMCP_SPOOL_ROOT", root);
  const auto roots = bridge_core::LiveSpoolRoots();
  CHECK(MakeDirs(roots.front() + "/commands"));
  const auto put = [&](const std::string &payload) {
    const int id = std::atoi(payload.c_str() + payload.find_first_of("0123456789", payload.find("\"id\":")));
    WriteFile(CmdPath(roots.front(), id), payload);
    return id;
  };
  g_failures += protocol_cases::Run(
      "mailbox", std::filesystem::u8path(root + "/roll.fsc").generic_u8string(),
      [&](MockHost &host, const std::string &payload) {
        const int id = put(payload);
        WriteQueue(roots.front(), {id});
        bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
        return ReadFile(RespPath(roots.front(), id));
      },
      [&](MockHost &host, const std::string &payload) {
        const int id = put(payload);
        InTurn(host.as_host(), roots, id);
        return ReadFile(RespPath(roots.front(), id));
      });
  SetEnvironment("FLMCP_SPOOL_ROOT", "");
  std::error_code ec;
  std::filesystem::remove_all(std::filesystem::u8path(root), ec);
}

// The other FL of TestTwoProcesses, in its own process.
static int SecondFl(const std::string &first) {
  const std::string mailbox = bridge_core::LiveSpoolRoots().front();
  CHECK(mailbox != first);
  WriteFile(mailbox + "/bridge_heartbeat.txt", "second");
  CHECK(TakeOne() == 0);  // the first FL's command 1 is not ours
  AddCommand(mailbox, 2);
  CHECK(TakeOne() == 2);
  AddCommand(mailbox, 3);  // left for nobody else to take
  CHECK(ReadFile(first + "/bridge_heartbeat.txt") == "first");
  return g_failures == 0 ? 0 : 1;
}

static void TestTwoProcesses(const std::string &program) {
  const auto root = TempDir("bridge_two_fls");
  CHECK(!root.empty());
  if (root.empty()) return;
  SetEnvironment("FLMCP_SPOOL_ROOT", root);
  const std::string first = bridge_core::LiveSpoolRoots().front();
  WriteFile(first + "/bridge_heartbeat.txt", "first");
  AddCommand(first, 1);
  std::string command = "\"" + program + "\" --second-fl \"" + first + "\"";
#if defined(_WIN32)
  command = "\"" + command + "\"";  // cmd strips the outer pair
#endif
  CHECK(std::system(command.c_str()) == 0);
  std::string second;
  for (const auto &entry : std::filesystem::directory_iterator(std::filesystem::u8path(root))) {
    if (entry.path() != std::filesystem::u8path(first)) second = entry.path().u8string();
  }
  CHECK(Exists(CmdPath(second, 3)));
  CHECK(TakeOne() == 1);
  CHECK(TakeOne() == 0);  // never the second FL's 3
  CHECK(!Exists(second));  // it has exited, so its mailbox is gone
  SetEnvironment("FLMCP_SPOOL_ROOT", "");
  std::error_code ec;
  std::filesystem::remove_all(std::filesystem::u8path(root), ec);
}

// Test the actual status/heartbeat publisher independently of FL. Compare
// against C++ filesystem paths, never a narrow read through the same helper.
static void TestUnicodeHeartbeat() {
  const auto temp = TempDir("bridge_heartbeat");
  CHECK(!temp.empty());
  if (temp.empty()) return;
  std::string dir = temp;
  while (dir.size() <= 512) dir += u8"/\u97f3\u697d \U0001F3B6";
  auto expected = std::filesystem::u8path(dir);
#if defined(_WIN32)
  expected.make_preferred();
  if (expected.native().compare(0, 4, L"\\\\?\\") != 0) {
    const auto &s = expected.native();
    expected = s.compare(0, 2, L"\\\\") == 0 ? L"\\\\?\\UNC\\" + s.substr(2) : L"\\\\?\\" + s;
  }
  const auto previous = bridge_files::Environment("FLMCP_SPOOL_ROOT");
  CHECK(_wputenv_s(L"FLMCP_SPOOL_ROOT", std::filesystem::u8path(dir).c_str()) == 0);
  CHECK(bridge_core::LiveSpoolRoots() == std::vector<std::string>{dir + "/" + std::to_string(ProcessId())});
  CHECK(_wputenv_s(L"FLMCP_SPOOL_ROOT", std::filesystem::u8path(previous).c_str()) == 0);
#endif
  std::error_code ec;
  std::filesystem::create_directories(expected, ec);  // on Windows LiveSpoolRoots made it
  CHECK(std::filesystem::is_directory(expected, ec));
  const auto path = dir + "/bridge_heartbeat.txt";
  CHECK(bridge_files::Replace(path, "old"));
  const auto heartbeat = bridge_core::FormatHeartbeat(bridge_core::HeartbeatState{});
  CHECK(bridge_files::Replace(path, heartbeat));
  {
    std::ifstream input(expected / "bridge_heartbeat.txt", std::ios::binary);
    std::stringstream contents;
    contents << input.rdbuf();
    CHECK(contents.str() == heartbeat);
  }
  CHECK(!std::filesystem::exists(expected / "bridge_heartbeat.txt.tmp"));
  std::filesystem::remove_all(expected, ec);
  std::filesystem::remove_all(std::filesystem::u8path(temp), ec);
}

// The engine reads the open song's notes from the file this names, so a name it
// cannot trust must be absent, never shortened or repaired.
static void TestProjectFile() {
  bridge_mock::MockHost host;
  const auto name = [&](const char *bytes) {
    host.project_file = bytes;
    return bridge_core::HostProjectFile(host.as_host(), 7);
  };
  const std::string song = u8"My song - \u00e9t\u00e9 \u65e5\u672c v1.2";
  CHECK(name(song.c_str()) == song);
  CHECK(host.calls.back().sender == 7);
  CHECK(name("") == std::string());  // a song never saved
  CHECK(!name(nullptr));
  CHECK(!name("two\nlines"));
  CHECK(!name("F\xE9"));  // not UTF-8
  CHECK(name(std::string(1023, 'a').c_str()) == std::string(1023, 'a'));
  CHECK(!name(std::string(1024, 'a').c_str()));

  bridge_core::HeartbeatState state;
  CHECK(!Contains(bridge_core::FormatHeartbeat(state), "project_file"));
  state.project_file = "";
  CHECK(Contains(bridge_core::FormatHeartbeat(state), "\nproject_file=\n"));
  state.project_file = song;
  CHECK(Contains(bridge_core::FormatHeartbeat(state), "\nproject_file=" + song + "\n"));

  // Its folder, once FL has shown it. No saves line means that FL is still writing.
  CHECK(!Contains(bridge_core::FormatHeartbeat(state), "saves="));
  state.song = bridge_song_file::Report{"3 1", "", {}};
  CHECK(Contains(bridge_core::FormatHeartbeat(state), "\nsaves=3 1\nevent_seq="));
  state.song = bridge_song_file::Report{"3 2", "/a/" + song + ".flp", {12, 1766876652123456789}};
  CHECK(Contains(bridge_core::FormatHeartbeat(state),
                 "\nsaves=3 2\nsong_file=/a/" + song + ".flp\nsong_size=12\nsong_modified_ns=1766876652123456789\nevent_seq="));
  state.song->path = "/two\nlines/" + song + ".flp";
  CHECK(Contains(bridge_core::FormatHeartbeat(state), "\nsaves=3 2\nevent_seq="));
}

// The block that completes a capture is normally partial (the transport does
// not stop on a block boundary). Its unwanted tail must not count as a ring
// overrun: live run probe 2026-09-04 reported "capture ring overrun" with
// frames_written == frames_requested for exactly this reason.
static void TestCaptureFinalPartialBlockIsNotADrop() {
  bridge_capture::Capture capture;
  capture.SetSampleRate(48000);
  const auto temp = TempDir("bridge_capture_test_root");
  CHECK(!temp.empty());
  if (temp.empty()) return;
  const auto root = temp + u8"/\u5f55\u97f3 \U0001F3B5";
  CHECK(MakeDirs(root));
  // 16384 frames minimum ring; request exactly 20000 frames.
  const auto start = capture.Start(20000.0 / 48000.0, 48000, root, 7);
  CHECK(start.ok);
  capture.SetPlaying(true);
  std::vector<float> block(512 * 2, 0.25f);
  std::uint64_t pushed = 0;
  while (pushed < 20000 + 512 * 3) {  // three full blocks beyond completion
    capture.Push(block.data(), 512);
    pushed += 512;
  }
  const auto stop = capture.Stop();
  CHECK(stop.frames_written == 20000);
  CHECK(stop.drop_count == 0);
  CHECK(stop.ok);
  CHECK(stop.path == root + "/captures/capture-7.wav");
  CHECK(ReadFile(stop.path).substr(0, 4) == "RIFF");
}

int main(int argc, char **argv) {
  if (argc == 3 && std::string(argv[1]) == "--second-fl") return SecondFl(argv[2]);
  TestSettingsPrecedence();
  TestMailboxCleanup();
  TestOldLayoutIsNeverRead();
  TestOtherReleases();
  TestTwoProcesses(argv[0]);
  TestUnicodeHeartbeat();
  TestProjectFile();
  TestCaptureFinalPartialBlockIsNotADrop();
  const auto temp = TempDir("bridge_core_test");
  CHECK(!temp.empty());
  if (temp.empty()) return 1;
  // Exercise the whole queue, response and replay ledger in the selected
  // library with a competing default and no spool override.
  const auto home = temp + u8"/\u97f3\u697d \U0001F3B6";
  CHECK(MakeDirs(home + "/Documents/Image-Line/FL Studio/Settings"));
  CHECK(MakeDirs(home + "/OneDrive/Documents/Image-Line/FL Studio/Settings"));

  // Capture commands use the same claimed-once spool executor and carry the
  // artifact receipt the engine needs, without involving a mixer callback.
  {
    FakeCapture capture;
    bridge_core::ExecResult start = bridge_core::ExecuteCommand(
        nullptr, 0, {}, bridge_mock::kProject, bridge_core::kDefaultPPQ,
        "{\"proto\":2,\"id\":701,\"op\":\"capture_start\",\"args\":{\"seconds\":1.5,\"sample_rate_hint\":48000}}",
        nullptr, &capture);
    CHECK(!start.outcome.ok);  // roots are mandatory for an artifact path
    bridge_core::ExecResult rooted_start = bridge_core::ExecuteCommand(
        nullptr, 0, {home}, bridge_mock::kProject, bridge_core::kDefaultPPQ,
        "{\"proto\":2,\"id\":703,\"op\":\"capture_start\",\"args\":{\"seconds\":1.5,\"sample_rate_hint\":48000}}",
        nullptr, &capture);
    CHECK(rooted_start.outcome.ok);
    CHECK(capture.started_seconds == 1.5);
    CHECK(capture.started_rate == 48000);
    bridge_core::ExecResult stop = bridge_core::ExecuteCommand(
        nullptr, 0, {home}, bridge_mock::kProject, bridge_core::kDefaultPPQ,
        "{\"proto\":2,\"id\":702,\"op\":\"capture_stop\",\"args\":{}}", nullptr, &capture);
    CHECK(stop.outcome.ok);
    CHECK(Contains(stop.ack_json, "\"path\": \"/tmp/capture.wav\""));
    CHECK(Contains(stop.ack_json, "\"frames_written\": 12"));
    bridge_core::ExecResult stream_start = bridge_core::ExecuteCommand(
        nullptr, 0, {home}, bridge_mock::kProject, bridge_core::kDefaultPPQ,
        "{\"proto\":2,\"id\":704,\"op\":\"stream_start\",\"args\":{\"port\":49152}}", nullptr, &capture);
    CHECK(stream_start.outcome.ok);
    bridge_core::ExecResult stream_stop = bridge_core::ExecuteCommand(
        nullptr, 0, {home}, bridge_mock::kProject, bridge_core::kDefaultPPQ,
        "{\"proto\":2,\"id\":705,\"op\":\"stream_stop\",\"args\":{}}", nullptr, &capture);
    CHECK(stream_stop.outcome.ok);
  }

  // Audio callback contract: the SPSC ring accepts interleaved stereo frames
  // without involving FL, and the writer produces a valid float WAV receipt.
  {
    bridge_capture::Capture capture;
    bridge_core::CaptureReceipt started = capture.Start(2.0 / 48000.0, 48000, home, 700);
    CHECK(started.ok);
    capture.SetPlaying(true);
    float samples[] = {0.25f, -0.25f, 0.5f, -0.5f};
    capture.Push(samples, 2);
    // FL can deliver the next block after the exact target is accepted. It is
    // outside this render by definition, not a ring overrun.
    capture.Push(samples, 2);
    bridge_core::CaptureReceipt stopped = capture.Stop();
    CHECK(stopped.ok);
    CHECK(stopped.frames_written == 2);
    CHECK(stopped.drop_count == 0);
    CHECK(ReadFile(stopped.path).size() == 44 + sizeof(samples) / 2);
  }

  // The fake mixer can hand us arbitrarily many render blocks.  The fixed
  // stream ring must turn each complete 1024-frame block into either one
  // delivered chunk or one counted drop, including after its 64-slot wrap.
  // No FL host call is involved in this test.
  {
    bridge_capture::Capture capture;
    CHECK(capture.StreamStart(9).ok);  // UDP has no receiver in this unit test.
    std::vector<float> block(1024 * 2, 0.25f);
    constexpr int kChunks = 96;
    for (int i = 0; i < kChunks; ++i) capture.Push(block.data(), 1024);
    bridge_core::CaptureReceipt stopped = capture.StreamStop();
    CHECK(stopped.ok);
    CHECK(stopped.frames_written + stopped.drop_count == kChunks);
    CHECK(stopped.frames_written > 0);
  }

  std::vector<std::string> roots = bridge_core::SpoolRoots(home.c_str());
  CHECK(roots.size() == 1);
#if defined(_WIN32)
  CHECK(roots[0] == home + "/OneDrive/Documents/Image-Line/FL Studio/Settings/Piano roll scripts/FLMCP");
#else
  CHECK(roots[0] == home + "/Documents/Image-Line/FL Studio/Settings/Piano roll scripts/FLMCP");
#endif
  CHECK(Contains(roots[0], "Piano roll scripts/FLMCP"));
  std::vector<std::string> isolated = bridge_core::SpoolRoots(home.c_str(), "/tmp/flmcp-session-a");
  CHECK(isolated.size() == 1);
  CHECK(isolated[0] == "/tmp/flmcp-session-a");
  // FL's user data folder comes from reg.xml "Shared data"; the default when the file or value is missing.
  {
    const std::string other = TempDir("bridge_core_test_userdata");
    CHECK(bridge_core::UserDataDir(other.c_str()) == other + "/Documents/Image-Line");
    CHECK(MakeDirs(other + "/Library/Preferences/Image-Line"));
    const std::string reg = other + "/Library/Preferences/Image-Line/reg.xml";
    WriteFile(reg, "<Key Name=\"Paths\"><Value Name=\"Other\" Type=\"2\">/x/</Value></Key>");
    CHECK(bridge_core::UserDataDir(other.c_str()) == other + "/Documents/Image-Line");
    WriteFile(reg, "<Value Name=\"Shared data\" Type=\"2\">/Users/x/Documents/Music/Image-Line/</Value>");
    CHECK(bridge_core::UserDataDir(other.c_str()) == "/Users/x/Documents/Music/Image-Line");
    CHECK(Contains(bridge_core::SpoolRoots(other.c_str())[0], "/Users/x/Documents/Music/Image-Line/FL Studio/Settings/"));

    // XML entity unescaping + OneDrive Documents fallback when ~/Documents/Image-Line is absent.
    WriteFile(reg, "<Value Name=\"Shared data\" Type=\"2\">/Users/x/R&amp;B Beats/Image-Line/</Value>");
    CHECK(bridge_core::UserDataDir(other.c_str()) == "/Users/x/R&B Beats/Image-Line");

    const std::string od_home = TempDir("bridge_core_test_onedrive");
    CHECK(MakeDirs(od_home + "/OneDrive/Documents/Image-Line/FL Studio/Settings"));
#if defined(_WIN32)
    CHECK(bridge_core::UserDataDir(od_home.c_str()) == od_home + "/OneDrive/Documents/Image-Line");
#else
    CHECK(MakeDirs(od_home + "/Image-Line/FL Studio/Settings"));
    CHECK(bridge_core::UserDataDir(od_home.c_str()) == od_home + "/Image-Line");
#endif
  }

  // --- minijson hardening: recursion cap, control-char escaping, C-locale numbers
  {
    std::string deep(40, '[');
    deep.append(40, ']');
    minijson::Value too_deep;
    CHECK(!minijson::Parse(deep.c_str(), &too_deep));

    const std::string escaped = minijson::Escape("a\r\nb\tc\x07");
    CHECK(escaped == "a\\r\\nb\\tc\\u0007");
    minijson::Value roundtrip;
    const std::string wrapped = "{\"s\":\"" + escaped + "\",\"n\":0.5}";
    CHECK(minijson::Parse(wrapped.c_str(), &roundtrip));
    CHECK(roundtrip.Str("s", "") == "a\r\nb\tc\x07");
    CHECK(roundtrip.Num("n", 0.0) == 0.5);
  }

  // --- Capture audio-thread Push vs control-thread Stop/Start race & underflow check
  {
    bridge_capture::Capture race_capture;
    race_capture.SetSampleRate(48000);
    const std::string cap_root = TempDir("bridge_capture_race");
    std::atomic<bool> keep_pushing{true};
    std::thread audio_thread([&] {
      float stereo[256 * 2] = {0.1f};
      while (keep_pushing.load(std::memory_order_relaxed)) {
        race_capture.Push(stereo, 256);
      }
    });
    for (int round = 0; round < 12; ++round) {
      auto st = race_capture.Start(4096.0 / 48000.0, 48000, cap_root, 800 + round);
      CHECK(st.ok);
      race_capture.SetPlaying(true);
      std::this_thread::sleep_for(std::chrono::milliseconds(3));
      (void)race_capture.Stop();
    }
    keep_pushing.store(false, std::memory_order_relaxed);
    audio_thread.join();
  }
  const std::string preferred = roots[0];
  CHECK(MakeDirs(preferred + "/commands"));
  CHECK(MakeDirs(preferred + "/responses"));

  // --- 1. BuildNotesParams: v2 args shape, explicit ppq stamp -----------------
  {
    const char *json =
        "{\"target\":{\"pattern\":4,\"channel\":2},\"ppq\":192,"
        "\"notes\":["
        "{\"key\":60,\"start\":0.0,\"length\":1.0,\"velocity\":1.0,\"pan\":0.5,\"color\":3},"
        "{\"key\":72,\"start\":2.5,\"length\":0.5,\"velocity\":0.5,\"pan\":1.0,\"color\":0}"
        "]}";
    minijson::Value args;
    CHECK(minijson::Parse(json, &args));
    bridge_core::NotesParamsBuffer buf =
        bridge_core::BuildNotesParams(args, bridge_core::kDefaultPPQ);
    CHECK(buf.params != nullptr);
    CHECK(buf.count == 2);
    CHECK(buf.ppq == 192);
    CHECK(!buf.used_default_ppq);
    CHECK(buf.params->Target == 1);              // piano roll
    CHECK(buf.params->Flags == 0);               // adds; never empties the roll first
    CHECK(buf.params->PatNum == -1);  // FL's current pattern, never a switch
    CHECK(buf.params->ChanNum == -1);
    // note 0: start 0 beats -> 0 ticks; length 1 beat -> 192 ticks; vel 1.0 -> Vol 1.0
    CHECK(buf.params->NoteParams[0].Note == 60);
    CHECK(buf.params->NoteParams[0].Position == 0);
    CHECK(buf.params->NoteParams[0].Length == 192);
    CHECK(bridge_core::NoteVol(buf.params->NoteParams[0]) == 1.0f);
    CHECK(buf.params->NoteParams[0].Pan == 0);  // pan 0.5 -> centre 0
    CHECK(buf.params->NoteParams[0].Color == 3);
    // note 1: start 2.5 beats -> 480 ticks; length 0.5 -> 96; vel 0.5 -> Vol 0.5; pan 1.0 -> +64
    CHECK(buf.params->NoteParams[1].Note == 72);
    CHECK(buf.params->NoteParams[1].Position == 480);
    CHECK(buf.params->NoteParams[1].Length == 96);
    CHECK(bridge_core::NoteVol(buf.params->NoteParams[1]) == 0.5f);
    CHECK(buf.params->NoteParams[1].Pan == 64);
    // One spare zeroed note slot always sits past Count, so an inclusive
    // `for i := 0 to Count` inside FL stays in memory we own.
    CHECK(buf.bytes == 20 + 3 * sizeof(TNoteParams));
    CHECK(AllZero(buf.params->NoteParams + buf.count, sizeof(TNoteParams)));
  }

  // --- 1b. The exact bytes FL 2026 receives ----------------------------------
  // The layout contract is not "whatever the fetched C++ header happens to
  // say": it is FLEngine_x64.dylib's own record RTTI (TNotesParams 52 bytes,
  // note array at 20; TNoteParams 32 bytes, Position/Length/Pan @0/4/8, Vol a
  // SINGLE @12, Note/Color smallints @16/18, Pitch @20, FCut/FRes @24/28).
  // Assert the buffer byte for byte against that, so the wire form is
  // verifiable with no FL Studio in the loop.
  {
    const char *json =
        "{\"target\":{\"pattern\":7,\"channel\":2},\"ppq\":96,"
        "\"notes\":[{\"key\":60,\"start\":1.0,\"length\":2.0,\"velocity\":0.78125,"
        "\"pan\":0.75,\"color\":3}]}";
    minijson::Value args;
    CHECK(minijson::Parse(json, &args));
    bridge_core::NotesParamsBuffer buf =
        bridge_core::BuildNotesParams(args, bridge_core::kDefaultPPQ);
    CHECK(buf.params != nullptr);

    unsigned char want[20 + 2 * 32] = {0};
    PutI32(want + 0, 1);    // Target  = piano roll
    PutI32(want + 4, 0);    // Flags   = add
    PutI32(want + 8, -1);   // PatNum:  FL's current pattern
    PutI32(want + 12, -1);  // ChanNum: never read by FL
    PutI32(want + 16, 1);   // Count
    PutI32(want + 20 + 0, 96);    // Position: 1 beat @ ppq 96
    PutI32(want + 20 + 4, 192);   // Length:   2 beats
    PutI32(want + 20 + 8, 32);    // Pan:      0.75 -> +32, centred at 0
    PutF32(want + 20 + 12, 0.78125f);  // Vol: Single, FL's 100/128 default
    PutI16(want + 20 + 16, 60);   // Note
    PutI16(want + 20 + 18, 3);    // Color
    PutI32(want + 20 + 20, 0);    // Pitch
    PutF32(want + 20 + 24, 0.0f);  // FCut
    PutF32(want + 20 + 28, 0.0f);  // FRes
    // want[52..83] stays zero: the spare slot past Count.
    CHECK(buf.bytes == sizeof(want));
    CHECK(memcmp(buf.params, want, sizeof(want)) == 0);
  }

  // --- 2. BuildNotesParams: null/missing ppq falls back, flagged --------------
  {
    const char *json =
        "{\"target\":{\"pattern\":1,\"channel\":0},\"ppq\":null,"
        "\"notes\":[{\"key\":60,\"start\":1.0,\"length\":1.0}]}";
    minijson::Value args;
    CHECK(minijson::Parse(json, &args));
    bridge_core::NotesParamsBuffer buf =
        bridge_core::BuildNotesParams(args, bridge_core::kDefaultPPQ);
    CHECK(buf.used_default_ppq);
    CHECK(buf.ppq == 96);
    CHECK(buf.params->NoteParams[0].Position == 96);
  }

  // A stale file from the same FL PID can outlive a song. Retire its epoch
  // without waiting for the next heartbeat, and check again at host dispatch.
  {
    static bridge_core::ProjectEpoch project(bridge_mock::kEpoch);
    const std::string add = R"(,"op":"add_notes","args":{"target":{"pattern":3,"channel":1},"ppq":96,"notes":[{"key":60,"start":0,"length":1}]}})";
    MockHost host;
    WriteFile(CmdPath(preferred, 320), bridge_mock::Mutation(320) + add);
    project.Invalidate();
    CHECK(!project.Matches(bridge_mock::kEpoch));
    auto delayed = InTurn(host.as_host(), roots, 320, project);
    CHECK(delayed.had_command && !delayed.ok);
    CHECK(host.calls.empty());
    const auto refusal = ReadFile(RespPath(preferred, 320));
    CHECK(Contains(refusal, "\"project_epoch\": \"" + bridge_mock::kEpoch + "\""));
    CHECK(Contains(refusal, "\"request_id\": \"00000000000000000000000000000320\""));
    CHECK(Contains(refusal, "\"op\": \"add_notes\""));
    const auto next = project.Publish();
    CHECK(next.size() == 32 && next.find_first_not_of("0123456789abcdef") == std::string::npos);
    CHECK(next != bridge_mock::kEpoch && next == project.Publish() && project.Matches(next));
    bridge_core::ProjectEpoch another;
    CHECK(next != another.Publish());
    bridge_core::HeartbeatState hb;
    hb.project_epoch = next;
    CHECK(Contains(bridge_core::FormatHeartbeat(hb), "project_epoch=" + next + "\n"));

    std::string current = bridge_mock::Mutation(321) + add;
    current.replace(current.find(bridge_mock::kEpoch), 32, next);
    bridge_core::SetHostCallTrace([](const char *, int, int) { project.Invalidate(); });
    auto race = bridge_core::ExecuteCommand(host.as_host(), 0, roots, project, bridge_core::kDefaultPPQ, current, nullptr, nullptr, /*in_turn=*/true);
    bridge_core::SetHostCallTrace(nullptr);
    CHECK(!race.outcome.ok && Contains(race.ack_json, "before dispatch"));
    CHECK(host.calls.empty());

    // A project change after FL received a call makes its outcome uncertain.
    // In particular, do not forward SetDirty into a different song.
    static bridge_core::ProjectEpoch mid_call(bridge_mock::kEpoch);
    MockHost interrupted;
    bridge_core::SetHostCallTrace([](const char *phase, int, int) {
      if (std::string(phase) == "FHD_AddNotesToPR:return") mid_call.Invalidate();
    });
    auto uncertain = bridge_core::ExecuteCommand(interrupted.as_host(), 0, roots, mid_call,
                                                bridge_core::kDefaultPPQ, bridge_mock::Mutation(329) + add, nullptr, nullptr,
                                                /*in_turn=*/true);
    bridge_core::SetHostCallTrace(nullptr);
    CHECK(!uncertain.outcome.ok && Contains(uncertain.ack_json, "\"outcome_unknown\": true"));
    CHECK(interrupted.chords.size() == 1 && interrupted.set_dirty_calls == 0);

    const std::string malformed[] = {
        R"({"id":323,"proto":7)" + add,
        R"({"id":324,"proto":7,"project_epoch":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")" + add,
        R"({"id":325,"proto":7,"request_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")" + add,
        bridge_mock::Mutation(326) + R"(,"request_id":"short")" + add,
        bridge_mock::Mutation(327) + R"(,"project_epoch":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")" + add,
    };
    for (const auto &payload : malformed) {
      auto result = bridge_core::ExecuteCommand(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ, payload, nullptr, nullptr, /*in_turn=*/true);
      CHECK(!result.outcome.ok && Contains(result.ack_json, "\"ok\": false"));
    }
    CHECK(host.calls.empty());
    std::string uppercase = bridge_mock::Mutation(328) + add;
    uppercase.replace(uppercase.find("00000000"), 1, "A");
    CHECK(!bridge_core::ExecuteCommand(host.as_host(), 0, roots, bridge_mock::kProject,
                                       bridge_core::kDefaultPPQ, uppercase, nullptr, nullptr, /*in_turn=*/true).outcome.ok);

    // The command ID inside the file must agree with the queued filename. A
    // malformed head must neither hijack another ID nor block the next ping.
    WriteFile(CmdPath(preferred, 330), bridge_mock::Mutation(331) + add);
    WriteFile(CmdPath(preferred, 332), R"({"proto":2,"op":"ping","id":332})");
    WriteQueue(preferred, {330, 332});
    auto ping = bridge_core::PollOnce(host.as_host(), 0, roots, project, bridge_core::kDefaultPPQ);
    CHECK(ping.ok && ping.id == 332 && !bridge_core::AlreadyConsumed(roots, 331));
    CHECK(host.calls.empty());
  }

  // --- 3. End to end in the script's turn: bound command -> host call + ledger + response ----
  {
    WriteFile(CmdPath(preferred, 42),
              bridge_mock::Mutation(42) + ",\"op\":\"add_notes\",\"args\":{"
              "\"target\":{\"pattern\":2,\"channel\":5},\"ppq\":96,"
              "\"notes\":[{\"key\":64,\"start\":1.0,\"length\":2.0,\"velocity\":0.8,"
              "\"pan\":0.5,\"color\":1}]}}");

    MockHost host;
    bridge_core::PollOutcome out = InTurn(host.as_host(), roots, 42, bridge_mock::kProject, 0x1122334455667788LL);

    CHECK(out.had_command);
    CHECK(out.ok);
    CHECK(out.id == 42);
    CHECK(out.op == "add_notes");
    CHECK(out.notes_written == 1);

    // Host received exactly one chord with the converted note and the target.
    CHECK(host.chords.size() == 1);
    CHECK(host.set_dirty_calls == 1);
    if (!host.chords.empty()) {
      const CapturedChord &c = host.chords[0];
      CHECK(c.target == 1);
      CHECK(c.flags == 0);  // merge
      CHECK(c.pat_num == -1);
      CHECK(c.count == 1);
      CHECK(c.notes.size() == 1);
      CHECK(c.notes[0].Note == 64);
      CHECK(c.notes[0].Position == 96);   // 1 beat
      CHECK(c.notes[0].Length == 192);    // 2 beats
    }

    // Ledger records id 42; SpoolResponse written; command tombstoned.
    CHECK(bridge_core::AlreadyConsumed(roots, 42));
    std::string resp = ReadFile(RespPath(preferred, 42));
    CHECK(Contains(resp, "\"id\": 42"));
    CHECK(Contains(resp, "\"ok\": true"));
    CHECK(Contains(resp, "\"op\": \"add_notes\""));
    CHECK(Contains(resp, "\"notes_written\": 1"));
    CHECK(Contains(resp, "\"backend\": \"bridge\""));
    CHECK(Contains(ReadFile(CmdPath(preferred, 42)), "\"consumed\": true"));

    // Both host calls arrived through TFruityPlugHost's FIRST DECLARED method
    // (VMT+200), never through a VMT header slot. A regression to the C++
    // header's `host->Dispatcher(...)` resolves to slot 0 - vInstanceSize - and
    // is what took FL down live, on every payload including zero notes.
    CHECK(host.header_slot_calls() == 0);
    // The full argument shape, against Fruity Convolver's - FL 2026's own
    // shipping Fruity effect, which calls its host with x0=Self, x1=Sender
    // (its HostTag, loaded from [plug+8]), x2=ID, x3=Index, x4=Value.
    CHECK(host.calls.size() == 2);  // FHD_AddNotesToPR, then FHD_SetDirty
    if (host.calls.size() == 2) {
      const std::intptr_t kTag = static_cast<std::intptr_t>(0x1122334455667788LL);
      CHECK(host.calls[0].sender == kTag);
      CHECK(host.calls[0].id == FHD_AddNotesToPR);
      CHECK(host.calls[0].index == 0);
      CHECK(host.calls[0].value != 0);  // the TNotesParams pointer
      CHECK(host.calls[1].sender == kTag);
      CHECK(host.calls[1].id == FHD_SetDirty);
      CHECK(host.calls[1].index == 0);
      CHECK(host.calls[1].value == 0);
    }
  }

  // --- 4. Idempotency: the same id is never applied twice ---------------------
  {
    // The command is a tombstone now and the id is in the ledger; asking again no-ops.
    MockHost host;
    bridge_core::PollOutcome out = InTurn(host.as_host(), roots, 42);
    CHECK(!out.had_command);
    CHECK(host.chords.empty());

    // Even if a stale live command with the same id reappears, the ledger blocks it.
    WriteFile(CmdPath(preferred, 42),
              bridge_mock::Mutation(42) + ",\"op\":\"add_notes\",\"args\":{\"notes\":[]}}");
    bridge_core::PollOutcome out2 = InTurn(host.as_host(), roots, 42);
    CHECK(!out2.had_command);
    CHECK(host.chords.empty());
  }

  // --- 5. One command per poll, lowest id first -------------------------------
  {
    WriteFile(CmdPath(preferred, 51),
              "{\"proto\":2,\"id\":51,\"op\":\"ping\",\"args\":{}}");
    WriteFile(CmdPath(preferred, 50),
              "{\"proto\":2,\"id\":50,\"op\":\"ping\",\"args\":{}}");
    WriteQueue(preferred, {42, 51, 50});  // 42 already consumed

    MockHost host;
    bridge_core::PollOutcome first = bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(first.had_command);
    CHECK(first.id == 50);
    CHECK(first.ok);
    bridge_core::PollOutcome second = bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(second.had_command);
    CHECK(second.id == 51);
    // ping never touches the host.
    CHECK(host.chords.empty());
    CHECK(host.set_dirty_calls == 0);
    CHECK(Contains(ReadFile(RespPath(preferred, 50)), "\"ok\": true"));
    CHECK(Contains(ReadFile(RespPath(preferred, 50)), "\"op\": \"ping\""));
  }

  // --- 7. protocol mismatch is claimed and refused, never applied -------------
  {
    WriteFile(CmdPath(preferred, 70),
              "{\"proto\":1,\"id\":70,\"op\":\"add_notes\",\"args\":{"
              "\"notes\":[{\"key\":60,\"start\":0,\"length\":1}]}}");
    WriteQueue(preferred, {70});
    MockHost host;
    bridge_core::PollOutcome out = bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(out.had_command);
    CHECK(!out.ok);
    CHECK(host.chords.empty());
    CHECK(bridge_core::AlreadyConsumed(roots, 70));  // claimed so it can't loop
    std::string resp = ReadFile(RespPath(preferred, 70));
    CHECK(Contains(resp, "\"ok\": false"));
    CHECK(Contains(resp, "protocol mismatch"));
  }

  // --- 8. claim-before-execute: a command that fails is still consumed --------
  {
    WriteFile(CmdPath(preferred, 80),
              bridge_mock::Mutation(80) + ",\"op\":\"add_notes\",\"args\":{"
              "\"notes\":[{\"key\":60,\"start\":0,\"length\":1}]}}");
    bridge_core::PollOutcome out = InTurn(/*host=*/nullptr, roots, 80);
    CHECK(out.had_command);
    CHECK(!out.ok);
    CHECK(out.error == "no plugin host");
    // The claim landed even though execution failed: no replay after a crash.
    CHECK(bridge_core::AlreadyConsumed(roots, 80));
    CHECK(Contains(ReadFile(RespPath(preferred, 80)), "no plugin host"));
  }

  // --- 8b. Asking for an edit keeps its exact text; running it uses that text, once ----------------
  {
    const auto edit = [](int id, int key) {
      return bridge_mock::Mutation(id) + R"(,"op":"add_notes","args":{"ppq":96,"target":{"pattern":1,"channel":0},)"
             R"("notes":[{"key":)" + std::to_string(key) + R"(,"start":0,"length":1}]}})";
    };
    const auto hash = [](const std::string &answer) { return answer.substr(answer.find(' ') + 1); };
    CHECK(bridge_core::TextHash("") == "cbf29ce484222325" && bridge_core::TextHash("a") == "af63dc4c8601ec8c");

    // Another command put under the same id after the script asked: the one it asked for runs.
    MockHost host;
    bridge_core::ScriptEdit turn;
    const std::string wanted = edit(81, 60), other = edit(81, 75);
    WriteFile(CmdPath(preferred, 81), wanted);
    const std::string answer = turn.Prepare(roots, 81);
    CHECK(answer.size() < 32 && answer == std::to_string(turn.number()) + " " + bridge_core::TextHash(wanted));
    CHECK(turn.waiting() && turn.number() != 81 && host.calls.empty());
    WriteFile(CmdPath(preferred, 81), other);
    const auto ran = turn.Run(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(ran.ok && ran.reached_fl && host.chords.size() == 1 && host.chords[0].notes[0].Note == 60);
    // Once: not by the same number, the same id, another turn or a Bridge that has just started.
    CHECK(!turn.waiting() && !turn.Run(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).had_command);
    WriteFile(CmdPath(preferred, 81), other);
    CHECK(turn.Prepare(roots, 81).empty() && turn.number() == 0 && !InTurn(host.as_host(), roots, 81).had_command);
    CHECK(host.chords.size() == 1);

    // Put there before the script asks: the hash is not the one the engine gave the script.
    WriteFile(CmdPath(preferred, 82), edit(82, 75));
    CHECK(hash(turn.Prepare(roots, 82)) != bridge_core::TextHash(edit(82, 60)));
    // The script then runs nothing: its turn ends, and so does the edit.
    const int number = turn.number();
    turn.EndTurn();
    CHECK(number != 0 && turn.number() == 0 && !turn.waiting());
    CHECK(!turn.Run(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).had_command);
    // Asking for a second edit drops the first.
    WriteFile(CmdPath(preferred, 83), edit(83, 61));
    CHECK(!turn.Prepare(roots, 82).empty() && !turn.Prepare(roots, 83).empty());
    CHECK(turn.Run(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).id == 83);
    CHECK(!turn.Run(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).had_command);
    // Kept past any turn, with no idle round in between to end it: too late.
    CHECK(!turn.Prepare(roots, 82).empty());
    std::this_thread::sleep_for(bridge_core::kMaxTurn + std::chrono::milliseconds(50));
    CHECK(!turn.Run(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).had_command);
    CHECK(host.chords.size() == 2 && !bridge_core::AlreadyConsumed(roots, 82));

    // The song changes between asking and running.
    static bridge_core::ProjectEpoch project(bridge_mock::kEpoch);
    CHECK(!turn.Prepare(roots, 82).empty());
    project.Invalidate();
    const auto switched = turn.Run(host.as_host(), 0, roots, project, bridge_core::kDefaultPPQ);
    CHECK(switched.had_command && !switched.ok && !switched.reached_fl);

    // FL asks for names while it makes the edit: the edit does not start again.
    WriteFile(CmdPath(preferred, 84), edit(84, 62));
    static bridge_core::ScriptEdit *again = &turn;
    static MockHost *fl = &host;
    static const std::vector<std::string> *folders = &roots;
    static int inside = 0;
    CHECK(!turn.Prepare(roots, 84).empty());
    bridge_core::SetHostCallTrace([](const char *phase, int, int) {
      if (std::string(phase) != "FHD_AddNotesToPR:return") return;
      ++inside;
      CHECK(!again->waiting());
      CHECK(!again->Run(fl->as_host(), 0, *folders, bridge_mock::kProject, bridge_core::kDefaultPPQ).had_command);
      CHECK(again->Prepare(*folders, 84).empty());
      // What a crash here would leave: the edit counts as unknown, and it is taken for good.
      CHECK(Contains(ReadFile(RespPath(folders->front(), 84)), "\"outcome_unknown\": true"));
    });
    CHECK(turn.Run(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).ok);
    bridge_core::SetHostCallTrace(nullptr);
    CHECK(inside == 1 && host.chords.size() == 3);
    CHECK(!Contains(ReadFile(RespPath(preferred, 84)), "outcome_unknown"));

    // Too late, no time given, and a time too far ahead.
    int id = 85;
    for (const long long at : {-1LL, 0LL, static_cast<long long>(bridge_core::kMaxEditWaitSeconds) + 60}) {
      std::string text = edit(id, 63);
      const auto from = text.find("\"expires_at\":"), to = text.find(',', from);
      text.replace(from, to - from + 1, at == 0 ? "" : "\"expires_at\":" + std::to_string(time(nullptr) + at) + ",");
      WriteFile(CmdPath(preferred, id), text);
      const auto late = InTurn(host.as_host(), roots, id);
      CHECK(late.had_command && !late.ok && !late.reached_fl);
      CHECK(Contains(ReadFile(RespPath(preferred, id++)), "came too late to run"));
    }

    // No receipt, no edit: a folder stands where the receipt is written.
    std::error_code ec;
    WriteFile(CmdPath(preferred, 88), edit(88, 64));
    std::filesystem::create_directories(std::filesystem::u8path(RespPath(preferred, 88) + ".tmp/x"), ec);
    const auto blocked = InTurn(host.as_host(), roots, 88);
    CHECK(blocked.had_command && !blocked.ok && !blocked.reached_fl && Contains(blocked.error, "receipt before dispatch"));

    // The last receipt fails: what stays on disk says unknown, and so does the outcome.
    WriteFile(CmdPath(preferred, 89), edit(89, 65));
    static std::string responses;
    responses = preferred + "/responses";
    bridge_core::SetHostCallTrace([](const char *phase, int, int) {
      if (std::string(phase) == "FHD_AddNotesToPR:return") {
        std::filesystem::rename(std::filesystem::u8path(responses), std::filesystem::u8path(responses + ".gone"));
        WriteFile(responses, "in the way");
      }
    });
    const auto lost = InTurn(host.as_host(), roots, 89);
    bridge_core::SetHostCallTrace(nullptr);
    std::filesystem::remove(std::filesystem::u8path(responses), ec);
    std::filesystem::rename(std::filesystem::u8path(responses + ".gone"), std::filesystem::u8path(responses), ec);
    CHECK(lost.reached_fl && !lost.ok && Contains(lost.error, "receipt after dispatch"));
    CHECK(Contains(ReadFile(RespPath(preferred, 89)), "\"outcome_unknown\": true"));
    WriteFile(CmdPath(preferred, 89), edit(89, 65));
    CHECK(!InTurn(host.as_host(), roots, 89).had_command);  // and no replay
    CHECK(host.chords.size() == 4);

    // A withdrawn command, and one that never was, leave nothing done and no reply.
    WriteFile(CmdPath(preferred, 92), "{\"consumed\": true, \"id\": 92}");
    for (const int gone : {92, 93}) CHECK(turn.Prepare(roots, gone).empty() && !Exists(RespPath(preferred, gone)));
    CHECK(!bridge_core::AlreadyConsumed(roots, 92));
  }

  // --- 8c. Its receipt keeps an edit from running again, however late the copy comes ----------------
  {
    const std::string command = bridge_mock::Mutation(400) +
        R"(,"op":"add_notes","args":{"ppq":96,"target":{"pattern":1,"channel":0},"notes":[{"key":61,"start":0,"length":1}]}})";
    WriteFile(CmdPath(preferred, 400), command);
    std::error_code ec;
    // The command cannot be marked as taken, and the last receipt cannot be written.
    std::filesystem::create_directory(std::filesystem::u8path(CmdPath(preferred, 400) + ".tmp"), ec);
    static std::string blocked;
    blocked = RespPath(preferred, 400) + ".tmp";
    bridge_core::SetHostCallTrace([](const char *phase, int, int) {
      std::error_code error;
      if (std::string(phase) == "FHD_AddNotesToPR:return")
        CHECK(std::filesystem::create_directory(std::filesystem::u8path(blocked), error));
    });
    MockHost host;
    CHECK(InTurn(host.as_host(), roots, 400).reached_fl && host.chords.size() == 1);
    bridge_core::SetHostCallTrace(nullptr);
    std::filesystem::remove(std::filesystem::u8path(blocked), ec);
    const std::string unknown = ReadFile(RespPath(preferred, 400));
    CHECK(Contains(unknown, "\"outcome_unknown\": true") && ReadFile(CmdPath(preferred, 400)) == command);

    // More commands than the ledger holds, over the file and as datagrams.
    for (int id = 401; id <= 401 + 2 * bridge_core::kMaxConsumedIds; ++id) {
      const std::string ping = "{\"proto\":2,\"op\":\"ping\",\"id\":" + std::to_string(id) + "}";
      if (id % 2) {
        CHECK(bridge_core::ExecuteCommand(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ, ping, nullptr).outcome.ok);
      } else {
        WriteFile(CmdPath(preferred, id), ping);
        WriteQueue(preferred, {400, id});
        CHECK(bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).id == id);
      }
    }
    const auto ledger = bridge_core::ReadConsumedIds(roots);
    CHECK(std::find(ledger.begin(), ledger.end(), 400) == ledger.end());

    // Asked for again in a new turn, by a Bridge that has just started, from the queue and as a datagram.
    CHECK(bridge_core::ScriptEdit().Prepare(roots, 400).empty() && !InTurn(host.as_host(), roots, 400).had_command);
    WriteQueue(preferred, {400});
    CHECK(!bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).had_command);
    for (const bool in_turn : {false, true}) {
      const auto again = bridge_core::ExecuteCommand(host.as_host(), 0, roots, bridge_mock::kProject,
                                                     bridge_core::kDefaultPPQ, command, nullptr, nullptr, in_turn);
      CHECK(again.duplicate && Contains(again.ack_json, "\"outcome_unknown\": true"));
    }
    CHECK(host.chords.size() == 1 && ReadFile(RespPath(preferred, 400)) == unknown);
    std::filesystem::remove(std::filesystem::u8path(CmdPath(preferred, 400) + ".tmp"), ec);

    // Late by a fraction of a second is late.
    std::string late = command;
    late.replace(late.find("\"id\":400"), 8, "\"id\":399");
    const auto now = std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
    const auto from = late.find("\"expires_at\":"), to = late.find(',', from);
    char at[64];
    snprintf(at, sizeof(at), "\"expires_at\":%.3f,", now - 0.002);
    late.replace(from, to - from + 1, at);
    WriteFile(CmdPath(preferred, 399), late);
    const auto refused = InTurn(host.as_host(), roots, 399);
    CHECK(refused.had_command && !refused.reached_fl && Contains(refused.error, "came too late to run"));
    CHECK(host.chords.size() == 1);
  }

  // --- 9. server-cancelled tombstones are skipped, not applied and not stuck --
  {
    WriteFile(CmdPath(preferred, 90), "{\"consumed\": true, \"id\": 90}");  // cancelled
    WriteFile(CmdPath(preferred, 91),
              "{\"proto\":2,\"id\":91,\"op\":\"ping\",\"args\":{}}");
    WriteQueue(preferred, {90, 91});
    MockHost host;
    bridge_core::PollOutcome out = bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(out.had_command);
    CHECK(out.id == 91);
    CHECK(!bridge_core::AlreadyConsumed(roots, 90));  // never claimed, only skipped
  }

  // --- 11. missing ppq stamp: applied with default, WARNING in the summary ----
  {
    WriteFile(CmdPath(preferred, 110),
              bridge_mock::Mutation(110) + ",\"op\":\"add_notes\",\"args\":{"
              "\"target\":{\"pattern\":1,\"channel\":0},"
              "\"notes\":[{\"key\":60,\"start\":1,\"length\":1}]}}");
    MockHost host;
    bridge_core::PollOutcome out = InTurn(host.as_host(), roots, 110);
    CHECK(out.ok);
    CHECK(host.chords.size() == 1);
    if (!host.chords.empty()) CHECK(host.chords[0].notes[0].Position == 96);
    std::string resp = ReadFile(RespPath(preferred, 110));
    CHECK(Contains(resp, "WARNING"));
    CHECK(Contains(resp, "assumed default 96"));
  }

  // --- 12. host-call breadcrumbs bracket every Dispatcher call ---------------
  // A host call that never returns leaves no crash report, no response file and
  // no stack; the ":enter" record with no matching ":return" is the ONLY
  // evidence a live retest can collect. Assert the enter/return pairs exist and
  // carry the id and note count.
  {
    bridge_core::SetHostCallTrace(RecordTrace);
    g_trace.clear();
    WriteFile(CmdPath(preferred, 120),
              bridge_mock::Mutation(120) + ",\"op\":\"add_notes\",\"args\":{"
              "\"target\":{\"pattern\":1,\"channel\":0},\"ppq\":96,"
              "\"notes\":[{\"key\":60,\"start\":0,\"length\":1},"
              "{\"key\":64,\"start\":1,\"length\":1}]}}");
    MockHost host;
    bridge_core::PollOutcome out = InTurn(host.as_host(), roots, 120);
    CHECK(out.ok);
    CHECK(g_trace.size() == 3);
    if (g_trace.size() == 3) {
      CHECK(g_trace[0] == "FHD_AddNotesToPR:enter id=120 notes=2");
      CHECK(g_trace[1] == "FHD_AddNotesToPR:return id=120 notes=2");
      CHECK(g_trace[2] == "FHD_SetDirty:return id=120 notes=2");
    }

    // A ping touches no host call, so it must leave no breadcrumb - the file is
    // "the last thing we asked FL to do", not "the last thing that happened".
    g_trace.clear();
    WriteFile(CmdPath(preferred, 121), "{\"proto\":2,\"id\":121,\"op\":\"ping\"}");
    WriteQueue(preferred, {121});
    CHECK(bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).ok);
    CHECK(g_trace.empty());

    bridge_core::SetHostCallTrace(nullptr);  // no sink installed: silent, never fatal
    g_trace.clear();
    WriteFile(CmdPath(preferred, 122),
              bridge_mock::Mutation(122) + ",\"op\":\"add_notes\",\"args\":{\"ppq\":96,"
              "\"target\":{\"pattern\":1,\"channel\":0},"
              "\"notes\":[{\"key\":60,\"start\":0,\"length\":1}]}}");
    CHECK(InTurn(host.as_host(), roots, 122).ok);
    CHECK(g_trace.empty());
  }

  // --- 13. junk queue index is ignored, never fatal ---------------------------
  {
    WriteFile(preferred + "/commands/queue.json", "{not json");
    MockHost host;
    bridge_core::PollOutcome out = bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(!out.had_command);
  }

  // --- 14. the FL 2026 host call contract (native/abi/fl_host_abi.h) ---------
  // The 2026-08-29 crash was not the payload: `clear_notes` with ZERO notes
  // died with the same three frames as a three-note chord, because FL never
  // reached the buffer. FL 2026 macOS is Free Pascal, its TFruityPlugHost is an
  // FPC class, and an FPC VMT puts 200 bytes of header in front of the first
  // declared method - so the C++ header's slot 0 is vInstanceSize, not
  // Dispatcher. This section is the offline reproduction: the mock host is
  // FPC-shaped, so a call at the wrong offset is counted rather than fatal.
  {
    CHECK(fl_abi::kFpcVmtHeaderSlots == 25);
    CHECK(fl_abi::kFpcVmtHeaderBytes == 200);
    // The header field table we step over, as decoded from FL's own VMTs: 25
    // contiguous pointer-sized slots, 0..192.
    for (std::size_t i = 0; i < fl_abi::kFpcVmtHeaderSlots; ++i) {
      CHECK(fl_abi::kFpcVmtHeader[i].offset == i * sizeof(void *));
    }
#if defined(_WIN32)
    // FL for Windows indexes from the first declared virtual (kHostVmtHeaderSlots).
    CHECK(fl_abi::kHostDispatcherOffset == 0);
    CHECK(fl_abi::HostMethodOffset(1) == 8);
#else
    CHECK(fl_abi::kHostDispatcherOffset == 200);
    CHECK(fl_abi::HostMethodOffset(0) == 200);
    CHECK(fl_abi::HostMethodOffset(1) == 208);
#endif

    // A note command reaches FL through the FPC slot.
    WriteFile(CmdPath(preferred, 140),
              bridge_mock::Mutation(140) + ",\"op\":\"add_notes\",\"args\":{"
              "\"target\":{\"pattern\":1,\"channel\":0},\"ppq\":96,"
              "\"notes\":[{\"key\":60,\"start\":0,\"length\":1}]}}");
    MockHost host;
    bridge_core::PollOutcome out =
        InTurn(host.as_host(), roots, 140);
    CHECK(out.ok);
    CHECK(host.chords.size() == 1);
    CHECK(host.set_dirty_calls == 1);
    CHECK(host.header_slot_calls() == 0);
    if (!host.chords.empty()) CHECK(host.chords[0].count == 1);
  }

  // --- 15. the static fatal-id ledger (bulkhead invariant #1) -----------------
  // The ledger moved from the deleted probe to native/abi/fl_dispatch_ledger.h so
  // the quarantine survives probe deletion. The live-confirmed fatals stay
  // quarantined by construction; the documented range is skipped whole.
  {
    CHECK(fl_dispatch::IsUnsafe(94));   // crashes FL (EAccessViolation), live-confirmed
    CHECK(fl_dispatch::IsUnsafe(99));   // hangs the tick thread, live-confirmed
    CHECK(fl_dispatch::IsUnsafe(106));  // wedges the tick, live-confirmed (issue #92)
    CHECK(fl_dispatch::IsUnsafe(17));   // FHD_AddNotesToPR: null-deref on a bare call
    CHECK(fl_dispatch::Lookup(94) != nullptr);
    CHECK(fl_dispatch::Lookup(94)->hazard == fl_dispatch::Hazard::kCrashesHost);
    CHECK(fl_dispatch::Lookup(99)->hazard == fl_dispatch::Hazard::kHangsHost);
    CHECK(fl_dispatch::Lookup(106)->hazard == fl_dispatch::Hazard::kHangsHost);
    CHECK(fl_dispatch::IsDocumented(0));
    CHECK(fl_dispatch::IsDocumented(87));
    CHECK(!fl_dispatch::IsDocumented(88));
#ifdef FLMCP_LAB_PROFILE
    CHECK(fl_dispatch::kHandledMaxId == fl_profile::kHandledMaxId);
#else
    CHECK(fl_dispatch::kHandledMaxId == 109);
#endif
    CHECK(fl_dispatch::IsBeyondDispatcher(fl_dispatch::kHandledMaxId + 1));
    CHECK(!fl_dispatch::IsBeyondDispatcher(fl_dispatch::kHandledMaxId));
  }

  // --- 16. no way in but the script's: what the lab's passes and an older engine send --------------
  {
    int id = 200;
    for (const char *op : {"wp_getters", "wp_timing", "wp_sweep", "no_such_op"}) {
      ++id;
      WriteFile(CmdPath(preferred, id), "{\"proto\":2,\"id\":" + std::to_string(id) + ",\"op\":\"" + op + "\",\"args\":{}}");
      WriteQueue(preferred, {id});
      MockHost host;
      CHECK(!bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ).ok);
      CHECK(host.calls.empty() && Contains(ReadFile(RespPath(preferred, id)), std::string("unknown op: ") + op));
      ++id;
      WriteFile(CmdPath(preferred, id), "{\"proto\":2,\"id\":" + std::to_string(id) + ",\"op\":\"" + op + "\",\"args\":{}}");
      CHECK(!InTurn(host.as_host(), roots, id).ok && host.calls.empty());
    }
  }

  // --- 20. the file name FHD_LoadInChannel reads ------------------------------
  // FL 2026 decodes Value as NUL-terminated UTF-8 on both platforms
  // (BRIDGE_FINDINGS.md, "FHD_LoadInChannel"): an earlier UTF-16 name on
  // Windows read as "C" there and loaded nothing.
  {
    const std::string path = "C:\\x\\\xC3\x9C\xF0\x9F\xA5\x81.wav";  // C:\x\<U+00DC><U+1F941>.wav
    bridge_core::ChannelFileName name = bridge_core::BuildChannelFileName(path);
    CHECK(name.error == nullptr);
    CHECK(name.bytes == std::vector<unsigned char>({'C', ':', '\\', 'x', '\\', 0xC3, 0x9C, 0xF0, 0x9F, 0xA5,
                                                    0x81, '.', 'w', 'a', 'v', 0}));
    // Each refusal names why; FL never sees a name it would read differently.
    CHECK(bridge_core::BuildChannelFileName("").error != nullptr);
    CHECK(bridge_core::BuildChannelFileName(std::string("a\0b.wav", 7)).error != nullptr);
    CHECK(bridge_core::BuildChannelFileName("bad\xC3.wav").error != nullptr);          // no continuation byte
    CHECK(bridge_core::BuildChannelFileName("bad\xC3").error != nullptr);              // cut off at the end
    CHECK(bridge_core::BuildChannelFileName("bad\xC0\xAF.wav").error != nullptr);      // overlong '/'
    CHECK(bridge_core::BuildChannelFileName("bad\xED\xA0\x80.wav").error != nullptr);  // a surrogate
    CHECK(bridge_core::BuildChannelFileName("bad\xF4\x90\x80\x80.wav").error != nullptr);  // past U+10FFFF
  }

  // --- 20b. JSON \u escapes decode to UTF-8 -----------------------------------
  // The file carrier writes commands with Python's json.dump, which escapes every
  // non-ASCII character, so a path like "C:\x\Ü🥁.wav" arrives as \u escapes.
  {
    minijson::Value doc;
    CHECK(minijson::Parse("{\"path\":\"C:\\\\x\\\\\\u00dc\\ud83e\\udd41.wav\"}", &doc));
    const minijson::Value *path = doc.Get("path");
    CHECK(path != nullptr && path->text == "C:\\x\\\xC3\x9C\xF0\x9F\xA5\x81.wav");
    minijson::Value bad;
    CHECK(!minijson::Parse("{\"p\":\"\\ud83e\"}", &bad));        // a high surrogate alone
    CHECK(!minijson::Parse("{\"p\":\"\\udd41\"}", &bad));        // a low surrogate alone
    CHECK(!minijson::Parse("{\"p\":\"\\u00g0\"}", &bad));        // not hex
    CHECK(!minijson::Parse("{\"p\":\"\\u00\"}", &bad));          // cut short
  }

  // --- 21. load_in_channel hands FL the file through FHD_LoadInChannel --------
  {
    const std::string dir = TempDir("flmcp_load");
    CHECK(!dir.empty());
    const std::string sample = dir + "/808 Kick.wav";
    WriteFile(sample, "RIFF");
    MockHost host;
    bridge_core::ExecResult loaded = bridge_core::ExecuteCommand(
        host.as_host(), 7, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ,
        bridge_mock::Mutation(301) + ",\"op\":\"load_in_channel\",\"args\":{\"path\":\"" +
            minijson::Escape(sample) + "\"}}",
        nullptr, nullptr, /*in_turn=*/true);
    CHECK(loaded.outcome.ok);
    CHECK(Contains(loaded.ack_json, "\"op\": \"load_in_channel\""));
    CHECK(Contains(loaded.ack_json, "\"request_id\": \"00000000000000000000000000000301\""));
    CHECK(host.header_slot_calls() == 0);
    CHECK(host.calls.size() == 2);  // FHD_LoadInChannel, then FHD_SetDirty
    if (host.calls.size() == 2) {
      CHECK(host.calls[0].sender == 7);
      CHECK(host.calls[0].id == FHD_LoadInChannel);
      CHECK(host.calls[0].index == 0);
      CHECK(host.calls[1].id == FHD_SetDirty);
    }
    CHECK(host.loaded_names.size() == 1);
    if (host.loaded_names.size() == 1) CHECK(host.loaded_names[0] == sample);  // FL reads the path verbatim
    CHECK(Contains(loaded.ack_json, "via FHD_LoadInChannel"));

    // load_audio_clip is the same hand-off through FHD_LoadAudioClip (playlist audio clip).
    MockHost clip_host;
    bridge_core::ExecResult clipped = bridge_core::ExecuteCommand(
        clip_host.as_host(), 7, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ,
        bridge_mock::Mutation(305) + ",\"op\":\"load_audio_clip\",\"args\":{\"path\":\"" + minijson::Escape(sample) + "\"}}",
        nullptr, nullptr, /*in_turn=*/true);
    CHECK(clipped.outcome.ok);
    CHECK(Contains(clipped.ack_json, "\"op\": \"load_audio_clip\""));
    CHECK(Contains(clipped.ack_json, "\"project_epoch\": \"" + bridge_mock::kEpoch + "\""));
    CHECK(Contains(clipped.ack_json, "via FHD_LoadAudioClip"));
    CHECK(clip_host.calls.size() == 2);  // FHD_LoadAudioClip, then FHD_SetDirty
    if (clip_host.calls.size() == 2) {
      CHECK(clip_host.calls[0].id == FHD_LoadAudioClip);
      CHECK(clip_host.calls[0].index == 0);
    }
    CHECK(clip_host.loaded_names.size() == 1);

    // A score file is loaded only with the bytes the command was made for, whenever it is replaced.
    const std::string score = dir + "/roll.FSC";
    const auto load = [&](int id, const std::string &hash) {
      return bridge_mock::Mutation(id) + ",\"op\":\"load_in_channel\",\"args\":{\"path\":\"" + minijson::Escape(score) + "\"" + hash + "}}";
    };
    const std::string wanted = ",\"hash\":\"" + bridge_core::TextHash("A") + "\"";
    const auto loads = [&](int id, const std::string &hash, const std::string &later) {
      MockHost fl;
      WriteFile(score, "A");
      WriteFile(CmdPath(preferred, id), load(id, hash));
      bridge_core::ScriptEdit turn;
      CHECK(!turn.Prepare(roots, id).empty());
      if (!later.empty()) WriteFile(score, later);
      const auto outcome = turn.Run(fl.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
      CHECK(outcome.had_command && outcome.ok == outcome.reached_fl && fl.loaded_names.size() == (outcome.ok ? 1u : 0u));
      CHECK(Contains(ReadFile(RespPath(preferred, id)), outcome.ok ? "\"ok\": true" : "The score file is not the one"));
      return outcome.ok;
    };
    CHECK(loads(310, wanted, "") && !loads(311, wanted, "B") && !loads(312, "", "") && !loads(313, ",\"hash\":5", ""));
    static std::string swapped;
    swapped = score;
    bridge_core::SetHostCallTrace([](const char *phase, int, int) {
      if (std::string(phase) == "FHD_LoadInChannel:return") WriteFile(swapped, "B");
    });
    WriteFile(score, "A");
    const auto during = bridge_core::ExecuteCommand(host.as_host(), 7, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ,
                                                    load(314, wanted), nullptr, nullptr, /*in_turn=*/true);
    bridge_core::SetHostCallTrace(nullptr);
    CHECK(during.outcome.reached_fl && !during.outcome.ok && Contains(during.ack_json, "\"outcome_unknown\": true"));

    // A stale envelope must also reject valid file loads before the host call.
    bridge_core::ProjectEpoch other;
    other.Publish();
    MockHost untouched_after_load;
    for (const auto &cmd : {
        bridge_mock::Mutation(307) + ",\"op\":\"load_audio_clip\",\"args\":{\"path\":\"" + minijson::Escape(sample) + "\"}}",
        bridge_mock::Mutation(308) + ",\"op\":\"load_in_channel\",\"args\":{\"path\":\"" + minijson::Escape(sample) + "\"}}",
    }) {
      auto denied = bridge_core::ExecuteCommand(untouched_after_load.as_host(), 7, roots, other,
                                               bridge_core::kDefaultPPQ, cmd, nullptr, nullptr, /*in_turn=*/true);
      CHECK(!denied.outcome.ok && Contains(denied.ack_json, "Unverified FL project"));
    }
    CHECK(untouched_after_load.calls.empty());

    // A missing file, a missing path, or a non-string path never reaches FL.
    const std::string refused[] = {
        bridge_mock::Mutation(302) + ",\"op\":\"load_in_channel\",\"args\":{\"path\":\"/no/such/file.wav\"}}",
        bridge_mock::Mutation(303) + ",\"op\":\"load_in_channel\",\"args\":{}}",
        bridge_mock::Mutation(304) + ",\"op\":\"load_in_channel\",\"args\":{\"path\":5}}",
        bridge_mock::Mutation(306) + ",\"op\":\"load_audio_clip\",\"args\":{\"path\":\"/no/such/file.wav\"}}",
    };
    for (const std::string &command : refused) {
      MockHost untouched;
      bridge_core::ExecResult refusal =
          bridge_core::ExecuteCommand(untouched.as_host(), 7, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ, command, nullptr,
                                      nullptr, /*in_turn=*/true);
      CHECK(!refusal.outcome.ok);
      CHECK(Contains(refusal.ack_json, "\"ok\": false"));
      CHECK(untouched.calls.empty());
    }
    std::error_code ignored;
    std::filesystem::remove_all(std::filesystem::u8path(dir), ignored);
  }

  if (g_failures == 0) {
    printf("bridge_core_test: all checks passed\n");
    return 0;
  }
  fprintf(stderr, "bridge_core_test: %d failure(s)\n", g_failures);
  return 1;
}
