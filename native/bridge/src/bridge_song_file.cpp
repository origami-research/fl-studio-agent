#include "bridge_song_file.h"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <iterator>
#include <memory>
#include <utility>

#if defined(_WIN32)
#include <windows.h>
#else
#include <fcntl.h>
#include <libproc.h>
#include <sys/stat.h>
#include <unistd.h>
#endif

#include "bridge_files.h"

namespace bridge_song_file {
namespace {

// When this plugin was made, and never the same twice. A count would begin again with each song: FL unloads
// the Bridge with the song it leaves, so every song's Bridge would be number 1 and pass for the last one.
long long NewNumber() {
  static std::atomic<long long> last{0};
  const long long now =
      std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
  long long before = last, number = 0;
  do number = std::max(now, before + 1);
  while (!last.compare_exchange_weak(before, number));
  return number;
}

bool EndsWith(const std::string &text, const char *end) {
  const std::string tail(end);
  return text.size() >= tail.size() &&
         std::equal(tail.begin(), tail.end(), text.end() - static_cast<std::ptrdiff_t>(tail.size()),
                    [](char want, char have) { return want == std::tolower(static_cast<unsigned char>(have)); });
}

bool IsSong(const std::string &path) { return EndsWith(path, ".flp") || EndsWith(path, ".flp~"); }

// The one song file open that way, or "" when there is none or more than one.
std::string Only(const std::optional<std::vector<OpenFile>> &files, bool writing) {
  std::string found;
  if (!files) return found;
  for (const OpenFile &file : *files) {
    if (file.writing != writing || file.path == found) continue;
    if (!found.empty()) return "";
    found = file.path;
  }
  return found;
}

// FL's own copy of a song it has not saved: "<song> (autosaved on ...).flp". The song stays where it was.
bool IsAutosave(const std::string &path, const std::string &name) {
  const std::string start = name + " (autosaved";
  const std::size_t folder = path.find_last_of("/\\");
  return !name.empty() && path.compare(folder == std::string::npos ? 0 : folder + 1, start.size(), start) == 0;
}

}  // namespace

SongFile::SongFile(Computer computer) : computer_(std::move(computer)), number_(NewNumber()) {}

void SongFile::Loading() {
  std::lock_guard<std::mutex> guard(mutex_);
  const std::string path = Only(computer_.songs(), false);
  const std::optional<Stamp> stamp = path.empty() ? std::nullopt : computer_.stamp(path);
  if (stamp) path_ = path, stamp_ = *stamp;
}

void SongFile::Saving() {
  std::lock_guard<std::mutex> guard(mutex_);
  ++saves_;
  try {
    Settle();
    std::string path = writing_ ? "" : Only(computer_.songs(), true);  // two saves at once: neither can be told
    if (!path.empty()) {
      const bool renamed = path.back() == '~';
      if (renamed) path.pop_back();
      writing_ = Written{path, renamed, computer_.stamp(path)};
      return;
    }
  } catch (...) {  // no memory, and FL called this: unknown
  }
  writing_.reset();
  path_.clear();
}

void SongFile::Idle(const std::optional<std::string> &name) {
  std::lock_guard<std::mutex> guard(mutex_);
  name_ = name.value_or("");
  Settle();
}

void SongFile::Settle() {
  if (!writing_) return;
  if (writing_->renamed ? computer_.stamp(writing_->path + "~").has_value()
                        : Only(computer_.songs(), true) == writing_->path) {
    return;
  }
  const Written written = *std::exchange(writing_, std::nullopt);
  if (IsAutosave(written.path, name_)) return;
  const std::optional<Stamp> after = computer_.stamp(written.path);
  const bool saved = after && !(after == written.before);
  path_ = saved ? written.path : "";
  if (saved) stamp_ = *after;
}

std::string SongFile::Count() const { return std::to_string(number_) + " " + std::to_string(saves_); }

std::string SongFile::Answer() const {
  std::lock_guard<std::mutex> guard(mutex_);
  return Count();
}

std::optional<Report> SongFile::Now() const {
  std::lock_guard<std::mutex> guard(mutex_);
  if (writing_) return std::nullopt;
  return Report{Count(), path_, stamp_};
}

#if defined(_WIN32)
namespace {

// ntdll's list of this process's handles (PROCESS_HANDLE_SNAPSHOT_INFORMATION, Windows 8 and later).
struct HandleEntry {
  HANDLE handle;
  ULONG_PTR handles, pointers;
  ACCESS_MASK access;
  ULONG type, attributes, reserved;
};
struct HandleList {
  ULONG_PTR count, reserved;
  HandleEntry entries[1];
};
constexpr ULONG kProcessHandles = 51;
constexpr LONG kTooSmall = static_cast<LONG>(0xC0000004);

std::vector<HandleEntry> FileHandles() {
  using Query = LONG(NTAPI *)(HANDLE, ULONG, void *, ULONG, ULONG *);
  const auto query =
      reinterpret_cast<Query>(GetProcAddress(GetModuleHandleW(L"ntdll.dll"), "NtQueryInformationProcess"));
  const HANDLE sample = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr, OPEN_EXISTING, 0, nullptr);
  std::vector<HandleEntry> files;
  if (query != nullptr && sample != INVALID_HANDLE_VALUE) {
    std::vector<ULONG_PTR> room((1 << 20) / sizeof(ULONG_PTR));
    ULONG needed = 0;
    LONG status = kTooSmall;
    for (int tries = 0; status == kTooSmall && tries < 5; ++tries) {
      if (needed > room.size() * sizeof(room[0])) room.resize(needed / sizeof(room[0]) * 5 / 4 + 1);
      status = query(GetCurrentProcess(), kProcessHandles, room.data(), static_cast<ULONG>(room.size() * sizeof(room[0])), &needed);
    }
    if (status >= 0) {
      const auto *list = reinterpret_cast<const HandleList *>(room.data());
      const auto end = list->entries + list->count;
      const auto own = std::find_if(list->entries, end, [&](const HandleEntry &e) { return e.handle == sample; });
      if (own != end) {
        std::copy_if(list->entries, end, std::back_inserter(files), [&](const HandleEntry &e) {
          return e.type == own->type && e.handle != sample && (e.access & (FILE_READ_DATA | FILE_WRITE_DATA | FILE_APPEND_DATA));
        });
      }
    }
  }
  if (sample != INVALID_HANDLE_VALUE) CloseHandle(sample);
  return files;
}

std::string PathOf(HANDLE file) {
  if (GetFileType(file) != FILE_TYPE_DISK) return "";
  std::wstring path(32768, L'\0');
  const DWORD length = GetFinalPathNameByHandleW(file, path.data(), static_cast<DWORD>(path.size()), 0);
  if (length >= path.size()) return "";
  path.resize(length);
  if (path.compare(0, 8, L"\\\\?\\UNC\\") == 0) path.replace(0, 8, L"\\\\");
  if (path.compare(0, 4, L"\\\\?\\") == 0) path.erase(0, 4);
  return bridge_files::Utf8(path);
}

// Asking a pipe that another thread is reading what it is does not return until that read does, and any
// plugin can have one. So helper threads ask, and FL's thread goes on without the handle that hangs.
struct Search {
  std::vector<HandleEntry> handles;
  std::atomic<std::size_t> next{0};
  std::mutex mutex;
  std::vector<OpenFile> found;
  bool failed = false;
};
struct Helper {
  std::shared_ptr<Search> search;
  HMODULE bridge;
};

DWORD WINAPI SearchOn(void *given) {
  HMODULE bridge = nullptr;
  {
    const std::unique_ptr<Helper> helper(static_cast<Helper *>(given));
    bridge = helper->bridge;
    Search &search = *helper->search;
    try {
      for (std::size_t i; (i = search.next++) < search.handles.size();) {
        const std::string path = PathOf(search.handles[i].handle);
        if (!IsSong(path)) continue;
        std::lock_guard<std::mutex> guard(search.mutex);
        search.found.push_back({path, (search.handles[i].access & (FILE_WRITE_DATA | FILE_APPEND_DATA)) != 0});
      }
    } catch (...) {  // no memory
      std::lock_guard<std::mutex> guard(search.mutex);
      search.failed = true;
    }
  }
  FreeLibraryAndExitThread(bridge, 0);  // FL can unload the Bridge while a handle hangs
}

}  // namespace

