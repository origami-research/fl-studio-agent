// Test for bridge_gui.h: which thread may call FL, and what counts as the user's input.
// On macOS work handed over from another thread runs on the main thread, and not before its run
// loop gets a turn; FL's run loop is a CFRunLoop, so draining one here is the same mechanism.
// Elsewhere such work does not run at all.
//
// Hand-rolled asserts, no test framework - dependency-free convention.

#include <atomic>
#include <chrono>
#include <cstdio>
#include <memory>
#include <string>
#include <thread>
#include <vector>

#include "bridge_gui.h"

#if defined(__APPLE__)
#include <CoreFoundation/CoreFoundation.h>
#include <pthread.h>
#elif defined(_WIN32)
#include <windows.h>
#endif

namespace {

int g_failures = 0;

#define CHECK(cond)                                                   \
  do {                                                                \
    if (!(cond)) {                                                    \
      fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
      g_failures++;                                                   \
    }                                                                 \
  } while (0)

// One pass of the main run loop, which is what drains libdispatch's main queue.
// Bounded, so a marshal that never arrives fails the test instead of hanging it.
#if defined(__APPLE__)
void DrainMainQueue(double seconds) { CFRunLoopRunInMode(kCFRunLoopDefaultMode, seconds, false); }
#endif

#if defined(_WIN32)
HWND Window(const wchar_t *name) {
  WNDCLASSW kind = {};
  kind.lpfnWndProc = DefWindowProcW;
  kind.hInstance = GetModuleHandleW(nullptr);
  kind.lpszClassName = name;
  RegisterClassW(&kind);
  return CreateWindowExW(WS_EX_NOACTIVATE, name, L"", WS_POPUP | WS_VISIBLE, 0, 0, 100, 100, nullptr, nullptr,
                         kind.hInstance, nullptr);
}

// Shown by its owner. IsWindowVisible also asks whether the desktop is, and a build service has none.
bool Shown(HWND window) { return window != nullptr && (GetWindowLongW(window, GWL_STYLE) & WS_VISIBLE) != 0; }

bool AskWithOwnWindow() {
  bool answer = true;
  std::thread([&] {
    const HWND own = Window(L"SomePluginWindow");
    CHECK(Shown(own));
    answer = bridge_gui::OnGuiThread();
    CHECK(!bridge_gui::RunOnGuiThread([] { CHECK(false); }));
    DestroyWindow(own);
  }).join();
  return answer;
}
#endif

}  // namespace

