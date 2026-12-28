// Bridge core - the host-independent half of the FL MCP Bridge plugin.
//
// Everything here is pure logic over a spool directory and a TFruityPlugHost
// pointer: reading the v2 sequenced spool (commands/queue.json + one file per
// command), the shared consumed-id ledger, converting the server's musical
// wire form (beats + 0..1 levels) into the SDK's TNotesParams (PPQ ticks + FL
// level units), issuing FHD_AddNotesToPR, and writing the per-command
// response. The plugin ABI shell (bridge.cpp) owns none of this so it can be
// exercised under ASan/UBSan against a mock host with a temp spool dir, with
// no FL Studio in the loop (bridge_core_test.cpp, bridge_udp_test.cpp).
//
// The spool protocol is mcp-server/src/fl_mcp/core/carriers/spool.py (proto 2);
// the ledger makes each command apply exactly once. Commands that leave the song alone come
// over this file spool's queue or the localhost UDP transport (bridge_udp.*, docs/22), on the
// Bridge's own tick; a song-changing one is a file that FL's controller script runs through ScriptEdit.
// All go through ONE executor (ExecuteCommand) and that one ledger.
#pragma once

#include <chrono>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <mutex>
#include <optional>
#include <string>
#include <utility>
#include <vector>

// The SDK types (TFruityPlugHost, TNotesParams, ...) are anonymous-struct
// typedefs, so they cannot be forward-declared; include the header directly.
#include FL_MCP_PLUGIN_API_HEADER

#include "bridge_song_file.h"

// L2's generated capability profile (gen_layout output): version-specific
// constants + the struct-assert wall. Included here after the SDK API so a
// TU that defines FLMCP_ASSERT_STRUCTS before including this header gets the
// asserts materialized against the SDK types. Absent (pre-integration), the
// fallback constants below stand in and the tree builds in isolation.
#if __has_include("fl_profile_generated.h")
#include "fl_profile_generated.h"
#endif

#include "minijson.h"

namespace bridge_core {

// Must match mcp-server/src/fl_mcp/schemas.py SCHEMA_VERSION;
// a mismatched command is claimed and refused with an error response.
constexpr int kProtoVersion = 2;
// What a song-changing command means, published as the heartbeat's proto=. Must match
// schemas.py BRIDGE_PROTO. 6: add_notes only adds, at FL's current pattern and selected
// channel; load_in_channel carries a whole roll to replace or clear one; every Bridge file is
// in <FLMCP>/<FL process id>/; and a song-changing command runs only inside a turn of FL's
// controller script, which sets the target and checks the command first (ScriptEdit).
// 7: the Bridge counts FL's saves and names the open song's file (bridge_song_file.h), which an edit that
// overwrites notes relies on.
constexpr int kMutationProto = 7;

// One per plugin instance. Dispatcher can run on the mixer thread. It only
// retires the old epoch. The next heartbeat creates the replacement.
class ProjectEpoch {
 public:
  explicit ProjectEpoch(std::string initial = {}) : token_(std::move(initial)) {}
  void Invalidate() { invalid_.store(true); }
  std::string Publish();
  bool Matches(const std::string &token) const;

