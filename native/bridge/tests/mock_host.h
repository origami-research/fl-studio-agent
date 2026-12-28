// Mock TFruityPlugHost shared by bridge_core_test, bridge_udp_test and
// bridge_spool_cli.
//
// It is shaped like FL 2026's real host - an FPC object whose VMT carries a
// 200-byte header in front of Dispatcher (native/abi/fl_host_mock.h). That
// shape is the point: a mock that inherited the C++ `TFruityPlugHost` would put
// Dispatcher at vtable slot 0 and so would agree with the call that takes FL
// down. This one disagrees, and `header_slot_calls()` names the disagreement.
//
// Only Dispatcher does anything - recording FHD_AddNotesToPR payloads and
// FHD_LoadInChannel file names, and counting FHD_SetDirty. The captured chords are deep copies so assertions
// survive the caller freeing the real (flexible-array) TNotesParams.
#pragma once

#include <cstdint>
#include <ctime>
#include <vector>

#include <string>

#include "bridge_core.h"
#include "fl_host_mock.h"
#include FL_MCP_PLUGIN_API_HEADER

namespace bridge_mock {

// The mock recipient used by both native tests and the Python differential CLI.
inline const std::string kEpoch(32, 'a');
inline const bridge_core::ProjectEpoch kProject(kEpoch);

inline std::string Mutation(int id) {
  const std::string number = std::to_string(id);
  return "{\"proto\":7,\"project_epoch\":\"" + kEpoch + "\",\"request_id\":\"" +
         std::string(32 - number.size(), '0') + number + "\",\"expires_at\":" + std::to_string(time(nullptr) + 60) + ",\"id\":" + number;
}

// What Bridge::GetName does when FL's controller script asks for command `id` and then runs it.
inline bridge_core::PollOutcome InTurn(TFruityPlugHost *host, const std::vector<std::string> &roots, int id,
                                       const bridge_core::ProjectEpoch &project = kProject, std::intptr_t host_tag = 0,
                                       int ppq = bridge_core::kDefaultPPQ) {
  bridge_core::ScriptEdit edit;
  edit.Prepare(roots, id);
  return edit.Run(host, host_tag, roots, project, ppq);
}

// One host->FL dispatcher call, in Convolver's argument order.
struct HostCall {
  std::intptr_t sender = 0;
  std::intptr_t id = 0;
  std::intptr_t index = 0;
  std::intptr_t value = 0;
};

struct CapturedChord {
  int target = 0;
  int flags = 0;
  int pat_num = 0;
  int chan_num = 0;
  int count = 0;
  std::vector<TNoteParams> notes;
};

class MockHost : public fl_mock::FpcHost {
 public:
  std::vector<CapturedChord> chords;
  int set_dirty_calls = 0;
  // Each FHD_LoadInChannel file name as FL reads it. Deep copies: the Bridge
  // frees its buffer after the call.
  std::vector<std::string> loaded_names;
  int palette_count = 16;
  // The bytes FL returns for the open song's file name; null when it returns none.
  const char *project_file = nullptr;
  // Every call verbatim, so a test can assert the full argument shape and not
  // just the payload. The shape is Fruity Convolver's, read off FL 2026's own
  // shipping effect: x0=Self, x1=Sender (the plugin's HostTag, from [plug+8]),
  // x2=ID, x3=Index, x4=Value.
  std::vector<HostCall> calls;

 protected:
  std::intptr_t Dispatch(std::intptr_t sender, std::intptr_t id, std::intptr_t index,
                         std::intptr_t value) override {
    calls.push_back({sender, id, index, value});
    if (id == FHD_GetColorRGBValue && value == -1) {
      return palette_count;
    }
    if (id == FHD_GetProjectInfo && index == GPI_FileName) {
      return reinterpret_cast<std::intptr_t>(project_file);
    }
    if (id == FHD_AddNotesToPR && value != 0) {
      const TNotesParams *p = reinterpret_cast<const TNotesParams *>(value);
      CapturedChord c;
      c.target = p->Target;
      c.flags = p->Flags;
      c.pat_num = p->PatNum;
      c.chan_num = p->ChanNum;
      c.count = p->Count;
      for (int i = 0; i < p->Count; ++i) c.notes.push_back(p->NoteParams[i]);
      chords.push_back(std::move(c));
    } else if ((id == FHD_LoadInChannel || id == FHD_LoadAudioClip) && value != 0) {
      // Read as FL reads it: bytes up to the first zero (a one-byte scan on both platforms).
      const char *name = reinterpret_cast<const char *>(value);
      loaded_names.emplace_back(name);
    } else if (id == FHD_SetDirty) {
      set_dirty_calls++;
    }
    return 0;
  }
};

}  // namespace bridge_mock
