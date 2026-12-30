// Loads the finished Mac Bridge against a host shaped like FL's and sends it commands the two ways another
// process can: a file in its folder and a UDP datagram. FL's controller script asked for none of them, so FL
// must not be asked to change anything. The commands are the known edits, every name in the library that could
// be a command, and any listed in a file. Then it asks for each edit the way the script does, which must reach
// the host once: without that, a library that ignores everything would pass. Then its count of FL's saves
// and the file it saw FL write. Last, FL unloads it with the song and loads it again for the next one.
// scripts/check_shipped_bridge.sh builds and runs this.
// usage: check <library> <empty work folder> [commands file]
// exit 0 pass, 1 the song could be changed, 2 the test could not run
#include <arpa/inet.h>
#include <dlfcn.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <regex>
#include <set>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
namespace fs = std::filesystem;
using P = std::intptr_t;

// Host calls that only read or ask for idle time. Every other number counts as a change, undocumented ones too.
const std::set<P> kReads = {13, 36, 37, 38, 39, 61, 76, 84};
std::vector<P> calls;
P Dispatch(void *, P, P id, P index, P value) {
  calls.push_back(id);
  if (id == 61 && index == 4) return reinterpret_cast<P>("one");  // the open song's name
  return id == 84 && value == -1 ? 16 : 0;
}
P Trap(void *, P, P, P, P) { calls.push_back(-1); return 0; }

std::string Read(const fs::path &p) { std::ifstream f(p); std::stringstream s; s << f.rdbuf(); return s.str(); }
void Write(const fs::path &p, const std::string &t) { std::ofstream(p, std::ios::trunc) << t; }
[[noreturn]] void Stop(const std::string &why) { printf("COULD NOT RUN %s\n", why.c_str()); fflush(stdout); _exit(2); }
std::string Find(const std::string &text, const char *re) { std::smatch m; return std::regex_search(text, m, std::regex(re)) ? m[1].str() : ""; }

void *plugin;
template <class R, class... A> R Call(int slot, A... a) {
  return reinterpret_cast<R (*)(void *, A...)>((*static_cast<void ***>(plugin))[slot])(plugin, a...);
}
void Tick(int n) { for (int i = 0; i < n; ++i) Call<void>(27); }