 private:
  std::atomic<bool> invalid_{false};
  mutable std::mutex mutex_;
  std::string token_;
};

// Last-resort only. Note commands carry a ppq stamp. ONE home when the generated
// profile is present (docs/27 s6), warned fallback otherwise.
#ifdef FLMCP_PROFILE_GENERATED
constexpr int kDefaultPPQ = fl_profile::kDefaultPPQ;
#else
constexpr int kDefaultPPQ = 96;
#endif
constexpr int kMaxConsumedIds = 64;   // ledger ring size; a receipt outlives it (AlreadyConsumed)
constexpr int kMaxNotesPerCommand = 5000;  // schemas.AddNotesArgs max_length
constexpr int kMaxEditWaitSeconds = 120;  // furthest ahead a song-changing command's expires_at may be
constexpr std::chrono::seconds kMaxTurn{1};

struct CaptureReceipt {
  bool ok = false;
  std::string path;
  std::uint64_t frames_written = 0;
  std::uint64_t frames_requested = 0;
  std::uint64_t drop_count = 0;
  int sample_rate = 0;
  std::string error;
};

// The ABI shell owns audio capture because only it receives Eff_Render. The
// spool executor owns its command protocol, through this narrow seam.
class CaptureControl {
 public:
  virtual ~CaptureControl() = default;
  virtual CaptureReceipt Start(double seconds, int sample_rate_hint, const std::string &root,
                               int command_id) = 0;
  virtual CaptureReceipt Stop() = 0;
  virtual CaptureReceipt StreamStart(int port) = 0;
  virtual CaptureReceipt StreamStop() = 0;
  virtual bool streaming() const = 0;
  virtual std::uint64_t stream_chunks_sent() const = 0;
  virtual std::uint64_t stream_chunks_dropped() const = 0;
  virtual int stream_sample_rate() const = 0;
};

// FL's user data folder: the "Shared data" value in
// <home>/Library/Preferences/Image-Line/reg.xml (Options > File settings), else
// <home>/Documents/Image-Line. Mirrors fl_mcp/fl/paths.py fl_user_data_dir.
// `home` must be non-null.
std::string UserDataDir(const char *home);

// The folder that holds every FL's mailbox: Settings/Piano roll scripts/FLMCP under
// `home` (FL grants writes under "Piano roll scripts" only), or a non-empty
// `spool_root`. None without a home.
std::vector<std::string> SpoolRoots(const char *home, const char *spool_root = nullptr);
// This FL's own mailbox, <spool root>/<process id>, made ready for this process. Two FLs
// that share a folder overwrite each other's heartbeat and take each other's commands.
std::vector<std::string> LiveSpoolRoots();

// Owns a malloc'd TNotesParams sized for `count` notes. Frees on destruction.
// Exposed (rather than kept internal to the apply path) so the test can inspect
// the exact bytes the Bridge would hand FHD_AddNotesToPR.
struct NotesParamsBuffer {
  TNotesParams *params = nullptr;
  std::size_t bytes = 0;
  int count = 0;
  int ppq = 0;                    // the PPQ the beat->tick conversion used
  bool used_default_ppq = false;  // true when the command carried no ppq stamp
  const char *error = nullptr;    // why params is null; a literal, never owned

