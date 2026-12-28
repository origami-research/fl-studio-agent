// When L2's generated profile is present, ITS struct-assert wall (pinned from
// FL's own record RTTI by the scraper) replaces the hand-written wall below.
// This TU materializes it: FLMCP_ASSERT_STRUCTS must be defined before the
// first include of fl_profile_generated.h, which bridge_core.h performs right
// after the SDK plugin API header.
#if __has_include("fl_profile_generated.h")
#define FLMCP_ASSERT_STRUCTS 1
#endif

#include "bridge_core.h"

#if defined(_WIN32)
#include <windows.h>
#else
#include <signal.h>
#include <unistd.h>
#endif

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <random>
#include <set>
#include <system_error>

#if defined(FLMCP_LAB_DISCOVERY)
#include "bridge_discover.h"
#endif
#include "bridge_files.h"
#include "fl_host_abi.h"
#include FL_MCP_PLUGIN_API_HEADER

#if defined(FLMCP_LAB_PROFILE) && !defined(FLMCP_PROFILE_GENERATED)
#error "Lab builds require a measured profile"
#endif
#if defined(FLMCP_PROFILE_GENERATED) && defined(__APPLE__)
static_assert(fl_profile::kVmtFirstMethodOffset == fl_abi::kHostDispatcherOffset,
              "The measured host method table changed. Review the native adapter.");
#endif

