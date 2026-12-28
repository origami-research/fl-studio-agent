// Which file the open song is, over every order of what FL does with its files. Then the same questions put to
// the system about this process's own files. ASan+UBSan.
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <map>
#include <memory>
#include <string>
#include <thread>
#include <vector>

#include "bridge_files.h"
#include "bridge_song_file.h"

#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#include <process.h>
#else
#include <unistd.h>
#endif

namespace {

using bridge_song_file::Computer;
using bridge_song_file::OpenFile;
using bridge_song_file::SongFile;
using bridge_song_file::Stamp;

int g_failures = 0;
#define CHECK(cond)                                                       \
  do {                                                                    \
    if (!(cond)) {                                                        \
      fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);     \
      g_failures++;                                                       \
    }                                                                     \
  } while (0)

const std::string A = "/a/song.flp", B = "/b/song.flp", BACKUP = "/backup/song (autosaved on 27-12-26 at 13h06).flp";

// FL and its files. `song` is the Bridge's own instance, made while FL reads a file.
struct Fl {
  std::map<std::string, Stamp> files;
  std::vector<OpenFile> open;
  bool told = true;  // whether the system lists open files
  long long clock = 100;
  std::string name = "song";
  std::unique_ptr<SongFile> song;

  Computer computer() {
    return {[this]() -> std::optional<std::vector<OpenFile>> { if (!told) return std::nullopt; return open; },
            [this](const std::string &path) -> std::optional<Stamp> {
              const auto at = files.find(path);
              if (at == files.end()) return std::nullopt;
              return at->second;
            }};
  }
  Fl(const std::vector<std::string> &reading) {
    files[A] = files[B] = {10, 1};
    for (const auto &path : reading) open.push_back({path, false});
    song = std::make_unique<SongFile>(computer());
    song->Loading();
    open.clear();
  }
  void Idle() { song->Idle(name); }
  void Begin(const std::string &path) {
    open.push_back({path + "~", true});
    files[path + "~"] = {5, ++clock};
    song->Saving();
  }
  void End(const std::string &path, bool whole = true) {
    open.clear();
    if (whole) files[path] = {20, ++clock};
    files.erase(path + "~");
  }
  void Save(const std::string &path) { Begin(path); End(path); Idle(); }
  // "" when unknown, "..." while FL writes.
  std::string Says() const {
    const auto now = song->Now();
    if (!now) return "...";
    CHECK(now->saves == song->Answer());
    return now->path;
  }
  bool Current() const { return song->Now()->stamp == files.at(song->Now()->path); }
};

void TestLoad() {
  CHECK(Fl({A}).Says() == A);
  CHECK(Fl({A, A}).Says() == A);      // two handles, one file
  CHECK(Fl({}).Says().empty());       // added to a song that was already open
  CHECK(Fl({A, B}).Says().empty());   // which one is not known
  CHECK(Fl({"/gone.flp"}).Says().empty());
  Fl outside({A});
  outside.files[A] = {10, 7};         // written by something else: the engine compares the stamp
  outside.Idle();
  CHECK(outside.Says() == A && !outside.Current());
}

void TestSaves() {
  Fl fl({A});
  fl.Save(A);
  CHECK(fl.Says() == A && fl.Current());
  // A Save As under the same name into another folder, then a write to the old file by something else.
  fl.Begin(B);
  CHECK(fl.Says() == "...");
  fl.Idle();
  CHECK(fl.Says() == "...");          // B~ is still there
  fl.End(B);
  CHECK(fl.Says() == "...");          // until FL is idle
  fl.files[A] = {30, ++fl.clock};
  fl.Idle();
  CHECK(fl.Says() == B && fl.Current());
  fl.files[A] = {31, ++fl.clock};
  fl.Idle();
  CHECK(fl.Says() == B && fl.Current());

  // An autosave leaves the song where it was, known or not. So does one of a song whose own name has the words.
  fl.Save(BACKUP);
  CHECK(fl.Says() == B && fl.Current());
  Fl added({});
  added.Save(BACKUP);
  CHECK(added.Says().empty());
  added.name = "song (autosaved on 27-12-26 at 13h06)";
  added.Save(BACKUP);
  CHECK(added.Says() == BACKUP);
  added.name = "other";
  added.Save(BACKUP);                 // not this song's: whoever asks for "other" gets no such file
  CHECK(added.Says() == BACKUP);
}

