// What an engine from another release sends, put straight into this Bridge's receive path.
// The song's identity and the request's are right, so only the message itself is wrong.
//
// captured/ holds the exact bytes two older engines put on each carrier to replace a roll:
// 0.1.52 (protocol 3) and commit 32b0ecb5 (protocol 4). A Bridge that ran them would add the
// notes to the ones already there and answer that it worked.
#pragma once

#include <array>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <string>
#include <vector>

#include "mock_host.h"

namespace protocol_cases {

// position, length, key, velocity, pan, color, then what add_notes cannot carry: slide,
// portamento, fine pitch, release, cutoff, resonance, group, muted, repeats.
using Note = std::array<int, 15>;

// A host that keeps a roll: FHD_AddNotesToPR adds to it, FHD_LoadInChannel replaces it with
// the file's notes (plain numbers here; FL's own score format is tested on the engine side),
// and Undo takes back the last of either.
class RollHost : public bridge_mock::MockHost {
 public:
  std::vector<Note> roll = {{0, 96, 60, 70, 20, 5, 1, 1, 90, 30, 40, 90, 1, 1, 3},
                            {96, 48, 64, 100, 64, 0, 0, 0, 120, 64, 128, 128, 1, 0, 0}};
  void Undo() {
    roll = history_.back();
    history_.pop_back();
  }

 protected:
  std::intptr_t Dispatch(std::intptr_t sender, std::intptr_t id, std::intptr_t index, std::intptr_t value) override {
    const auto answer = MockHost::Dispatch(sender, id, index, value);
    if (id == FHD_AddNotesToPR) {
      history_.push_back(roll);
      for (const TNoteParams &n : chords.back().notes) roll.push_back({n.Position, n.Length, n.Note});
    } else if (id == FHD_LoadInChannel) {
      history_.push_back(roll);
      roll.clear();
      std::ifstream file(std::filesystem::u8path(loaded_names.back()));
      for (Note n; file >> n[0];) {
        for (std::size_t i = 1; i < n.size(); ++i) file >> n[i];
        roll.push_back(n);
      }
    }
    return answer;
  }

 private:
  std::vector<std::vector<Note>> history_;
};

inline std::string Captured(const std::string &name) {
  std::ifstream file(std::filesystem::u8path(__FILE__).parent_path() / "captured" / name, std::ios::binary);
  return {std::istreambuf_iterator<char>(file), {}};
}

// Gives one message to the Bridge and returns the Bridge's reply.
using Deliver = std::function<std::string(RollHost &, const std::string &payload)>;

// Runs every case over one carrier, prints a line for each and returns how many failed.
// `in_turn` gives the message as FL's controller script does, the one way an edit can run.
inline int Run(const std::string &carrier, const std::string &score, const Deliver &deliver, const Deliver &in_turn) {
  int failures = 0;
  const auto report = [&](bool passed, const std::string &what, const std::string &reply) {
    printf("%s %s, %s\n", passed ? "PASS" : "FAIL", carrier.c_str(), what.c_str());
    if (!passed) printf("     reply: %s\n", reply.c_str());
    failures += passed ? 0 : 1;
  };
  const std::string target = R"("target":{"pattern":1,"channel":0},"ppq":96,"notes":[{"key":72,"start":0,"length":1}])";
  const std::string add = R"(,"op":"add_notes","args":{)";
  const struct {
    std::string what, payload, refusal;
  } refused[] = {
      {"protocol 4 replace from 32b0ecb5", Captured("engine-32b0ecb5-" + carrier + ".json"),
       "protocol mismatch: add_notes requires v7"},
      {"protocol 3 replace from 0.1.52", Captured("engine-0.1.52-" + carrier + ".json"),
       "protocol mismatch: add_notes requires v7"},
      {"protocol 7 add_notes with a mode", bridge_mock::Mutation(9001) + add + R"("mode":"replace",)" + target + "}}",
       "add_notes runs only when FL's controller script asks for it"},
      {"protocol 7 add_notes with another unknown argument",
       bridge_mock::Mutation(9002) + add + R"("clear":true,)" + target + "}}",
       "add_notes runs only when FL's controller script asks for it"},
      {"protocol 7 add_notes outside the script's turn", bridge_mock::Mutation(9004) + add + target + "}}",
       "add_notes runs only when FL's controller script asks for it"},
  };
  const auto refuses = [&](const Deliver &way, const std::string &what, const std::string &payload, const std::string &why) {
    RollHost host;
    const auto before = host.roll;
    const std::string reply = way(host, payload);
    const bool passed = !payload.empty() && reply.find("\"ok\": false") != std::string::npos &&
                        reply.find(why) != std::string::npos && host.calls.empty() && host.roll == before;
    report(passed, "B refused, FL not called, notes unchanged: " + what + " (" + std::to_string(before.size()) + " notes, then " +
                       std::to_string(host.roll.size()) + ")", reply);
  };
  for (const auto &c : refused) refuses(deliver, c.what, c.payload, c.refusal);
  refuses(in_turn, "a mode, in the script's turn", bridge_mock::Mutation(9005) + add + R"("mode":"replace",)" + target + "}}",
          "add_notes does not take 'mode'");
  refuses(in_turn, "another unknown argument, in the script's turn",
          bridge_mock::Mutation(9006) + add + R"("clear":true,)" + target + "}}", "add_notes does not take 'clear'");

  // The same receiver takes what it should: a whole roll, and FL's undo brings every setting back.
  RollHost host;
  const auto before = host.roll;
  auto wanted = before;
  wanted[1][2] = 65;
  {
    std::ofstream file(std::filesystem::u8path(score));  // `score` has no backslash: it goes into JSON
    for (const Note &n : wanted) {
      for (int value : n) file << value << ' ';
    }
  }
  std::ifstream written(std::filesystem::u8path(score), std::ios::binary);
  const std::string bytes{std::istreambuf_iterator<char>(written), {}};
  const std::string reply = in_turn(host, bridge_mock::Mutation(9003) + R"(,"op":"load_in_channel","args":{"path":")" +
                                              score + R"(","hash":")" + bridge_core::TextHash(bytes) + "\"}}");
  report(reply.find("\"ok\": true") != std::string::npos && host.roll == wanted, "control: matched whole-roll replace", reply);
  if (host.roll != before) host.Undo();
  report(host.roll == before, "control: undo brings back every note setting", reply);
  return failures;
}

}  // namespace protocol_cases