namespace bridge_core {

namespace {

std::string Join(const std::string &dir, const char *name) { return dir + "/" + name; }

// The server's zero-padded per-command file name (spool.py f"{id:06d}.json").
std::string CommandName(int id) {
  char name[32];
  snprintf(name, sizeof(name), "%06d.json", id);
  return name;
}

bool ReadFile(const std::string &path, std::string *out) {
  FILE *f = bridge_files::Open(path, "rb");
  if (f == nullptr) return false;
  out->clear();
  char buffer[4096];
  size_t n;
  while ((n = fread(buffer, 1, sizeof(buffer), f)) > 0) out->append(buffer, n);
  fclose(f);
  return true;
}

// Pending ids listed by any root's queue index. The queue - never a directory
// listing - is the discovery mechanism.
bool ReadQueue(const std::string &root, std::vector<int> *out) {
  std::string text;
  if (!ReadFile(Join(root, "commands/queue.json"), &text)) return false;
  minijson::Value doc;
  if (!minijson::Parse(text.c_str(), &doc)) return false;
  const minijson::Value *list = doc.Get("ids");
  if (list == nullptr || list->type != minijson::Type::Array) return false;
  for (const minijson::Value &item : list->array) {
    if (item.type == minijson::Type::Number) out->push_back(static_cast<int>(item.number));
  }
  return true;
}

// First readable non-tombstone copy of the command across roots (the mirrored
// copies are equivalent; a tombstone anywhere means settled only when no root
// still holds the real command).
// Returns the raw text so the executor receives the command JSON verbatim,
// exactly as the UDP carrier delivers it.
bool ReadCommand(const std::vector<std::string> &roots, int id, std::string *out_text) {
  for (const std::string &root : roots) {
    std::string text;
    if (!ReadFile(Join(root, ("commands/" + CommandName(id)).c_str()), &text)) continue;
    minijson::Value parsed;
    if (text.find('\0') != std::string::npos || !minijson::Parse(text.c_str(), &parsed)) continue;
    if (parsed.type != minijson::Type::Object || parsed.Num("id", 0) != id) continue;
    const minijson::Value *op = parsed.Get("op");
    if (op == nullptr || op->type != minijson::Type::String) continue;  // tombstone
    *out_text = text;
    return true;
  }
  return false;
}

// Whether a root took it.
bool WriteResponse(const std::vector<std::string> &roots, int id, const std::string &json) {
  bool written = false;
  for (const std::string &root : roots) {
    // The server mkdirs responses/ at Spool construction; recreate it here so a
    // half-provisioned root still gets its mirror copy (native code, no sandbox).
    bridge_files::MakeDirectory(Join(root, "responses"));
    if (bridge_files::Replace(Join(root, ("responses/" + CommandName(id)).c_str()), json)) written = true;
  }
  return written;
}

bool Contains(const std::vector<int> &ids, int id) {
  return std::find(ids.begin(), ids.end(), id) != ids.end();
}

bool IsMutation(const std::string &op) {
  return op == "add_notes" || op == "load_in_channel" || op == "load_audio_clip";
}

// Whether FL's script still has time to run a command the engine wrote. A command with no end
// would wait in its file for any later turn.
bool InTime(double expires_at) {
  const double left =
      expires_at - std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
  return left > 0 && left <= kMaxEditWaitSeconds;
}

bool IsToken(const std::string &token) {
  return token.size() == 32 && token.find_first_not_of("0123456789abcdef") == std::string::npos;
}

// SpoolResponse.op is a closed literal in schemas.py; an unexpected string
// would fail the server's validation, so anything else is reported as op-less.
bool IsKnownOp(const std::string &op) {
  return IsMutation(op) || op == "ping" || op == "capture_start" || op == "capture_stop" || op == "stream_start" || op == "stream_stop";
}

// The first argument of a song-changing command that this Bridge would not act on, else "".
// Ignoring one would edit the song in a way the sender did not ask for and answer ok.
std::string UnknownArgument(const std::string &op, const minijson::Value *args) {
  if (args == nullptr) return "";
  const auto unknown = [](const minijson::Value &object, const std::set<std::string> &known) {
    for (const auto &field : object.object) {
      if (known.count(field.first) == 0) return field.first;
    }
    return std::string();
  };
  if (op != "add_notes") return unknown(*args, {"path", "hash"});
  std::string name = unknown(*args, {"target", "notes", "ppq"});
  const minijson::Value *notes = args->Get("notes");
  if (notes == nullptr) return name;
  for (const minijson::Value &note : notes->array) {
    if (name.empty()) name = unknown(note, {"key", "start", "length", "velocity", "pan", "color"});
  }
  return name;
}

// A regular file at a UTF-8 path. FL may raise a dialog for a name it cannot
// open, and a dialog stalls the GUI thread every command runs on, so a missing
// file is refused before FL sees it.
bool IsRegularFile(const std::string &utf8_path) {
  std::error_code error;
  return std::filesystem::is_regular_file(std::filesystem::u8path(utf8_path), error) && !error;
}

// An FL score file, at a valid UTF-8 path. The engine writes it for one edit, unlike a sample,
// which FL keeps using from the user's own folder.
bool IsScore(const std::string &utf8_path) {
  std::string end = std::filesystem::u8path(utf8_path).extension().u8string();
  for (char &c : end) c = c >= 'A' && c <= 'Z' ? static_cast<char>(c - 'A' + 'a') : c;
  return end == ".fsc";
}

// Decode one UTF-8 code point at text[*at], advancing *at. False on any
// malformed, overlong, surrogate or out-of-range sequence.
bool NextCodePoint(const std::string &text, std::size_t *at, std::uint32_t *out) {
  const auto byte = [&](std::size_t i) { return static_cast<unsigned char>(text[i]); };
  const unsigned char lead = byte(*at);
  int extra = 0;
  std::uint32_t cp = 0;
  if (lead < 0x80) {
    cp = lead;
  } else if ((lead & 0xE0) == 0xC0) {
    extra = 1;
    cp = lead & 0x1F;
  } else if ((lead & 0xF0) == 0xE0) {
    extra = 2;
    cp = lead & 0x0F;
  } else if ((lead & 0xF8) == 0xF0) {
    extra = 3;
    cp = lead & 0x07;
  } else {
    return false;
  }
  if (*at + extra >= text.size()) return false;  // a truncated sequence
  for (int i = 1; i <= extra; ++i) {
    const unsigned char next = byte(*at + i);
    if ((next & 0xC0) != 0x80) return false;
    cp = (cp << 6) | (next & 0x3F);
  }
  static const std::uint32_t kMinimum[] = {0, 0x80, 0x800, 0x10000};
  if (cp < kMinimum[extra] || cp > 0x10FFFF || (cp >= 0xD800 && cp <= 0xDFFF)) return false;
  *at += extra + 1;
  *out = cp;
  return true;
}

HostCallTrace g_host_call_trace = nullptr;

void Trace(const char *phase, int id, int notes) {
  if (g_host_call_trace != nullptr) g_host_call_trace(phase, id, notes);
}

}  // namespace

void SetHostCallTrace(HostCallTrace trace) { g_host_call_trace = trace; }

std::string ProjectEpoch::Publish() {
  std::lock_guard<std::mutex> guard(mutex_);
  if (invalid_.exchange(false)) token_.clear();
  if (token_.empty()) {
    try {
      std::random_device source;
      std::uniform_int_distribution<int> nibble(0, 15);
      std::string next(32, '0');
      for (char &c : next) c = "0123456789abcdef"[nibble(source)];
      token_ = std::move(next);
    } catch (...) {
      // Keep liveness visible but never authorize edits without a fresh epoch.
      return {};
    }
  }
  return invalid_.load() ? std::string{} : token_;
}

bool ProjectEpoch::Matches(const std::string &token) const {
  std::lock_guard<std::mutex> guard(mutex_);
  return !token.empty() && token == token_ && !invalid_.load();
}

namespace {
// UTF-8 that a heartbeat line can hold.
bool IsOneLine(const std::string &text) {
  for (std::size_t at = 0; at < text.size();) {
    std::uint32_t point = 0;
    if (!NextCodePoint(text, &at, &point) || point < 0x20 || point == 0x7F) return false;
  }
  return true;
}
}  // namespace

std::optional<std::string> HostProjectFile(TFruityPlugHost *host, std::intptr_t host_tag) {
  constexpr std::size_t kLongestName = 1024;  // file systems stop at 255 characters
  const auto *raw = reinterpret_cast<const char *>(
      fl_abi::HostDispatch(host, host_tag, FHD_GetProjectInfo, GPI_FileName, 0));
  if (raw == nullptr) return std::nullopt;
  // FL reuses the buffer, so copy it before anything else can call the host.
  std::string name;
  while (name.size() < kLongestName && raw[name.size()] != '\0') name += raw[name.size()];
  if (name.size() == kLongestName || !IsOneLine(name)) return std::nullopt;
  return name;
}

std::string FormatHeartbeat(const HeartbeatState &s) {
  // Fixed key set and order: the first block is the historical heartbeat the
  // existing tools read; proto is what L1's detect() matches.
  std::string out;
  out += "tick=" + std::to_string(s.tick) + "\n";
  out += "applied=" + std::to_string(s.applied) + "\n";
  out += "notes=" + std::to_string(s.notes) + "\n";
  out += "pid=" + std::to_string(s.pid) + "\n";
  out += "unix_time=" + std::to_string(s.unix_time) + "\n";
  out += "backend=bridge\n";
  out += "udp_port=" + std::to_string(s.udp_port) + "\n";
  out += "udp_dropped=" + std::to_string(s.udp_dropped) + "\n";
  out += "gui_pumps=" + std::to_string(s.gui_pumps) + "\n";
  out += "gui_pending=" + std::to_string(s.gui_pending) + "\n";
  out += "tick_on_gui=" + std::to_string(s.tick_on_gui) + "\n";
  out += "instances=" + std::to_string(s.instances) + "\n";
  out += "proto=" + std::to_string(kMutationProto) + "\n";
  if (IsToken(s.project_epoch)) out += "project_epoch=" + s.project_epoch + "\n";
  if (s.project_file) out += "project_file=" + *s.project_file + "\n";
  if (s.song) {
    out += "saves=" + s.song->saves + "\n";
    if (!s.song->path.empty() && IsOneLine(s.song->path)) {
      out += "song_file=" + s.song->path + "\n";
      out += "song_size=" + std::to_string(s.song->stamp.size) + "\n";
      out += "song_modified_ns=" + std::to_string(s.song->stamp.modified_ns) + "\n";
    }
  }
  out += "event_seq=" + std::to_string(s.event_seq) + "\n";
  out += "event_dropped=" + std::to_string(s.event_dropped) + "\n";
  out += std::string("abi=") + s.abi + "\n";
  out += "render_blocks=" + std::to_string(s.render_blocks) + "\n";
  out += "render_rate=" + std::to_string(s.render_rate) + "\n";
  out += "capture=" + std::to_string(s.capture) + "\n";
  out += "capture_frames=" + std::to_string(s.capture_frames) + "\n";
  out += "streaming=" + std::to_string(s.streaming) + "\n";
  out += "stream_chunks_sent=" + std::to_string(s.stream_chunks_sent) + "\n";
  out += "stream_chunks_dropped=" + std::to_string(s.stream_chunks_dropped) + "\n";
  out += "stream_sample_rate=" + std::to_string(s.stream_sample_rate) + "\n";
  return out;
}

std::string TrimUserDataValue(std::string value) {
  while (!value.empty() &&
         (value.back() == '/' || value.back() == '\\' || std::isspace(static_cast<unsigned char>(value.back())))) {
    value.pop_back();
  }
  const size_t lead = value.find_first_not_of(" \t\r\n");
  if (lead == std::string::npos) return "";
  return value.substr(lead);
}

std::string XmlUserDataValue(std::string value) {
  // Unescape standard XML entities from reg.xml Shared data paths.
  const struct {
    const char *entity;
    const char *plain;
  } kEntities[] = {{"&quot;", "\""}, {"&apos;", "'"}, {"&lt;", "<"}, {"&gt;", ">"}, {"&amp;", "&"}};
  for (const auto &item : kEntities) {
    size_t pos = 0;
    const size_t elen = std::strlen(item.entity);
    const size_t plen = std::strlen(item.plain);
    while ((pos = value.find(item.entity, pos)) != std::string::npos) {
      value.replace(pos, elen, item.plain);
      pos += plen;
    }
  }
  return TrimUserDataValue(value);
}

bool DirExistsUtf8(const std::string &utf8_path) {
  if (utf8_path.empty()) return false;
  std::error_code ec;
  return std::filesystem::is_directory(bridge_files::Native(utf8_path), ec) && !ec;
}

#if defined(_WIN32)
// A missing value permits discovery. A registry read failure does not.
bool WindowsRegistrySharedDataDir(std::string *dir) {
  std::vector<wchar_t> buffer(32768);
  DWORD bytes = static_cast<DWORD>(buffer.size() * sizeof(wchar_t));
  const LONG rc = RegGetValueW(HKEY_CURRENT_USER, L"Software\\Image-Line\\Shared\\Paths", L"Shared data",
                               RRF_RT_REG_SZ | RRF_RT_REG_EXPAND_SZ | RRF_NOEXPAND, nullptr, buffer.data(), &bytes);
  if (rc == ERROR_FILE_NOT_FOUND || rc == ERROR_PATH_NOT_FOUND) return true;
  if (rc != ERROR_SUCCESS || bytes % sizeof(wchar_t)) return false;
  *dir = TrimUserDataValue(std::filesystem::path(buffer.data()).u8string());
  return true;
}
#endif

// Select the same primary Settings tree as fl_settings_dirs() and Desktop.
// A configured library is exclusive, including when its disk is offline.
// An empty cloud path selects the macOS defaults. Inputs are injectable so
// both platform orders can be tested without changing the user's registry.
std::string SelectUserDataDir(const std::string &home, const std::string &registry, const std::string &cloud) {
  if (!registry.empty()) return registry;
  std::string xml;
  if (ReadFile(home + "/Library/Preferences/Image-Line/reg.xml", &xml)) {
    const std::string open = "<Value Name=\"Shared data\"";
    const size_t at = xml.find(open);
    if (at != std::string::npos) {
      const size_t start = xml.find('>', at);
      const size_t end = start == std::string::npos ? start : xml.find('<', start);
      if (end == std::string::npos || xml.compare(end, 8, "</Value>") != 0) return "";
      const std::string cleaned = XmlUserDataValue(xml.substr(start + 1, end - start - 1));
      if (!cleaned.empty()) return cleaned;
    }
  }
  const std::string documents = home + "/Documents/Image-Line";
  if (!cloud.empty()) {
    const std::string redirected = cloud + "/Documents/Image-Line";
    if (DirExistsUtf8(redirected + "/FL Studio/Settings")) return redirected;
  } else if (!DirExistsUtf8(documents + "/FL Studio/Settings")) {
    const std::string alternate = home + "/Image-Line";
    if (DirExistsUtf8(alternate + "/FL Studio/Settings")) return alternate;
  }
  // Offline spool tools can request a path before creating the Settings tree.
  return documents;
}

std::string UserDataDir(const char *home) {
  if (home == nullptr || !*home) return "";
  const std::string home_str(home);
#if defined(_WIN32)
  const auto profile = bridge_files::Environment("USERPROFILE");
  const bool live = home_str == (profile.empty() ? bridge_files::Environment("HOME") : profile);
  std::string registry;
  if (live && !WindowsRegistrySharedDataDir(&registry)) return "";
  const auto cloud = live ? bridge_files::Environment("ONEDRIVE") : "";
  return SelectUserDataDir(home_str, registry, cloud.empty() ? home_str + "/OneDrive" : cloud);
#else
  return SelectUserDataDir(home_str, "", "");
#endif
}

static std::vector<std::string> SettingsSpools(const std::string &user_data) {
  if (user_data.empty()) return {};
  return {user_data + "/FL Studio/Settings/Piano roll scripts/FLMCP"};
}

std::vector<std::string> SpoolRoots(const char *home, const char *spool_root) {
  if (spool_root != nullptr && *spool_root) return {spool_root};
  return SettingsSpools(UserDataDir(home));
}

static std::vector<std::string> SharedSpoolRoots() {
  const auto root = bridge_files::Environment("FLMCP_SPOOL_ROOT");
  if (!root.empty()) return {root};
  // Match Python's Path.home() on Windows even if a shell also set HOME.
#if defined(_WIN32)
  auto home = bridge_files::Environment("USERPROFILE");
  if (home.empty()) home = bridge_files::Environment("HOME");
#else
  auto home = bridge_files::Environment("HOME");
#endif
  const auto selected = UserDataDir(home.c_str());
  if (selected.empty() || !DirExistsUtf8(selected + "/FL Studio/Settings")) return {};
  return SettingsSpools(selected);
}

static bool ProcessRunning(long pid) {
#if defined(_WIN32)
  HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, static_cast<DWORD>(pid));
  if (process == nullptr) return GetLastError() != ERROR_INVALID_PARAMETER;  // the one answer for no such process
  DWORD code = 0;
  const bool running = !GetExitCodeProcess(process, &code) || code == STILL_ACTIVE;
  CloseHandle(process);
  return running;
#else
  return kill(static_cast<pid_t>(pid), 0) == 0 || errno != ESRCH;
#endif
}