  NotesParamsBuffer() = default;
  NotesParamsBuffer(NotesParamsBuffer &&other) noexcept;
  NotesParamsBuffer &operator=(NotesParamsBuffer &&other) noexcept;
  NotesParamsBuffer(const NotesParamsBuffer &) = delete;
  NotesParamsBuffer &operator=(const NotesParamsBuffer &) = delete;
  ~NotesParamsBuffer();
};

// TNoteParams.Vol is a SINGLE (0..1, FL's default note velocity is 100/128),
// not the `int` the public C++ SDK header declares. That header field is a
// transcription bug: FLEngine_x64.dylib carries its own FPC record RTTI for
// TNoteParams, and it types the field at offset 12 as Single while every other
// field matches the header exactly (BRIDGE_FINDINGS.md has the decode). Same
// four bytes, different type - so the Vol slot is read and written only
// through these two functions, never through the header's declaration.
void SetNoteVol(TNoteParams *note, float vol);
float NoteVol(const TNoteParams &note);

// Build a TNotesParams from a note command's `args` object
// ({target:{pattern,channel}, notes:[...], ppq}). `ppq_default` is used
// only when args carries no "ppq" stamp (flagged in the buffer). Conversion:
//   start/length (beats) -> Position/Length (PPQ ticks)
//   velocity 0..1        -> Vol (Single 0..1, FL default 100/128) - same scale,
//                           so this one is a clamp, not a conversion
//   pan 0..1 (0.5 centre)-> Pan (centred at 0)
//   key                  -> Note; color -> Color; Target=1 (piano roll)
// It only adds notes. A replaced or emptied roll arrives as a score file
// (load_in_channel): this struct cannot carry every setting of a note.
//
// FL WRITES AT ITS CURRENT PATTERN AND SELECTED CHANNEL, always: the server puts FL
// on the target and confirms both before it sends the command. Naming the pattern
// in PatNum makes FL switch to it, which selects the channel stored with that
// pattern and sends the notes there; ChanNum is never read (BRIDGE_FINDINGS.md,
// "How FL 2026 resolves the target").
NotesParamsBuffer BuildNotesParams(const minijson::Value &args, int ppq_default);

// --- load_in_channel: FHD_LoadInChannel (id 43) -------------------------------
// The SDK header: "send a file to the selected channel(s) (mainly for Edison),
// FileName as PChar in Value". FL reads Value as a NUL-terminated file name
// during the call, so the Bridge hands it a buffer the Bridge owns, built here
// from the command's path; a pointer never comes off the wire.
//
// FL 2026 reads that name as UTF-8 bytes on both platforms, whatever "PChar"
// suggests: its id-43 handler converts Value with a one-byte scan and code page
// 65001 on Windows (Delphi's UTF-8 decode) and with the default code page,
// UTF-8, on macOS (Free Pascal). It never reads Index, and it loads the file
// into every selected channel (BRIDGE_FINDINGS.md, "FHD_LoadInChannel").
struct ChannelFileName {
  std::vector<unsigned char> bytes;  // the UTF-8 file name, then one zero byte
  const char *error = nullptr;       // why bytes is empty; a literal, never owned
};

// Refuses an empty path, invalid UTF-8 (FL would decode a different name), and
// an embedded NUL (FL would load a truncated name).
ChannelFileName BuildChannelFileName(const std::string &utf8_path);

// Outcome of one executed command, for the caller to log / report.
struct PollOutcome {
  bool had_command = false;   // a fresh, not-yet-consumed command was found and handled
  int id = 0;
  bool ok = false;
  bool reached_fl = false;    // FL was asked to change the song
  int notes_written = 0;
  std::string op;
  std::string error;
};

// Everything the heartbeat file publishes, so the format is pure string work a
// test can pin without the plugin shell.
struct HeartbeatState {
  long long tick = 0;
  int applied = 0;
  int notes = 0;
  int pid = 0;
  long long unix_time = 0;
  int udp_port = 0;
  long long udp_dropped = 0;
  long long gui_pumps = 0;
  long long gui_pending = 0;
  int tick_on_gui = 0;
  int instances = 0;
  std::string project_epoch;
  std::optional<std::string> project_file;  // HostProjectFile, read in the same tick as the epoch
  std::optional<bridge_song_file::Report> song;  // absent while FL writes the song
  long long event_seq = 0;    // highest forwarded event seq (resync point for L3)
  long long event_dropped = 0;
  const char *abi = "probing";
  long long render_blocks = 0;
  long long render_rate = 0;
  int capture = 0;
  long long capture_frames = 0;
  int streaming = 0;
  long long stream_chunks_sent = 0;
  long long stream_chunks_dropped = 0;
  int stream_sample_rate = 0;
};

// The open song's file name as FL gives it: no folder, no .flp, "" for a song never
// saved. FL's SDK calls it a PWideChar; FL 26 returns UTF-8. None when FL returned
// anything that is not one line of UTF-8. GUI thread only.
std::optional<std::string> HostProjectFile(TFruityPlugHost *host, std::intptr_t host_tag);

// The heartbeat text, newline-terminated key=value lines. The key set and
// order are a consumed contract (L1's detect() parses proto; existing
// tools read the rest), so a test pins them.
std::string FormatHeartbeat(const HeartbeatState &state);

// --- transport seam (docs/22) ------------------------------------------------
// A carrier's job is delivery and disposal (UDP: ack datagram; file spool:
// the per-id tombstone RecordConsumed writes); ExecuteCommand owns semantics.

// One command as delivered by a transport: the command JSON verbatim, plus an
// opaque reply address the transport uses to ack (UDP: raw sockaddr bytes).
struct InboundDatagram {
  std::string payload;
  std::string reply_to;
};

// Mutex-guarded bounded FIFO between the socket thread and the tick. The socket
// thread only Pushes; the tick only Drains. On overflow the OLDEST entry is
// dropped and counted: newest commands win, a dropped command simply never
// acks (the client retransmits or falls back to the file spool), and the
// ledger keeps a retry from double-applying.
class CommandQueue {
 public:
  explicit CommandQueue(std::size_t capacity) : capacity_(capacity) {}
  void Push(InboundDatagram datagram);
  std::vector<InboundDatagram> Drain(std::size_t max_items);
  std::uint64_t dropped() const;

