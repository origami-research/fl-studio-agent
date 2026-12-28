#pragma once

// Which file the open song is. FL names the open song without its folder and has no call that gives it,
// so a Save As under the same name into another folder looks the same from every side. But FL itself
// opens the file: it reads the song's .flp while it loads this plugin, and it writes <song>.flp~ while it
// asks this plugin for its settings, then renames that file. What FL has open at those two moments is
// the evidence. A save that shows no file ends what was known.
#include <functional>
#include <mutex>
#include <optional>
#include <string>
#include <vector>

namespace bridge_song_file {

struct OpenFile {
  std::string path;
  bool writing = false;
};

struct Stamp {
  unsigned long long size = 0;
  long long modified_ns = 0;  // since 1970, as Python's st_mtime_ns has it
  bool operator==(const Stamp &other) const { return size == other.size && modified_ns == other.modified_ns; }
};

// The .flp and .flp~ files this process has open, or nullopt when the system did not say.
std::optional<std::vector<OpenFile>> OpenSongs();
std::optional<Stamp> StampOf(const std::string &path);  // nullopt: no such file

struct Computer {
  std::function<std::optional<std::vector<OpenFile>>()> songs = OpenSongs;
  std::function<std::optional<Stamp>(const std::string &)> stamp = StampOf;
};

// What the heartbeat says: SongFile::Answer at that moment, and the file when FL showed it.
struct Report {
  std::string saves;
  std::string path;  // "" when not known
  Stamp stamp;       // of the file as FL read or wrote it
};

// One per plugin instance.
class SongFile {
 public:
  explicit SongFile(Computer computer = {});
  void Loading();  // FL is making this plugin
  void Saving();   // FL asks for this plugin's settings, which it does in every save
  // FL is idle, so its last save is over once the temporary file is gone. `name` is the open song's.
  void Idle(const std::optional<std::string> &name);
  // "<this plugin's number> <saves>". No other instance has that number while this FL runs, even one FL made
  // after it unloaded the Bridge.
  std::string Answer() const;
  std::optional<Report> Now() const;  // nullopt while FL is still writing

 private:
  struct Written {
    std::string path;
    bool renamed = false;         // FL writes <path>~ first
    std::optional<Stamp> before;  // the file it replaces
  };
  std::string Count() const;
  void Settle();

  const Computer computer_;
  const long long number_;
  mutable std::mutex mutex_;
  int saves_ = 0;
  std::string name_;
  std::optional<Written> writing_;
  std::string path_;
  Stamp stamp_;
};

}  // namespace bridge_song_file