static bool IsMailboxFile(const std::string &name) {
  return name.compare(0, 7, "bridge_") == 0 || name.compare(0, 13, "consumed.json") == 0 || name == "commands" ||
         name == "responses" || name == "captures";
}

// The process a mailbox belongs to, or 0 for a folder that is not one. A user's folder can
// also be named with digits, so a mailbox must hold a heartbeat. Every delete below asks this.
static long MailboxOwner(const std::filesystem::path &folder) {
  const std::string name = folder.filename().u8string();
  if (name.empty() || name.size() > 9 || name.find_first_not_of("0123456789") != std::string::npos) return 0;
  std::error_code ec;
  return std::filesystem::is_regular_file(folder / "bridge_heartbeat.txt", ec) ? std::stol(name) : 0;
}

// Delete a mailbox's own files, the heartbeat last so that an interrupted delete is still
// recognised, then the folder if nothing else is in it.
static void DeleteMailbox(const std::filesystem::path &folder) {
  namespace fs = std::filesystem;
  const fs::path heartbeat = folder / "bridge_heartbeat.txt";
  std::error_code ec;
  std::vector<fs::path> files;
  for (fs::directory_iterator it(folder, ec), end; !ec && it != end; it.increment(ec)) {
    if (IsMailboxFile(it->path().filename().u8string()) && it->path() != heartbeat) files.push_back(it->path());
  }
  for (const auto &file : files) fs::remove_all(file, ec);
  fs::remove(heartbeat, ec);
  fs::remove(folder, ec);
}