int main() {
#if defined(_WIN32)
  // --- 0. FL's thread is the one that owns FL's main window, not one that has a window ----------
  // Before FL has its main window nobody is on its thread, this program's first thread included.
  const HWND other = Window(L"SomePluginWindow");
  CHECK(Shown(other));
  CHECK(!bridge_gui::OnGuiThread() && !AskWithOwnWindow());
  CHECK(!bridge_gui::RunOnGuiThread([] { CHECK(false); }));
  const HWND fl = Window(L"TFruityLoopsMainForm");
  CHECK(fl != nullptr);
  CHECK(!AskWithOwnWindow());         // asked first, with a visible window: still refused
  CHECK(bridge_gui::OnGuiThread());  // control: FL's own thread
  CHECK(!AskWithOwnWindow());
#endif

  // --- 1. on the main thread, RunOnGuiThread is a plain call -----------------
  // No queueing, no run loop needed: this is the path FL's own (G) callbacks
  // (Idle_Public) take, and it must stay synchronous so ordering is obvious.
  {
    CHECK(bridge_gui::OnGuiThread());
    bool ran = false;
    bridge_gui::RunOnGuiThread([&ran] { ran = true; });
    CHECK(ran);
  }

#if !defined(__APPLE__)
  // --- 2. off FL's thread the work does not run, and the caller hears that ------------------------
  std::thread([] {
    CHECK(!bridge_gui::OnGuiThread());
    CHECK(!bridge_gui::RunOnGuiThread([] { CHECK(false); }));
  }).join();
#else
  // --- 2. from a worker thread, the work is DEFERRED, not run inline ---------
  // The deadlock was a mixer-thread callback reaching into FL. The whole fix is
  // that such a thread hands the work over and returns immediately.
  {
    std::atomic<bool> ran{false};
    std::atomic<bool> saw_gui_thread{false};
    std::atomic<bool> handover_returned{false};
    std::thread worker([&] {
      CHECK(!bridge_gui::OnGuiThread());
      const bool taken = bridge_gui::RunOnGuiThread([&] {
        saw_gui_thread.store(bridge_gui::OnGuiThread());
        ran.store(true);
      });
      CHECK(taken);
      handover_returned.store(true);
    });
    worker.join();
    CHECK(handover_returned.load());
    CHECK(!ran.load());  // nothing runs until the run loop gets a turn
    DrainMainQueue(1.0);
    CHECK(ran.load());
    CHECK(saw_gui_thread.load());
  }

  // --- 3. queued work keeps its state alive across the handover --------------
  // The Bridge queues a shared_ptr copy so a pump outlives the plugin instance
  // that asked for it; this is that ownership contract in miniature.
  {
    auto owned = std::make_shared<std::string>("survives");
    std::weak_ptr<std::string> watch = owned;
    std::string seen;
    std::thread worker([&] {
      bridge_gui::RunOnGuiThread([owned, &seen] { seen = *owned; });
    });
    worker.join();
    owned.reset();  // the caller lets go before the work has run
    CHECK(!watch.expired());
    DrainMainQueue(1.0);
    CHECK(seen == "survives");
    CHECK(watch.expired());  // and released once it has
  }

  // --- 4. many handovers all arrive, in order --------------------------------
  // A burst of ticks must not drop or reorder pumps.
  {
    std::vector<int> order;
    std::thread worker([&] {
      for (int i = 0; i < 32; ++i) bridge_gui::RunOnGuiThread([&order, i] { order.push_back(i); });
    });
    worker.join();
    DrainMainQueue(1.0);
    CHECK(order.size() == 32);
    bool sequential = true;
    for (size_t i = 0; i < order.size(); ++i) {
      if (order[i] != static_cast<int>(i)) sequential = false;
    }
    CHECK(sequential);
  }
#endif

  // --- 5. from when input counts against an edit ---------------------------------------------------
  {
    using Window = bridge_gui::InputWindow;
    constexpr long long ms = 1'000'000;
    Window calm;
    for (long long at = 1000 * ms; at <= 3000 * ms; at += 50 * ms) calm.Idle(at);
    calm.Open(3010 * ms);
    CHECK(calm.since() == 3010 * ms - Window::kSettle);
    // FL was busy until just now, or still is: what waited since before that counts.
    Window busy;
    busy.Idle(1000 * ms);
    busy.Idle(9000 * ms);
    busy.Open(9010 * ms);
    CHECK(busy.since() == 1000 * ms - Window::kSettle);
    Window still;
    still.Idle(1000 * ms);
    still.Open(9000 * ms);
    CHECK(still.since() == 1000 * ms - Window::kSettle);
    // Long over.
    for (long long at = 9050 * ms; at <= 12000 * ms; at += 50 * ms) busy.Idle(at);
    busy.Open(12010 * ms);
    CHECK(busy.since() == 12010 * ms - Window::kSettle);
  }

#if defined(_WIN32)
  // --- 6. a key FL takes off its queue counts; one it only looked at, or a timer, does not --------
  {
    const auto now = [] {
      return static_cast<long long>(std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::steady_clock::now().time_since_epoch()).count());
    };
    const auto take = [](UINT how) {
      MSG message;
      return PeekMessageW(&message, nullptr, 0, 0, how) != 0;
    };
    for (int i = 0; i < 100 && take(PM_REMOVE); ++i) {}
    bridge_gui::InputWatch input;
    CHECK(input.Any(now(), now()));  // not watching yet: may have been anything
    input.Idle(now());
    std::this_thread::sleep_for(std::chrono::milliseconds(5));
    long long since = now();
    CHECK(!input.Any(since, now()));
    PostMessageW(fl, WM_APP, 0, 0);
    CHECK(take(PM_REMOVE) && !input.Any(since, now()));
    for (const UINT message : {WM_KEYDOWN, WM_LBUTTONDOWN, WM_MOUSEWHEEL}) {
      std::this_thread::sleep_for(std::chrono::milliseconds(5));
      since = now();
      PostMessageW(fl, message, 0, 0);
      CHECK(take(PM_NOREMOVE) && !input.Any(since, now()));
      for (int i = 0; i < 100 && take(PM_REMOVE); ++i) {}
      CHECK(input.Any(since, now()));
    }
  }
  DestroyWindow(fl);
  DestroyWindow(other);
#endif

  if (g_failures == 0) {
    printf("bridge_gui_test: all checks passed\n");
    return 0;
  }
  fprintf(stderr, "bridge_gui_test: %d failure(s)\n", g_failures);
  return 1;
}