void TestSavesThatShowNothing() {
  Fl failed({A});
  failed.Begin(B);
  failed.End(B, false);
  failed.Idle();
  CHECK(failed.Says().empty());       // B is as it was
  failed.Save(A);
  CHECK(failed.Says() == A);          // the next save tells

  Fl unseen({A});
  unseen.song->Saving();              // nothing open for writing
  CHECK(unseen.Says().empty());
  Fl untold({A});
  untold.told = false;
  untold.Save(B);
  CHECK(untold.Says().empty());
  Fl two({A});
  two.open.push_back({A + "~", true});
  two.Begin(B);
  CHECK(two.Says().empty());

  Fl overlap({A});
  overlap.Begin(B);
  overlap.open.clear();
  overlap.Begin(A);                   // B~ is still there
  CHECK(overlap.Says().empty());
  Fl quick({A});
  quick.Begin(B);
  quick.End(B);
  quick.Begin(A);                     // no idle between, but B was finished
  quick.End(A);
  quick.Idle();
  CHECK(quick.Says() == A && quick.Current());
}

void TestFlWithoutTheTemporaryFile() {
  Fl fl({A});
  fl.open = {{B, true}};
  fl.files[B] = {1, ++fl.clock};
  fl.song->Saving();
  fl.Idle();
  CHECK(fl.Says() == "...");
  fl.open.clear();
  fl.files[B] = {20, ++fl.clock};
  fl.Idle();
  CHECK(fl.Says() == B && fl.Current());
}

// Every save counts, whatever thread FL makes it on, and each plugin answers under its own number.
void TestCount() {
  const long long before = std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
  SongFile one(Computer{[] { return std::vector<OpenFile>{}; }, [](const std::string &) { return std::nullopt; }}), other;
  const std::string number = one.Answer().substr(0, one.Answer().find(' '));
  CHECK(std::atoll(number.c_str()) >= before && one.Answer() == number + " 0");
  one.Saving();
  std::thread([&] { one.Saving(); }).join();
  CHECK(one.Answer() == number + " 2");
  CHECK(std::atoll(other.Answer().c_str()) > std::atoll(number.c_str()) && other.Now()->saves == other.Answer());
}

void TestThisComputer() {
  namespace fs = std::filesystem;
  const fs::path folder = fs::canonical(fs::temp_directory_path()) /
                          fs::u8path(u8"song file \u00e9\u65e5 " + std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()));
  fs::create_directory(folder);
  const std::string path = (folder / "Song.FLP").u8string();
  const auto one = [&](bool writing) {
    const auto files = bridge_song_file::OpenSongs();
    return files && files->size() == 1 && files->front().path == path + (writing ? "~" : "") && files->front().writing == writing;
  };
  CHECK(!bridge_song_file::StampOf(path));
  CHECK(bridge_song_file::OpenSongs() && bridge_song_file::OpenSongs()->empty());
  FILE *file = bridge_files::Open(path + "~", "wb");
  fputs("song", file);
  CHECK(one(true));
  fclose(file);
  fs::rename(fs::u8path(path + "~"), fs::u8path(path));
  file = bridge_files::Open(path, "rb");

  // A pipe that another thread waits on: asking Windows what it is does not return until that read does.
  int ends[2];
#if defined(_WIN32)
  CHECK(_pipe(ends, 64, _O_BINARY) == 0);
#else
  CHECK(pipe(ends) == 0);
#endif
  char byte = 0;
  std::thread waiting([&] { CHECK(read(ends[0], &byte, 1) == 1); });
  std::this_thread::sleep_for(std::chrono::milliseconds(50));
  CHECK(one(false));
  CHECK(write(ends[1], "x", 1) == 1);
  waiting.join();
  fclose(file);

  const auto stamp = bridge_song_file::StampOf(path);
  CHECK(stamp && stamp->size == 4);
  const long long now = std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::system_clock::now().time_since_epoch()).count();
  CHECK(stamp && std::llabs(now - stamp->modified_ns) < 10000000000LL);  // since 1970, in ns
  fs::remove_all(folder);
}

}  // namespace

int main() {
  TestLoad();
  TestSaves();
  TestSavesThatShowNothing();
  TestFlWithoutTheTemporaryFile();
  TestCount();
  TestThisComputer();
  if (g_failures != 0) return fprintf(stderr, "%d checks failed\n", g_failures), 1;
  printf("bridge_song_file_test passed\n");
  return 0;
}