std::vector<std::string> LiveSpoolRoots() {
  namespace fs = std::filesystem;
#if defined(_WIN32)
  const long pid = static_cast<long>(GetCurrentProcessId());
#else
  const long pid = static_cast<long>(getpid());
#endif
  // FL can unload and reload the plugin. The environment remembers that this process
  // already owns its mailbox, which may hold a command it has not read yet.
  const std::string own = std::to_string(pid);
  const bool claimed = bridge_files::Environment("FLMCP_MAILBOX_PID") == own;
  auto roots = SharedSpoolRoots();
  for (std::string &root : roots) {
    std::error_code ec;
    std::vector<fs::path> stale;
    for (fs::directory_iterator it(bridge_files::Native(root), ec), end; !ec && it != end; it.increment(ec)) {
      const long owner = MailboxOwner(it->path());
      if (owner == 0) continue;
      if (owner == pid ? !claimed : !ProcessRunning(owner)) stale.push_back(it->path());
    }
    for (const auto &folder : stale) DeleteMailbox(folder);
    root += "/" + own;
    fs::create_directories(bridge_files::Native(root), ec);
  }
#if defined(_WIN32)
  _putenv_s("FLMCP_MAILBOX_PID", own.c_str());
#else
  setenv("FLMCP_MAILBOX_PID", own.c_str(), 1);
#endif
  return roots;
}

// --- load_in_channel -----------------------------------------------------------

ChannelFileName BuildChannelFileName(const std::string &utf8_path) {
  ChannelFileName name;
  if (utf8_path.empty()) {
    name.error = "load_in_channel requires a file path";
    return name;
  }
  if (utf8_path.find('\0') != std::string::npos) {
    name.error = "the file path holds a NUL character";
    return name;
  }
  std::size_t at = 0;
  while (at < utf8_path.size()) {
    std::uint32_t cp = 0;
    if (!NextCodePoint(utf8_path, &at, &cp)) {
      name.error = "the file path is not valid UTF-8";
      return name;
    }
  }
  name.bytes.assign(utf8_path.begin(), utf8_path.end());
  name.bytes.push_back(0);
  return name;
}

// --- transport seam ----------------------------------------------------------

void CommandQueue::Push(InboundDatagram datagram) {
  std::lock_guard<std::mutex> lock(mu_);
  if (items_.size() >= capacity_) {
    items_.pop_front();
    ++dropped_;
  }
  items_.push_back(std::move(datagram));
}

std::vector<InboundDatagram> CommandQueue::Drain(std::size_t max_items) {
  std::vector<InboundDatagram> out;
  std::lock_guard<std::mutex> lock(mu_);
  while (!items_.empty() && out.size() < max_items) {
    out.push_back(std::move(items_.front()));
    items_.pop_front();
  }
  return out;
}

std::uint64_t CommandQueue::dropped() const {
  std::lock_guard<std::mutex> lock(mu_);
  return dropped_;
}

const std::string *ResultCache::Find(int id, const std::string &request) const {
  for (const auto &entry : entries_) {
    if (entry.id == id && entry.request == request) return &entry.ack;
  }
  return nullptr;
}

void ResultCache::Put(int id, const std::string &request, std::string ack_json) {
  if (!capacity_ || request.size() > max_request_bytes_) return;
  if (entries_.size() >= capacity_) entries_.pop_front();
  entries_.push_back({id, request, std::move(ack_json)});
}

// --- NotesParamsBuffer -------------------------------------------------------

NotesParamsBuffer::NotesParamsBuffer(NotesParamsBuffer &&other) noexcept
    : params(other.params),
      bytes(other.bytes),
      count(other.count),
      ppq(other.ppq),
      used_default_ppq(other.used_default_ppq),
      error(other.error) {
  other.params = nullptr;
  other.bytes = 0;
  other.count = 0;
}

NotesParamsBuffer &NotesParamsBuffer::operator=(NotesParamsBuffer &&other) noexcept {
  if (this != &other) {
    free(params);
    params = other.params;
    bytes = other.bytes;
    count = other.count;
    ppq = other.ppq;
    used_default_ppq = other.used_default_ppq;
    error = other.error;
    other.params = nullptr;
    other.bytes = 0;
    other.count = 0;
  }
  return *this;
}

NotesParamsBuffer::~NotesParamsBuffer() { free(params); }

