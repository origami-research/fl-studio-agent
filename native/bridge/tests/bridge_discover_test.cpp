// The lab's wp_* discovery passes, run by the executor against a mock host. Only this test and a
// Bridge built with FL_LAB_DISCOVERY compile them. Built with ASan+UBSan.
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "bridge_core.h"
#include "bridge_discover.h"
#include "mock_host.h"

using bridge_mock::MockHost;

static int g_failures = 0;
#define CHECK(cond)                                                   \
  do {                                                                \
    if (!(cond)) {                                                    \
      fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      g_failures++;                                                   \
    }                                                                 \
  } while (0)

static std::string ReadFile(const std::string &path) {
  std::ifstream file(path, std::ios::binary);
  std::ostringstream text;
  text << file.rdbuf();
  return text.str();
}
static void WriteFile(const std::string &path, const std::string &text) { std::ofstream(path, std::ios::binary) << text; }
static bool Contains(const std::string &text, const std::string &part) { return text.find(part) != std::string::npos; }
static std::string Numbered(const std::string &folder, int id) {
  char name[32];
  snprintf(name, sizeof(name), "/%06d.json", id);
  return folder + name;
}
static std::string CmdPath(const std::string &root, int id) { return Numbered(root + "/commands", id); }
static std::string RespPath(const std::string &root, int id) { return Numbered(root + "/responses", id); }
static void WriteQueue(const std::string &root, const std::vector<int> &ids) {
  std::string text = "{\"proto\": 2, \"ids\": [";
  for (std::size_t i = 0; i < ids.size(); ++i) text += (i ? ", " : "") + std::to_string(ids[i]);
  WriteFile(root + "/commands/queue.json", text + "]}");
}

int main() {
  char folder[] = "/tmp/bridge_discover_XXXXXX";
  if (mkdtemp(folder) == nullptr) return 1;
  const std::string preferred = folder;
  const std::vector<std::string> roots = {preferred};
  std::filesystem::create_directories(preferred + "/commands");
  std::filesystem::create_directories(preferred + "/responses");

  // --- 1. wp_sweep rides the executor: claimed once, ledger-skipped ----------
  // The probe's blind sweep, folded into the Bridge as a discovery op. It skips
  // the documented range and every ledger fatal by construction, dispatches only
  // undocumented ids, and rides the same claim-before-execute + response path as
  // a note write.
  {
    WriteFile(CmdPath(preferred, 200),
              "{\"proto\":2,\"id\":200,\"op\":\"wp_sweep\",\"args\":{\"start\":88,\"end\":109}}");
    WriteQueue(preferred, {200});
    MockHost host;
    bridge_core::PollOutcome out =
        bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(out.had_command);
    CHECK(out.ok);
    CHECK(bridge_core::AlreadyConsumed(roots, 200));  // claimed: a crash cannot replay it
    // 88..109 is 22 ids; 94, 99 and 106 are ledger-skipped, so 19 reach the host.
    CHECK(host.calls.size() == 19);
    std::string resp = ReadFile(RespPath(preferred, 200));
    CHECK(Contains(resp, "\"result\":"));
    CHECK(Contains(resp, "\"pass\": \"sweep\""));
    CHECK(Contains(resp, "\"id\": 94, \"skipped\": \"crashes_host\""));
    CHECK(Contains(resp, "\"id\": 99, \"skipped\": \"hangs_host\""));
    CHECK(Contains(resp, "\"id\": 106, \"skipped\": \"hangs_host\""));
    CHECK(Contains(resp, "\"id\": 88, \"ret\": 0"));  // a dispatched undocumented id
  }

  // --- 2. wp_sweep with an explicit `ids` list probes exactly those ----------
  // map_align emits the genuinely-new unknowns; the sweep consumes that list
  // instead of a blind range. The same skip predicate still gates every id, so
  // a documented or ledger-fatal id in the list is skipped by construction.
  {
    WriteFile(CmdPath(preferred, 204),
              "{\"proto\":2,\"id\":204,\"op\":\"wp_sweep\",\"args\":{\"ids\":[88,90,106,17]}}");
    WriteQueue(preferred, {204});
    MockHost host;
    bridge_core::PollOutcome out =
        bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(out.ok);
    // 88 and 90 dispatch; 106 is ledger-skipped; 17 is documented-skipped.
    CHECK(host.calls.size() == 2);
    std::string resp = ReadFile(RespPath(preferred, 204));
    CHECK(Contains(resp, "\"id\": 88, \"ret\": 0"));
    CHECK(Contains(resp, "\"id\": 90, \"ret\": 0"));
    CHECK(Contains(resp, "\"id\": 106, \"skipped\": \"hangs_host\""));
    CHECK(Contains(resp, "\"id\": 17, \"skipped\": \"null_deref\""));
  }

  // --- 3. wp_getters calls the curated safe getters via the FPC slot ---------
  {
    WriteFile(CmdPath(preferred, 201), "{\"proto\":2,\"id\":201,\"op\":\"wp_getters\"}");
    WriteQueue(preferred, {201});
    MockHost host;
    bridge_core::PollOutcome out =
        bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(out.ok);
    CHECK(host.calls.size() == bridge_discover::Getters().size());  // every getter dispatched
    CHECK(host.header_slot_calls() == 0);  // through VMT+200, never slot 0
    std::string resp = ReadFile(RespPath(preferred, 201));
    CHECK(Contains(resp, "\"pass\": \"getters\""));
    CHECK(Contains(resp, "FHD_GetMixingTime[ticks]"));
  }

  // --- 4. a crash a prior command left in flight is quarantined, not re-run --
  // The probe's crash-safety, kept: a durable in-flight checkpoint an earlier
  // command never cleared (FL died mid-call) is read by the next wp op, which
  // quarantines that id and skips it - so a crash STRICTLY advances discovery.
  {
    WriteFile(preferred + "/wp_inflight.txt", "pass=sweep\nid=95\n");
    WriteFile(CmdPath(preferred, 203),
              "{\"proto\":2,\"id\":203,\"op\":\"wp_sweep\",\"args\":{\"start\":88,\"end\":109}}");
    WriteQueue(preferred, {203});
    MockHost host;
    bridge_core::PollOutcome out =
        bridge_core::PollOnce(host.as_host(), 0, roots, bridge_mock::kProject, bridge_core::kDefaultPPQ);
    CHECK(out.ok);
    CHECK(Contains(ReadFile(preferred + "/wp_quarantine.txt"), "95"));
    std::string resp = ReadFile(RespPath(preferred, 203));
    CHECK(Contains(resp, "\"recovered_crasher\": 95"));
    CHECK(Contains(resp, "\"id\": 95, \"skipped\": \"quarantined\""));
    // 88..109 minus 94, 99, 106 (ledger) and now 95 (quarantined) -> 18 host calls.
    CHECK(host.calls.size() == 18);
  }

  std::filesystem::remove_all(preferred);
  if (g_failures == 0) printf("bridge_discover_test: all checks passed\n");
  return g_failures == 0 ? 0 : 1;
}