 private:
  mutable std::mutex mu_;
  std::deque<InboundDatagram> items_;
  std::size_t capacity_;
  std::uint64_t dropped_ = 0;
};

// Ring keyed by command id and exact request bytes, so a retransmitted
// datagram whose first ack was lost is re-acked verbatim without re-execution.
// Tick-thread only; no locking.
class ResultCache {
 public:
  explicit ResultCache(std::size_t capacity = kMaxConsumedIds, std::size_t max_request_bytes = SIZE_MAX)
      : capacity_(capacity), max_request_bytes_(max_request_bytes) {}
  const std::string *Find(int id, const std::string &request) const;
  void Put(int id, const std::string &request, std::string ack_json);

 private:
  std::size_t capacity_;
  std::size_t max_request_bytes_;
  struct Entry {
    int id;
    std::string request;
    std::string ack;
  };
  std::deque<Entry> entries_;
};

// Forensic breadcrumb around every host Dispatcher call. A host call that
// never returns (the FHD_AddNotesToPR deadlock - see bridge_gui.h) leaves no
// stack, no crash report and no response file, so the only evidence a live
// retest can collect is what we wrote just BEFORE entering FL. `phase` is
// "<op>:enter" / "<op>:return"; a checkpoint stuck on ":enter" names the exact
// host call that hung and the id it was carrying.
//
// Set once by the plugin shell at construction; null (silent) in tests that do
// not install one.
using HostCallTrace = void (*)(const char *phase, int id, int notes);
void SetHostCallTrace(HostCallTrace trace);

struct ExecResult {
  PollOutcome outcome;
  // The transport ack payload (the same SpoolResponse-shaped JSON written
  // to responses/<id>.json). Always non-empty: even malformed input gets an
  // explicit error ack.
  std::string ack_json;
  bool duplicate = false;  // id already in the ledger; nothing was executed
};

// THE executor - every carrier feeds this with the command JSON verbatim. A song-changing
// command that is not `in_turn` (ScriptEdit::Run) is claimed and refused.
//
// Before a song-changing command reaches FL, responses/<id>.json says that its outcome is unknown.
// The final receipt replaces that. So a crash, a call that never returns or a full disk leaves
// "unknown", never nothing and never an earlier success; and with no way to write a receipt the
// command does not run. The receipt is also what keeps the command from ever running again: a copy
// that comes later, by any carrier, is answered as a duplicate and leaves the receipt as it is.
// A score file must come with the TextHash of its bytes, checked right before FL reads it.
// GUI THREAD ONLY: it calls back into the host, which FL forbids from a locked
// mixer callback and which deadlocked live from the extended tick. The shell
// guarantees the thread by construction (bridge_gui.h); nothing here checks.
// Answers an ID-LESS "ping" statelessly, touching neither the ledger nor the
// filesystem nor FL (heartbeat probes must not evict real ids from the ledger
// ring; an id-carrying ping is claimed like any command, which is what prunes
// it from the queue when the server dies first). For id-carrying commands:
// claims the id in the ledger BEFORE anything else - same ordering as the
// pyscript; this is the crash-safety invariant, do not reorder - then checks
// proto, dispatches the op (add_notes via
// fl_abi::HostDispatch(host, host_tag, FHD_AddNotesToPR, ...) + FHD_SetDirty;
// load_in_channel via FHD_LoadInChannel with a ChannelFileName + FHD_SetDirty -
// see native/abi/fl_host_abi.h for why it is never `host->Dispatcher(...)`), and
// writes responses/<id>.json in the SpoolResponse shape regardless of
// carrier. Only an exact, still-current retry can reuse a cached response.
// An unknown receipt cannot prove success.
ExecResult ExecuteCommand(TFruityPlugHost *host, std::intptr_t host_tag,
                          const std::vector<std::string> &roots, const ProjectEpoch &project, int ppq_default,
                          const std::string &payload_json, ResultCache *cache,
                          CaptureControl *capture = nullptr, bool in_turn = false);

// The one way a song-changing command runs. FL's controller script asks twice in one turn, which
// holds FL's GUI thread, so no edit by hand comes between the two:
//   1. Prepare(command id) reads the command's file once and keeps that text. The answer is
//      "<number> <hash of the text>". The script compares the hash with the one the engine gave
//      it, so another command under the same id never runs.
//   2. Run() runs the kept text, once. The file is not read again.
// A script does both within milliseconds, so an edit it kept for longer never runs: the turn that
// checked the target is over. GUI thread only.
class ScriptEdit {
 public:
  // "" when there is no such command, it was withdrawn or it has run. Replaces an edit that is
  // still waiting to run.
  std::string Prepare(const std::vector<std::string> &roots, int id);
  // No outcome (had_command false) unless an edit waits to run.
  PollOutcome Run(TFruityPlugHost *host, std::intptr_t host_tag, const std::vector<std::string> &roots,
                  const ProjectEpoch &project, int ppq_default);
  // The script's turn is over: an edit it prepared and did not run never runs.
  void EndTurn();