// --- the FL 2026 note-params layout contract ---------------------------------
// Derived from FLEngine_x64.dylib's own FPC record RTTI (FL Studio 2026,
// 26.1.5 build 5384, arm64): TNoteParams is 32 bytes with fields at
// 0/4/8/12/16/18/20/24/28, TNotesParams is 52 bytes with the note array at 20.
// The fetched C++ header agrees on every offset, so pin them here: if it ever
// drifts, fail the build, not FL Studio. The single disagreement is the TYPE of
// the field at offset 12 (Single, not int), which SetNoteVol/NoteVol own.
//
// FALLBACK ONLY: when L2's generated profile is present its scraped assert
// wall (materialized at the top of this TU) is the single home for these
// facts, and this hand-written block compiles out (docs/27 s6).
#ifndef FLMCP_PROFILE_GENERATED
static_assert(sizeof(TNoteParams) == 32, "FL 2026 TNoteParams is 32 bytes");
static_assert(offsetof(TNoteParams, Position) == 0, "TNoteParams.Position @0");
static_assert(offsetof(TNoteParams, Length) == 4, "TNoteParams.Length @4");
static_assert(offsetof(TNoteParams, Pan) == 8, "TNoteParams.Pan @8");
static_assert(offsetof(TNoteParams, Vol) == 12, "TNoteParams.Vol @12");
static_assert(sizeof(((TNoteParams *)nullptr)->Vol) == sizeof(float), "TNoteParams.Vol is 4 bytes");
static_assert(offsetof(TNoteParams, Note) == 16, "TNoteParams.Note @16");
static_assert(offsetof(TNoteParams, Color) == 18, "TNoteParams.Color @18");
static_assert(offsetof(TNoteParams, Pitch) == 20, "TNoteParams.Pitch @20");
static_assert(offsetof(TNoteParams, FCut) == 24, "TNoteParams.FCut @24");
static_assert(offsetof(TNoteParams, FRes) == 28, "TNoteParams.FRes @28");
static_assert(offsetof(TNotesParams, Target) == 0, "TNotesParams.Target @0");
static_assert(offsetof(TNotesParams, Flags) == 4, "TNotesParams.Flags @4");
static_assert(offsetof(TNotesParams, PatNum) == 8, "TNotesParams.PatNum @8");
static_assert(offsetof(TNotesParams, ChanNum) == 12, "TNotesParams.ChanNum @12");
static_assert(offsetof(TNotesParams, Count) == 16, "TNotesParams.Count @16");
static_assert(offsetof(TNotesParams, NoteParams) == 20, "TNotesParams.NoteParams @20");
static_assert(sizeof(TNotesParams) == 52, "FL 2026 TNotesParams is 52 bytes with one note");
#endif  // !FLMCP_PROFILE_GENERATED

void SetNoteVol(TNoteParams *note, float vol) { std::memcpy(&note->Vol, &vol, sizeof(float)); }

float NoteVol(const TNoteParams &note) {
  float vol = 0.0f;
  std::memcpy(&vol, &note.Vol, sizeof(float));
  return vol;
}

NotesParamsBuffer BuildNotesParams(const minijson::Value &args, int ppq_default) {
  NotesParamsBuffer buf;

  const minijson::Value *notes = args.Get("notes");
  int count = 0;
  if (notes != nullptr && notes->type == minijson::Type::Array) {
    count = static_cast<int>(notes->array.size());
  }
  if (count > kMaxNotesPerCommand) count = kMaxNotesPerCommand;

  // The v2 ppq stamp (schemas.AddNotesArgs.ppq). None serializes as JSON null,
  // so anything but a positive number falls back - flagged, so the response
  // summary can carry the warning.
  const minijson::Value *ppq_field = args.Get("ppq");
  buf.used_default_ppq =
      ppq_field == nullptr || ppq_field->type != minijson::Type::Number || ppq_field->number <= 0;
  const double ppq = buf.used_default_ppq ? static_cast<double>(ppq_default) : ppq_field->number;
  buf.ppq = static_cast<int>(ppq);

  // TNoteParams is #pragma pack(1) and TNotesParams ends in a flexible array,
  // so size from offsetof, not sizeof (which would fold in the trailing
  // element). ONE SPARE ZEROED SLOT past Count, always: an inclusive
  // `for i := 0 to Count` on FL's side still lands in memory we own and
  // zeroed - the same medicine bridge.cpp's ExtReserved tail applies to the
  // object, for the same reason (FL 2026 reads past documented struct ends).
  const int alloc_slots = count + 1;
  size_t bytes = offsetof(TNotesParams, NoteParams) + static_cast<size_t>(alloc_slots) * sizeof(TNoteParams);
  TNotesParams *params = static_cast<TNotesParams *>(calloc(1, bytes));
  if (params == nullptr) {
    buf.error = "out of memory building notes";
    return buf;
  }

  params->Target = 1;  // piano roll
  params->Flags = 0;  // add to the notes that are there
  params->PatNum = -1;  // FL's current pattern and selected channel: see the header
  params->ChanNum = -1;
  params->Count = count;

  for (int i = 0; i < count; ++i) {
    const minijson::Value &n = notes->array[static_cast<size_t>(i)];
    TNoteParams *out = &params->NoteParams[i];
    // calloc already zeroed the struct.
    out->Position = static_cast<int>(n.Num("start", 0.0) * ppq + 0.5);
    int length = static_cast<int>(n.Num("length", 1.0) * ppq + 0.5);
    out->Length = length > 0 ? length : 1;
    out->Note = static_cast<short>(n.Int("key", 60));
    // Server velocity and FL's Vol are the same 0..1 scale (FL's default note
    // velocity, 100/128, is this field's documented default), so this is a
    // clamp, not a conversion - but Vol is a Single, hence SetNoteVol.
    const double vel = n.Num("velocity", 0.8);
    SetNoteVol(out, static_cast<float>(vel < 0.0 ? 0.0 : (vel > 1.0 ? 1.0 : vel)));
    // Server pan is 0..1 centred at 0.5; TNoteParams.Pan is centred at 0.
    double pan = (n.Num("pan", 0.5) - 0.5) * 128.0;
    out->Pan = static_cast<int>(pan + (pan >= 0 ? 0.5 : -0.5));
    out->Color = static_cast<short>(n.Int("color", 0));
    out->Pitch = 0;
    out->FCut = 0.0f;
    out->FRes = 0.0f;
  }

  buf.params = params;
  buf.bytes = bytes;
  buf.count = count;
  return buf;
}

// --- queue + consumed-id ledger ----------------------------------------------

std::vector<int> QueueIds(const std::vector<std::string> &roots) {
  std::vector<int> ids;
  for (const std::string &root : roots) {
    std::vector<int> from_root;
    if (!ReadQueue(root, &from_root)) continue;
    for (int id : from_root) {
      if (!Contains(ids, id)) ids.push_back(id);
    }
  }
  std::sort(ids.begin(), ids.end());
  return ids;
}

std::vector<int> ReadConsumedIds(const std::vector<std::string> &roots) {
  std::vector<int> ids;
  for (const std::string &root : roots) {
    std::string text;
    if (!ReadFile(Join(root, "consumed.json"), &text)) continue;
    minijson::Value doc;
    if (!minijson::Parse(text.c_str(), &doc)) continue;
    const minijson::Value *list = doc.Get("ids");
    if (list == nullptr || list->type != minijson::Type::Array) continue;
    for (const minijson::Value &item : list->array) {
      if (item.type != minijson::Type::Number) continue;
      int id = static_cast<int>(item.number);
      if (!Contains(ids, id)) ids.push_back(id);
    }
  }
  return ids;
}

