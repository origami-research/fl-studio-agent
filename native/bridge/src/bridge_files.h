#pragma once

// Paths on the wire and in the Bridge are UTF-8. Never pass their bytes to
// the Windows ANSI APIs, or change the host application's locale.
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <string>

#if defined(_WIN32)
#include <direct.h>
#include <windows.h>
#else
#include <sys/stat.h>
#endif

namespace bridge_files {

inline std::string Environment(const char *name) {
#if defined(_WIN32)
  const std::wstring key(name, name + std::char_traits<char>::length(name));
  const wchar_t *value = _wgetenv(key.c_str());
  return value ? std::filesystem::path(value).u8string() : "";
#else
  const char *value = std::getenv(name);
  return value ? value : "";
#endif
}

#if defined(_WIN32)
// "" when the name is not text: Windows allows half of a UTF-16 pair in one.
inline std::string Utf8(const std::wstring &name) {
  const auto convert = [&](char *to, int room) {
    return WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, name.data(), static_cast<int>(name.size()), to, room, nullptr, nullptr);
  };
  std::string text(static_cast<std::size_t>(convert(nullptr, 0)), '\0');
  convert(text.data(), static_cast<int>(text.size()));
  return text;
}
#endif

inline std::filesystem::path Native(const std::string &utf8) {
  auto path = std::filesystem::u8path(utf8);
#if defined(_WIN32)
  // Redirected settings can exceed MAX_PATH even when FL itself has no
  // long-path manifest. Extended paths require native separators.
  path.make_preferred();
  const auto &s = path.native();
  if (s.size() >= 248 && path.is_absolute() && s.compare(0, 4, L"\\\\?\\") != 0 &&
      s.compare(0, 4, L"\\\\.\\") != 0) {
    if (s.compare(0, 2, L"\\\\") == 0) return L"\\\\?\\UNC\\" + s.substr(2);
    return L"\\\\?\\" + s;
  }
#endif
  return path;
}

inline FILE *Open(const std::string &path, const char *mode) {
#if defined(_WIN32)
  const std::wstring flags(mode, mode + std::char_traits<char>::length(mode));
  return _wfopen(Native(path).c_str(), flags.c_str());
#else
  return fopen(path.c_str(), mode);
#endif
}

inline void MakeDirectory(const std::string &path) {
#if defined(_WIN32)
  _wmkdir(Native(path).c_str());
#else
  mkdir(path.c_str(), 0755);
#endif
}

// Publish a complete heartbeat, response or ledger in one rename. A failed
// flush must leave the last complete file in place.
inline bool Replace(const std::string &path, const std::string &text) {
  const std::string tmp = path + ".tmp";
  FILE *f = Open(tmp, "wb");
  if (f == nullptr) return false;
  const size_t written = fwrite(text.data(), 1, text.size(), f);
  std::error_code ec;
  if (fclose(f) == 0 && written == text.size()) {
#if defined(_WIN32)
    if (MoveFileExW(Native(tmp).c_str(), Native(path).c_str(), MOVEFILE_REPLACE_EXISTING)) return true;
#else
    std::filesystem::rename(Native(tmp), Native(path), ec);
    if (!ec) return true;
#endif
  }
  std::filesystem::remove(Native(tmp), ec);
  return false;
}

}  // namespace bridge_files