  // The number in the last answer; 0 before one. It stays after the run, so the script can ask
  // about that edit.
  int number() const { return number_; }
  bool waiting() const { return waiting_; }

 private:
  bool waiting_ = false;
  int number_ = 0;
  std::string text_;
  std::chrono::steady_clock::time_point prepared_;
};

// FNV-1a, 64 bits, as 16 hex digits: of a command's text, or a score file's bytes. Must match the
// engine's edit_hash.
std::string TextHash(const std::string &text);

// The file-spool carrier: consume the lowest-id fresh command listed in any
// root's commands/queue.json (not in the ledger, file readable and not a
// tombstone - a tombstoned or unreadable id is skipped, never blocking the
// ids behind it) and feed it to ExecuteCommand. Applies at most one command
// per call; the next tick picks up the next. The queue index itself is never
// rewritten here - the server owns it (spool.py drops settled ids). Host may
// be null only in tests that pass a mock; a real null host yields ok=false.
PollOutcome PollOnce(TFruityPlugHost *host, std::intptr_t host_tag,
                     const std::vector<std::string> &roots, const ProjectEpoch &project, int ppq_default,
                     ResultCache *cache = nullptr, CaptureControl *capture = nullptr);

// --- spool primitives, exposed for tests -------------------------------------
std::vector<int> QueueIds(const std::vector<std::string> &roots);  // sorted, deduped
std::vector<int> ReadConsumedIds(const std::vector<std::string> &roots);
// Whether the command was taken: it is in the ledger, or it has a receipt. The ledger forgets its
// oldest ids; a receipt stays for as long as this FL runs.
bool AlreadyConsumed(const std::vector<std::string> &roots, int id);
int RecordConsumed(const std::vector<std::string> &roots, int id);  // returns #roots that accepted

}  // namespace bridge_core