bool AlreadyConsumed(const std::vector<std::string> &roots, int id) {
  for (const std::string &root : roots) {
    std::error_code error;
    const auto receipt = bridge_files::Native(Join(root, ("responses/" + CommandName(id)).c_str()));
    if (std::filesystem::exists(receipt, error) || error) return true;  // cannot tell: never run it twice
  }
  return Contains(ReadConsumedIds(roots), id);
}

int RecordConsumed(const std::vector<std::string> &roots, int id) {
  std::vector<int> ids = ReadConsumedIds(roots);
  if (!Contains(ids, id)) ids.push_back(id);
  if (static_cast<int>(ids.size()) > kMaxConsumedIds) {
    ids.erase(ids.begin(), ids.begin() + (ids.size() - kMaxConsumedIds));
  }

  std::string json = "{\"ids\": [";
  for (size_t i = 0; i < ids.size(); ++i) {
    if (i != 0) json += ", ";
    json += std::to_string(ids[i]);
  }
  json += "]}";

  // Same tombstone the server writes on timeout; the ledger, not the tombstone, is what correctness depends on
  // (a root may be readable but not writable). Keyed by id, so a UDP-carried
  // command tombstones only its own mirrored file (usually absent) and can
  // never clobber a different command queued on disk.
  std::string tombstone = "{\"consumed\": true, \"id\": " + std::to_string(id) + "}";

  int accepted = 0;
  for (const std::string &root : roots) {
    if (bridge_files::Replace(Join(root, "consumed.json"), json)) ++accepted;
    std::string command = Join(root, ("commands/" + CommandName(id)).c_str());
    std::string existing;
    if (ReadFile(command, &existing)) bridge_files::Replace(command, tombstone);
  }
  return accepted;
}

// --- the executor -------------------------------------------------------------