std::optional<std::vector<OpenFile>> OpenSongs() {
  const auto search = std::make_shared<Search>();
  search->handles = FileHandles();
  if (search->handles.empty()) return std::nullopt;
  for (int helpers = 0; helpers < 10; ++helpers) {
    auto helper = std::make_unique<Helper>(Helper{search, nullptr});
    if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS, reinterpret_cast<LPCWSTR>(&SearchOn), &helper->bridge)) break;
    const HMODULE bridge = helper->bridge;
    const HANDLE thread = CreateThread(nullptr, 0, SearchOn, helper.get(), 0, nullptr);
    if (thread == nullptr) {
      FreeLibrary(bridge);
      break;
    }
    helper.release();
    const bool finished = WaitForSingleObject(thread, 100) == WAIT_OBJECT_0;
    CloseHandle(thread);
    if (!finished) continue;
    std::lock_guard<std::mutex> guard(search->mutex);
    if (search->failed) break;
    return search->found;
  }
  return std::nullopt;
}

std::optional<Stamp> StampOf(const std::string &path) {
  WIN32_FILE_ATTRIBUTE_DATA at{};
  if (!GetFileAttributesExW(bridge_files::Native(path).c_str(), GetFileExInfoStandard, &at)) return std::nullopt;
  const auto both = [](DWORD high, DWORD low) { return (static_cast<unsigned long long>(high) << 32) | low; };
  constexpr long long k1970 = 116444736000000000LL;  // in Windows's 100 ns since 1601
  return Stamp{both(at.nFileSizeHigh, at.nFileSizeLow),
               (static_cast<long long>(both(at.ftLastWriteTime.dwHighDateTime, at.ftLastWriteTime.dwLowDateTime)) - k1970) * 100};
}
#else
std::optional<std::vector<OpenFile>> OpenSongs() {
  std::vector<proc_fdinfo> fds;
  int got = 0;
  do {
    fds.resize(fds.empty() ? 4096 : fds.size() * 2);
    got = proc_pidinfo(getpid(), PROC_PIDLISTFDS, 0, fds.data(), static_cast<int>(fds.size() * sizeof(fds[0])));
  } while (got == static_cast<int>(fds.size() * sizeof(fds[0])));
  if (got <= 0) return std::nullopt;
  fds.resize(static_cast<std::size_t>(got) / sizeof(fds[0]));
  std::vector<OpenFile> found;
  for (const proc_fdinfo &fd : fds) {
    vnode_fdinfowithpath at{};
    if (fd.proc_fdtype != PROX_FDTYPE_VNODE ||
        proc_pidfdinfo(getpid(), fd.proc_fd, PROC_PIDFDVNODEPATHINFO, &at, sizeof at) != sizeof at) {
      continue;
    }
    if (IsSong(at.pvip.vip_path)) found.push_back({at.pvip.vip_path, (at.pfi.fi_openflags & FWRITE) != 0});
  }
  return found;
}

std::optional<Stamp> StampOf(const std::string &path) {
  struct stat at{};
  if (stat(path.c_str(), &at) != 0) return std::nullopt;
  return Stamp{static_cast<unsigned long long>(at.st_size), at.st_mtimespec.tv_sec * 1000000000LL + at.st_mtimespec.tv_nsec};
}
#endif

}  // namespace bridge_song_file
