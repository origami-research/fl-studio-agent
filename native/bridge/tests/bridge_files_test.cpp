// Standalone Windows smoke for hosts without the FL SDK. Build with
// g++ -std=c++17 -static -Isrc tests/bridge_files_test.cpp -o bridge_files_test.exe
#include <chrono>
#include <fstream>
#include <sstream>
#include <vector>

#include "bridge_files.h"

namespace fs = std::filesystem;

static bool Exercise(const std::string &dir, fs::path expected) {
  bridge_files::MakeDirectory(dir);
  const auto target = dir + "/bridge_heartbeat.txt";
  if (!bridge_files::Replace(target, "first") || !bridge_files::Replace(target, "next")) return false;
  FILE *f = bridge_files::Open(target, "ab");
  if (!f) return false;
  fputs(" tick", f);
  if (fclose(f) != 0) return false;
  // Independently check the actual OS path, not a round trip via the writer.
  std::ifstream input(expected / "bridge_heartbeat.txt", std::ios::binary);
  std::stringstream bytes;
  bytes << input.rdbuf();
  return bytes.str() == "next tick" && !fs::exists(expected / "bridge_heartbeat.txt.tmp");
}

int main() {
  const auto temp = fs::temp_directory_path() /
      ("bridge_paths_" + std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()));
  if (!fs::create_directory(temp)) return 1;
  const std::string name = u8"\u97f3\u697d \U0001F3B6";
#if defined(_WIN32)
  const fs::path component = L"\u97f3\u697d \U0001F3B6";
  if (_wputenv_s(L"FLMCP_SPOOL_ROOT", component.c_str()) ||
      bridge_files::Environment("FLMCP_SPOOL_ROOT") != name) return 2;
#else
  const fs::path component = name;
#endif
  const auto short_dir = temp.u8string() + "/" + name;
  if (!Exercise(short_dir, temp / component)) return 3;
  fs::path expected = temp;
#if defined(_WIN32)
  const auto native = expected.make_preferred().native();
  if (native.compare(0, 4, L"\\\\?\\") != 0) {
    expected = native.compare(0, 2, L"\\\\") == 0 ? L"\\\\?\\UNC\\" + native.substr(2) : L"\\\\?\\" + native;
  }
#endif
  std::vector<fs::path> dirs{expected};
  auto dir = temp.u8string();
  while (dir.size() <= 512) {
    dir += "/" + name;
    expected /= component;
    dirs.push_back(expected);
  }
  if (!fs::create_directories(expected.parent_path())) return 4;
  if (!Exercise(dir, expected)) return 5;
  // MinGW can hang recursively enumerating an extended-length path. Delete
  // exactly the files this test created and leave unexpected files alone.
  if (!fs::remove(expected / "bridge_heartbeat.txt") ||
      !fs::remove(temp / component / "bridge_heartbeat.txt")) return 6;
  for (auto it = dirs.rbegin(); it != dirs.rend(); ++it) {
    if (!fs::remove(*it)) return 7;
  }
  puts("bridge_files_test: Unicode environment, creation, replacement, append and long paths passed");
  return 0;
}