ExecResult ExecuteCommand(TFruityPlugHost *host, std::intptr_t host_tag,
                          const std::vector<std::string> &roots, const ProjectEpoch &project, int ppq_default,
                          const std::string &payload_json, ResultCache *cache,
                          CaptureControl *capture, bool in_turn) {
  ExecResult result;
  PollOutcome &outcome = result.outcome;

  minijson::Value command;
  if (payload_json.find('\0') != std::string::npos || !minijson::Parse(payload_json.c_str(), &command) ||
      command.type != minijson::Type::Object) {
    result.ack_json =
        "{\"id\": 0, \"ok\": false, \"err\": \"unparseable command\", \"backend\": \"bridge\"}";
    return result;
  }

  const double wire_id = command.Num("id", 0);
  const int id = wire_id > 0 && wire_id <= INT_MAX ? static_cast<int>(wire_id) : 0;
  const minijson::Value *op_value = command.Get("op");
  if (op_value == nullptr || op_value->type != minijson::Type::String) {
    result.ack_json = "{\"id\": " + std::to_string(id) +
                      ", \"ok\": false, \"err\": \"command has no op\", \"backend\": \"bridge\"}";
    return result;
  }
  const std::string op = op_value->text;

  // Liveness probe: an ID-LESS ping is stateless - answered end to end
  // (transport -> queue -> tick -> ack) without touching the ledger, the
  // filesystem, or FL, so heartbeats can never evict real ids from the ledger
  // ring. The ack carries our proto so a mismatched client learns it from the
  // pong itself. A ping that CARRIES an id is a queued command like any other
  // and takes the claim path below - the claim is what prunes it from the
  // queue when the server dies before doing so.
  if (op == "ping" && command.Get("id") == nullptr) {
    outcome.had_command = true;
    outcome.op = op;
    outcome.ok = true;
    result.ack_json = "{\"id\": 0, \"ok\": true, \"op\": \"ping\", \"proto\": " +
                      std::to_string(kProtoVersion) + ", \"backend\": \"bridge\"}";
    return result;
  }

  std::set<std::string> fields;
  for (const auto &field : command.object) fields.insert(field.first);
  const bool ambiguous = fields.size() != command.object.size();
  const bool mutation = IsMutation(op);
  const std::string epoch = command.Str("project_epoch", "");
  const std::string request = command.Str("request_id", "");
  const bool bound = mutation && !ambiguous && IsToken(epoch) && IsToken(request);
  std::string receipt;
  if (IsKnownOp(op)) receipt = ", \"op\": \"" + op + "\"";
  if (bound) receipt += ", \"project_epoch\": \"" + epoch + "\", \"request_id\": \"" + request + "\"";
  if (id == 0 || id != wire_id) {
    result.ack_json = "{\"id\": 0, \"ok\": false, \"err\": \"invalid command id\"}";
    return result;
  }
  if (AlreadyConsumed(roots, id)) {
    // Different clients can allocate the same integer. Only an identical retry
    // may claim an earlier receipt, never a bare ledger hit. A song-changing
    // command has one receipt, its file in responses/.
    result.duplicate = true;
    outcome.id = id;
    outcome.op = op;
    const std::string *cached = cache != nullptr ? cache->Find(id, payload_json) : nullptr;
    if (cached) {
      result.ack_json = *cached;
    } else {
      outcome.error = "No matching receipt for a consumed command";
      result.ack_json = "{\"id\": " + std::to_string(id) + receipt +
                        ", \"ok\": false, \"duplicate\": true, \"outcome_unknown\": true, \"err\": \"" +
                        outcome.error + "\"}";
    }
    return result;
  }

  outcome.had_command = true;
  outcome.id = id;
  outcome.op = op;

  // Claim before executing: a command that crashes FL must not replay on
  // restart and crash it again. THE crash-safety invariant - do not reorder.
  const int claimed = RecordConsumed(roots, id);

  // The receipt and trace writes and argument preparation can take time. Validate
  // the epoch after them, at the actual GUI dispatch. A reentrant load also vetoes
  // SetDirty on the next song.
  bool uncertain = false;
  const double expires_at = command.Num("expires_at", 0);
  std::string score, score_hash;  // the score file this command loads, and what its bytes must be
  const auto score_is = [&] {
    std::string bytes;
    return score.empty() || (ReadFile(score, &bytes) && TextHash(bytes) == score_hash);
  };
  auto apply = [&](int call, std::intptr_t value, const char *enter, const char *done, int notes) {
    if (!WriteResponse(roots, id, "{\"id\": " + std::to_string(id) + ", \"ok\": false" + receipt +
                                      ", \"outcome_unknown\": true, \"err\": \"FL has not finished this edit\"}")) {
      outcome.error = "Unable to write a receipt before dispatch";
      return false;
    }
    Trace(enter, id, notes);
    if (!project.Matches(epoch)) {
      outcome.error = "FL project changed before dispatch";
      return false;
    }
    if (!InTime(expires_at)) {
      outcome.error = op + " came too late to run";
      return false;
    }
    if (!score_is()) {
      outcome.error = "The score file is not the one this command was made for";
      return false;
    }
    outcome.reached_fl = true;
    fl_abi::HostDispatch(host, host_tag, call, 0, value);
    Trace(done, id, notes);
    if (!score_is()) {
      outcome.error = "The score file changed while FL read it";
      uncertain = true;
      return false;
    }
    if (project.Matches(epoch)) {
      fl_abi::HostDispatch(host, host_tag, FHD_SetDirty, 0, 0);
      Trace("FHD_SetDirty:return", id, notes);
      if (project.Matches(epoch)) return true;
    }
    outcome.error = "FL project changed during dispatch";
    uncertain = true;
    return false;
  };

  std::string summary;
  CaptureReceipt capture_receipt;
  std::string discover_result;  // wp_* ops embed their pass output here
  const int required = mutation ? kMutationProto : kProtoVersion;
  const std::string unknown = mutation ? UnknownArgument(op, command.Get("args")) : "";
  if (ambiguous) {
    outcome.error = "Ambiguous command fields";
  } else if (command.Num("proto", 0) != required) {
    outcome.error = "protocol mismatch: " + op + " requires v" + std::to_string(required);
  } else if (mutation && !in_turn) {
    outcome.error = op + " runs only when FL's controller script asks for it";
  } else if (mutation && (!bound || !project.Matches(epoch))) {
    outcome.error = "Unverified FL project or request";
  } else if (mutation && !InTime(expires_at)) {
    outcome.error = op + " came too late to run";
  } else if (!unknown.empty()) {
    outcome.error = op + " does not take '" + unknown + "'";
  } else if (mutation && !claimed) {
    outcome.error = "Unable to record the command before dispatch";
  } else if (op == "ping") {
    outcome.ok = true;
    summary = "pong";
  } else if (op == "capture_start") {
    if (capture == nullptr || roots.empty()) {
      outcome.error = "live audio capture is unavailable";
    } else {
      const minijson::Value *args = command.Get("args");
      const double seconds = args != nullptr ? args->Num("seconds", 0.0) : 0.0;
      const int hint = args != nullptr ? args->Int("sample_rate_hint", 0) : 0;
      if (seconds <= 0.0) outcome.error = "capture_start requires positive seconds";
      else {
        capture_receipt = capture->Start(seconds, hint, roots.front(), id);
        outcome.ok = capture_receipt.ok;
        outcome.error = capture_receipt.error;
        summary = outcome.ok ? "capture started" : "capture did not start";
      }
    }
  } else if (op == "capture_stop") {
    if (capture == nullptr) outcome.error = "live audio capture is unavailable";
    else {
      capture_receipt = capture->Stop();
      outcome.ok = capture_receipt.ok;
      outcome.error = capture_receipt.error;
      summary = outcome.ok ? "capture stopped" : "capture did not stop";
    }
  } else if (op == "stream_start") {
    const minijson::Value *args = command.Get("args");
    const int port = args != nullptr ? args->Int("port", 0) : 0;
    if (capture == nullptr) outcome.error = "live audio streaming is unavailable";
    else if (port < 1 || port > 65535) outcome.error = "stream_start requires a UDP port";
    else {
      capture_receipt = capture->StreamStart(port);
      outcome.ok = capture_receipt.ok;
      outcome.error = capture_receipt.error;
      summary = outcome.ok ? "stream started" : "stream did not start";
    }
  } else if (op == "stream_stop") {
    if (capture == nullptr) outcome.error = "live audio streaming is unavailable";
    else {
      capture_receipt = capture->StreamStop();
      outcome.ok = capture_receipt.ok;
      outcome.error = capture_receipt.error;
      summary = outcome.ok ? "stream stopped" : "stream did not stop";
    }
#if defined(FLMCP_LAB_DISCOVERY)
  } else if (bridge_discover::IsDiscoverOp(op)) {
    // Discovery rides the ONE executor: claimed-once like any command (the
    // RecordConsumed above already ran, so a discover call that crashes FL
    // never replays), executed in one shot, result carried in the ack. The
    // ops themselves consult the static ledger + guarded buffers + the dynamic
    // quarantine, so they are safe over any range by construction.
    if (host == nullptr) {
      outcome.error = "no plugin host";
    } else {
      const minijson::Value *args = command.Get("args");
      minijson::Value no_args;
      no_args.type = minijson::Type::Object;
      const minijson::Value &checked_args =
          (args != nullptr && args->type == minijson::Type::Object) ? *args : no_args;
      discover_result = bridge_discover::RunOp(host, host_tag, op, checked_args, roots);
      outcome.ok = true;
      summary = "discovery op " + op + " complete";
    }
#endif
  } else if (op == "add_notes") {
    const minijson::Value *args = command.Get("args");
    minijson::Value no_args;
    no_args.type = minijson::Type::Object;
    const minijson::Value &checked_args =
        (args != nullptr && args->type == minijson::Type::Object) ? *args : no_args;
    if (host == nullptr) {
      outcome.error = "no plugin host";
    } else {
      NotesParamsBuffer buf = BuildNotesParams(checked_args, ppq_default);
      if (buf.params == nullptr) {
        outcome.error = buf.error;
      } else if (apply(FHD_AddNotesToPR, reinterpret_cast<std::intptr_t>(buf.params),
                       "FHD_AddNotesToPR:enter", "FHD_AddNotesToPR:return", buf.count)) {
        outcome.notes_written = buf.count;
        outcome.ok = true;
        summary = "applied " + std::to_string(buf.count) + " note(s) via FHD_AddNotesToPR at ppq " +
                  std::to_string(buf.ppq);
        if (buf.used_default_ppq) {
          summary += " (WARNING: command carried no ppq stamp; assumed default " +
                     std::to_string(ppq_default) + " - horizontal placement unverified)";
        }
      }
    }
  } else if (op == "load_in_channel" || op == "load_audio_clip") {
    // FHD_LoadAudioClip (id 42) sends the file to the playlist at its selection; both take the file name as
    // FL reads it, in Value.
    const bool clip = op == "load_audio_clip";
    const int host_call = clip ? FHD_LoadAudioClip : FHD_LoadInChannel;
    const minijson::Value *args = command.Get("args");
    const minijson::Value *path = args != nullptr ? args->Get("path") : nullptr;
    if (host == nullptr) {
      outcome.error = "no plugin host";
    } else if (path == nullptr || path->type != minijson::Type::String) {
      outcome.error = op + " requires a file path";
    } else {
      // Owned here and alive until FL returns: FL reads the name during the call.
      // Built first: the file check below needs valid UTF-8 (MSVC's u8path throws on bad input).
      ChannelFileName name = BuildChannelFileName(path->text);
      if (name.error != nullptr) {
        outcome.error = name.error;
      } else if (!IsRegularFile(path->text)) {
        outcome.error = "no file at " + path->text;
      } else {
        if (IsScore(path->text)) {
          score = path->text;
          score_hash = args->Str("hash", "");
        }
        if (apply(host_call, reinterpret_cast<std::intptr_t>(name.bytes.data()),
                  clip ? "FHD_LoadAudioClip:enter" : "FHD_LoadInChannel:enter",
                  clip ? "FHD_LoadAudioClip:return" : "FHD_LoadInChannel:return", 0)) {
          outcome.ok = true;
          // FL returns nothing; the server selects the channel (or playlist position) first and reads
          // the result back itself.
          summary = "sent " + path->text + " via " + (clip ? "FHD_LoadAudioClip" : "FHD_LoadInChannel");
        }
      }
    }
  } else {
    outcome.error = "unknown op: " + op;
  }

  // SpoolResponse carries the song and request identity for each edit, plus
  // diagnostic extras (backend, summary) that pydantic ignores on validate.
  // notes_written is this consumer's applied count - an ECHO, not a readback
  // (FHD_AddNotesToPR returns nothing); the session's receipts must not (and
  // do not) trust it.
  std::string json = "{\"id\": " + std::to_string(id);
  json += outcome.ok ? ", \"ok\": true" : ", \"ok\": false";
  json += receipt;
  if (uncertain) json += ", \"outcome_unknown\": true";
  if (outcome.ok) json += ", \"notes_written\": " + std::to_string(outcome.notes_written);
  if (!outcome.ok) json += ", \"err\": \"" + minijson::Escape(outcome.error) + "\"";
  json += ", \"backend\": \"bridge\"";
  // The discovery result is a JSON object built by bridge_discover; embed it
  // verbatim (not escaped) so fl_re.discover reads structured data, not a
  // stringified blob. Only wp_* ops set it.
  if (!discover_result.empty()) json += ", \"result\": " + discover_result;
  if (op == "capture_start" || op == "capture_stop" || op == "stream_start" || op == "stream_stop") {
    if (!capture_receipt.path.empty()) json += ", \"path\": \"" + minijson::Escape(capture_receipt.path) + "\"";
    json += ", \"frames_written\": " + std::to_string(capture_receipt.frames_written);
    json += ", \"frames_requested\": " + std::to_string(capture_receipt.frames_requested);
    json += ", \"drop_count\": " + std::to_string(capture_receipt.drop_count);
    json += ", \"sample_rate\": " + std::to_string(capture_receipt.sample_rate);
  }
  if (!summary.empty()) json += ", \"summary\": \"" + minijson::Escape(summary) + "\"";
  json += "}";
  result.ack_json = json;
  if (cache != nullptr && !mutation) cache->Put(id, payload_json, json);
  // Written for every claimed command regardless of carrier: fl_doctor, the
  // differential tests, and the server's await_response all read one place.
  if (!WriteResponse(roots, id, json) && outcome.reached_fl) {
    outcome.ok = false;
    outcome.error = "Unable to write the receipt after dispatch";
  }
  return result;
}