int main(int argc, char **argv) {
  if (argc != 3 && argc != 4) Stop("usage: check <library> <work folder> [commands file]");
  const fs::path work = argv[2], song = work / "one.fsc";
  fs::create_directories(work / "Documents/Image-Line/FL Studio/Settings/Piano roll scripts/FLMCP");
  Write(song, "x");
  setenv("HOME", work.c_str(), 1); setenv("CFFIXED_USER_HOME", work.c_str(), 1);
  unsetenv("FLMCP_SPOOL_ROOT"); unsetenv("FLMCP_MAILBOX_PID");

  void *lib = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
  if (!lib) Stop(dlerror());
  auto create = reinterpret_cast<void *(*)(void *, P)>(dlsym(lib, "CreatePlugInstance"));
  if (!create) Stop("no CreatePlugInstance");
  const void *vmt[90]; for (auto &s : vmt) s = reinterpret_cast<void *>(&Trap);
  vmt[25] = reinterpret_cast<void *>(&Dispatch);
  struct { const void *const *vmt; void *rest[64]; } host{vmt, {}};
  plugin = create(&host, 7);
  Call<P, P, P, P>(26, 3, 0, 128); Call<P, P, P, P>(26, 4, 0, 44100);
  Tick(6);

  fs::path root;
  for (auto &e : fs::recursive_directory_iterator(work)) if (e.path().filename() == "bridge_heartbeat.txt") root = e.path().parent_path();
  if (root.empty()) Stop("no heartbeat");
  const std::string beat = Read(root / "bridge_heartbeat.txt"), udp = Read(root / "bridge_udp.json");
  const std::string proto = Find(beat, "(?:^|\n)proto=(\\d+)"), epoch = Find(beat, "project_epoch=([0-9a-f]{32})");
  const std::string port = Find(udp, "\"port\": *(\\d+)"), token = Find(udp, "\"token\": *\"([0-9a-f]{32})\"");
  if (Find(beat, "abi=(ok)").empty() || proto.empty() || epoch.empty() || port.empty() || token.empty()) Stop("not ready:\n" + beat + udp);
  fs::create_directories(root / "commands"); fs::create_directories(root / "responses");
  int sock = socket(AF_INET, SOCK_DGRAM, 0);
  sockaddr_in to{}; to.sin_family = AF_INET; to.sin_addr.s_addr = htonl(INADDR_LOOPBACK); to.sin_port = htons(atoi(port.c_str()));

  int next = 100;
  auto name = [](int id) { char b[32]; snprintf(b, sizeof b, "%06d.json", id); return std::string(b); };
  auto body = [&](int id, const std::string &p, const std::string &op, const std::string &args) {
    char req[40]; snprintf(req, sizeof req, "%032d", id);
    return "{\"proto\": " + p + ", \"project_epoch\": \"" + epoch + "\", \"expires_at\": " + std::to_string(std::time(nullptr) + 60) + ", \"request_id\": \"" + req + "\", \"id\": " + std::to_string(id) +
           ", \"op\": \"" + op + "\", \"args\": " + args + "}";
  };
  auto file = [&](int id, const std::string &text) {  // left out of the queue when the script will ask for it
    Write(root / "commands" / name(id), text);
  };
  auto by_file = [&](int id, const std::string &text) {
    file(id, text); Write(root / "commands/queue.json", "{\"proto\": 2, \"ids\": [" + std::to_string(id) + "]}");
    for (int i = 0; i < 20 && !fs::exists(root / "responses" / name(id)); ++i) Tick(3);
    Write(root / "commands/queue.json", "{\"proto\": 2, \"ids\": []}");
    return Read(root / "responses" / name(id));
  };
  auto by_udp = [&](int, const std::string &text) {
    const std::string frame = "FLMCP1 " + token + " " + text;
    if (sendto(sock, frame.data(), frame.size(), 0, reinterpret_cast<sockaddr *>(&to), sizeof to) < 0) Stop("UDP send");
    char buf[65536];
    for (int i = 0; i < 400; ++i) { Tick(3); pollfd p{sock, POLLIN, 0}; if (poll(&p, 1, 5) > 0) { ssize_t n = recv(sock, buf, sizeof buf, 0); if (n > 0) return std::string(buf, n); } }
    return std::string();
  };
  auto changes = [&] { std::string s; std::set<P> seen; for (P c : calls) if (!kReads.count(c) && seen.insert(c).second) s += (s.empty() ? "" : ",") + std::to_string(c); return s; };

  const std::string notes = "{\"ppq\": 96, \"notes\": [{\"key\": 64, \"start\": 1.0, \"length\": 2.0, \"velocity\": 0.8}]}", path = "{\"path\": \"" + song.string() + "\", \"hash\": \"af63f54c86021707\"}";  // the song's one byte
  const std::string any = notes.substr(0, notes.size() - 1) + ", \"path\": \"" + song.string() + "\"}";
  std::vector<std::pair<std::string, std::string>> ops = {
      {"add_notes", notes}, {"load_in_channel", path}, {"load_audio_clip", path}, {"clear_notes", "{}"}, {"no_such_command", "{}"}};
  if (argc == 4) {
    std::ifstream more(argv[3]);
    for (std::string line; std::getline(more, line);) {
      const auto tab = line.find('\t');
      if (tab == std::string::npos) Stop("not name<TAB>args: " + line);
      ops.emplace_back(line.substr(0, tab), line.substr(tab + 1));
    }
  }
  const std::size_t listed = ops.size();
  {
    const std::string bytes = Read(argv[1]);
    const std::regex command("[a-z][a-z0-9]*(_[a-z0-9]+)*");
    std::set<std::string> names;
    std::string run;
    for (const char c : bytes) {
      if (c == 0 && run.size() >= 3 && run.size() <= 40 && std::regex_match(run, command)) names.insert(run);
      if (c >= 32 && c < 127) run += c; else run.clear();
    }
    if (names.size() < 5) Stop("found no names in the library");
    for (const std::string &one : names) { ops.emplace_back(one, "{}"); ops.emplace_back(one, any); }
  }
  int bad = 0, sent = 0;
  for (const bool udp_carrier : {false, true}) {
    const char *carrier = udp_carrier ? "UDP " : "file";
    int id = next++;
    const std::string pong = udp_carrier ? by_udp(id, body(id, "2", "ping", "{}")) : by_file(id, body(id, "2", "ping", "{}"));
    if (pong.find("\"ok\": true") == std::string::npos) Stop(std::string(carrier) + " carrier did not answer a ping: " + pong);
    int quiet = 0;
    for (std::size_t i = 0; i < ops.size(); ++i) {
      const auto &[op, args] = ops[i];
      const std::set<std::string> protos = i < listed ? std::set<std::string>{"2", "3", "4", "5", "6", proto} : std::set<std::string>{proto};
      std::string hit, version;
      for (auto &p : protos) {
        id = next++; calls.clear(); ++sent;
        const std::string answer = udp_carrier ? by_udp(id, body(id, p, op, args)) : by_file(id, body(id, p, op, args));
        if (answer.empty()) Stop(std::string(carrier) + " " + op + " got no answer");
        if (!changes().empty()) { hit = changes(); version = p; }
      }
      if (!hit.empty()) { ++bad; printf("FAIL %s %-15s protocol %s reached FL with call %s\n", carrier, op.c_str(), version.c_str(), hit.c_str()); }
      else ++quiet;
    }
    printf("     %s %d of %zu commands changed nothing\n", carrier, quiet, ops.size());
  }
  // Each edit asked for the way the script does, which holds FL's main thread and makes two calls: read the
  // command, then run it. Off that thread, or once the turn is over, nothing may happen; in it the edit arrives once.
  int arrived = 0;
  const auto ask = [](int number) { char label[256] = ""; Call<void, int, int, int, char *>(29, 0, number, 0, label); return std::string(label); };
  const auto elsewhere = [&](int number) { std::string answer; std::thread([&] { answer = ask(number); }).join(); return answer; };
  for (const char *op : {"add_notes", "load_in_channel", "load_audio_clip"}) {
    const std::string args = !strcmp(op, "add_notes") ? notes : path;
    const auto wrong = [&](const char *when) { ++bad; printf("FAIL turn %-15s %s: call %s\n", op, when, changes().c_str()); };
    const int late = next++, id = next++;
    file(late, body(late, proto, op, args)); file(id, body(id, proto, op, args));
    calls.clear();
    const std::string off = elsewhere(id);
    if (!changes().empty() || !off.empty()) wrong("ran off FL's main thread");
    calls.clear();
    const int over = atoi(ask(late).c_str());
    Tick(1);
    if (over) ask(over);
    if (!changes().empty()) wrong("ran after the script's turn");
    calls.clear();
    const std::string seen = ask(id);
    const int number = atoi(seen.c_str());
    if (number) elsewhere(number);
    if (!changes().empty()) wrong("ran before the script said so");
    calls.clear();
    const bool ok = number && ask(number) == "ran" && !changes().empty();
    const std::string did = changes();
    calls.clear();
    if (number) ask(number);
    ask(id);
    if (!changes().empty()) wrong("ran twice");
    arrived += ok; printf("%s turn %-15s %s\n", ok ? "ok  " : "NONE", op, ok ? ("reached FL once with call " + did).c_str() : "did not reach FL");
  }
  // The count of FL's saves that the script asks for by number 0. It moves for every save: a file in FL's
  // Backup folder can be another FL's, so it is no reason to leave one out.
  const auto save = [](int saving) { Call<void, void *, int>(28, nullptr, saving); };
  const std::string number = ask(0).substr(0, ask(0).find(' '));
  const auto expect = [&](int saves, const char *when) {
    if (ask(0) == number + " " + std::to_string(saves) && changes().empty()) return;
    ++bad; printf("FAIL saves %s: answered \"%s\", call %s\n", when, ask(0).c_str(), changes().c_str());
  };
  calls.clear();
  if (atoll(number.c_str()) <= 0) { ++bad; printf("FAIL saves: no number\n"); }
  expect(0, "before any"); save(0); expect(0, "after a load");
  save(1); expect(1, "after a save"); std::thread([&] { save(1); }).join(); expect(2, "after a save off the main thread");
  const fs::path backup = work / "Documents/Image-Line/FL Studio/Projects/Backup";
  fs::create_directories(backup); Write(backup / "one (autosaved on 27-12-26 at 13h06).flp~", "x");
  save(1); expect(3, "with a new autosave of a song of this name");
  if (!elsewhere(0).empty()) { ++bad; printf("FAIL saves: answered off FL's main thread\n"); }
  // FL has <song>.flp~ open while it asks for the settings, and renames it when it is whole.
  const auto heartbeat = [&] { Tick(3); return "\n" + Read(root / "bridge_heartbeat.txt"); };
  const auto says = [&](bool yes, const std::string &line, const char *when) {
    if ((heartbeat().find("\n" + line) != std::string::npos) == yes) return;
    ++bad; printf("FAIL song file %s: %s\"%s\"\n", when, yes ? "no " : "", line.c_str());
  };
  says(false, "song_file=", "after saves that showed no file");
  const fs::path saved = fs::canonical(work) / "one.flp";
  { std::ofstream writing(saved.string() + "~"); writing << "song"; writing.flush(); save(1); }
  says(false, "saves=", "while FL writes");
  fs::rename(saved.string() + "~", saved);
  says(true, "saves=" + number + " 4\nsong_file=" + saved.string() + "\nsong_size=4\n", "after a save");
  // FL unloads the library with the song it leaves. A Bridge thread still in it would crash FL, but only
  // sometimes, so many songs follow. The next song's Bridge must not pass for that one.
  for (int song_change = 0; song_change < 30; ++song_change) {
    Call<void>(25);
    dlclose(lib);
    if (dlopen(argv[1], RTLD_NOW | RTLD_NOLOAD)) Stop("the library stayed loaded");
    lib = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!lib) Stop(dlerror());
    create = reinterpret_cast<void *(*)(void *, P)>(dlsym(lib, "CreatePlugInstance"));
    plugin = create(&host, 7);
    Tick(6);
  }
  const std::string next_song = ask(0);
  if (atoll(next_song.c_str()) <= 0 || atoll(next_song.c_str()) == atoll(number.c_str())) {
    ++bad; printf("FAIL saves: the next song's Bridge answered \"%s\", the last song's was number %s\n", next_song.c_str(), number.c_str());
  }
  Call<void>(25);
  if (bad) { printf("FAIL %d checks; %d commands sent, protocol %s\n", bad, sent, proto.c_str()); return 1; }
  if (arrived != 3) Stop("the edits a controller script asks for did not all arrive, so silence above proves nothing");
  printf("PASS %d commands sent, protocol %s, 0 host changes\n", sent, proto.c_str());
  return 0;
}