// --- the controller script's edit ---------------------------------------------

std::string TextHash(const std::string &text) {
  std::uint64_t hash = 0xcbf29ce484222325ULL;
  for (const char c : text) hash = (hash ^ static_cast<unsigned char>(c)) * 0x100000001b3ULL;
  char out[17];
  snprintf(out, sizeof(out), "%016llx", static_cast<unsigned long long>(hash));
  return out;
}

std::string ScriptEdit::Prepare(const std::vector<std::string> &roots, int id) {
  EndTurn();
  number_ = 0;
  if (AlreadyConsumed(roots, id) || !ReadCommand(roots, id, &text_)) return "";
  std::random_device source;
  while (number_ == 0 || number_ == id) number_ = static_cast<int>(source() & INT_MAX);
  prepared_ = std::chrono::steady_clock::now();
  waiting_ = true;
  return std::to_string(number_) + " " + TextHash(text_);
}

PollOutcome ScriptEdit::Run(TFruityPlugHost *host, std::intptr_t host_tag, const std::vector<std::string> &roots,
                            const ProjectEpoch &project, int ppq_default) {
  if (!waiting_) return PollOutcome();
  waiting_ = false;  // first: FL can call back during the edit, or never return from it
  const std::string text = std::move(text_);
  if (std::chrono::steady_clock::now() - prepared_ > kMaxTurn) return PollOutcome();
  return ExecuteCommand(host, host_tag, roots, project, ppq_default, text, nullptr, nullptr, /*in_turn=*/true).outcome;
}

void ScriptEdit::EndTurn() {
  if (waiting_) number_ = 0;
  waiting_ = false;
}

// --- the file-spool carrier ---------------------------------------------------

PollOutcome PollOnce(TFruityPlugHost *host, std::intptr_t host_tag,
                     const std::vector<std::string> &roots, const ProjectEpoch &project, int ppq_default,
                     ResultCache *cache, CaptureControl *capture) {
  // Lowest fresh id first.
  std::vector<int> pending = QueueIds(roots);
  if (pending.empty()) return PollOutcome();
  std::string text;
  bool found = false;
  for (int candidate : pending) {
    if (AlreadyConsumed(roots, candidate)) continue;
    if (ReadCommand(roots, candidate, &text)) {
      found = true;
      break;
    }
    // Tombstoned everywhere (server-cancelled) or unreadable: skip, never
    // block the ids queued behind it.
  }
  if (!found) return PollOutcome();

  // The one executor; disposal (the per-id tombstone) happens inside via
  // RecordConsumed, and the response lands in responses/<id>.json.
  return ExecuteCommand(host, host_tag, roots, project, ppq_default, text, cache, capture).outcome;
}

}  // namespace bridge_core
