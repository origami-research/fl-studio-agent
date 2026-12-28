#include "bridge_gui.h"

#include <atomic>
#include <chrono>
#include <utility>

#if defined(__APPLE__)
#include <ApplicationServices/ApplicationServices.h>
#include <dispatch/dispatch.h>
#include <pthread.h>
#include <unistd.h>
#elif defined(_WIN32)
#include <windows.h>
#else
#include <unistd.h>
#endif

namespace bridge_gui {

#if defined(__APPLE__)

bool OnGuiThread() { return pthread_main_np() != 0; }

bool RunOnGuiThread(std::function<void()> fn) {
  if (OnGuiThread()) {
    fn();
    return true;
  }
  // libdispatch's main queue is drained by the main thread's run loop, which
  // every Cocoa app (FL included) runs continuously. dispatch_async_f rather
  // than a block literal: plain C++, no Blocks runtime, and the heap-owned
  // std::function keeps the callable alive until it has run exactly once.
  auto *owned = new std::function<void()>(std::move(fn));
  dispatch_async_f(dispatch_get_main_queue(), owned, [](void *context) {
    auto *queued = static_cast<std::function<void()> *>(context);
    (*queued)();
    delete queued;
  });
  return true;
}

namespace {

// Asked of the window server: AppKit's own answer changes only once FL handles its events.
bool InFront() {
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
  ProcessSerialNumber front;
  pid_t pid = 0;
  return GetFrontProcess(&front) != noErr || GetProcessPID(&front, &pid) != noErr || pid == getpid();
#pragma clang diagnostic pop
}

}  // namespace

InputWatch::InputWatch() = default;
InputWatch::~InputWatch() = default;
void InputWatch::Idle(long long now) {
  if (InFront()) in_front_ = now;
}
bool InputWatch::Any(long long since, long long now) const {
  if (in_front_ < since && !InFront()) return false;
  for (CGEventType type : {kCGEventKeyDown, kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGEventRightMouseDown,
                           kCGEventRightMouseUp, kCGEventOtherMouseDown, kCGEventOtherMouseUp, kCGEventScrollWheel}) {
    const double seconds = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, type);
    if (!(seconds * 1e9 > static_cast<double>(now - since))) return true;
  }
  return false;
}

#elif defined(_WIN32)

namespace {

std::atomic<DWORD> gui_thread{0};
std::atomic<long long> last_input{0};
int watches = 0;       // GUI thread only, as FL makes and destroys plugins there
HHOOK hook = nullptr;  // GUI thread only

// FL's own main window, in this process: another FL may be open.
DWORD MainWindowThread() {
  for (HWND window = nullptr; (window = FindWindowExW(nullptr, window, L"TFruityLoopsMainForm", nullptr)) != nullptr;) {
    DWORD process = 0;
    const DWORD thread = GetWindowThreadProcessId(window, &process);
    if (process == GetCurrentProcessId()) return thread;
  }
  return 0;
}

bool IsInput(UINT message) {
  switch (message) {
    case WM_KEYDOWN: case WM_SYSKEYDOWN:
    case WM_LBUTTONDOWN: case WM_LBUTTONUP: case WM_LBUTTONDBLCLK:
    case WM_RBUTTONDOWN: case WM_RBUTTONUP: case WM_RBUTTONDBLCLK:
    case WM_MBUTTONDOWN: case WM_MBUTTONUP: case WM_MBUTTONDBLCLK:
    case WM_XBUTTONDOWN: case WM_XBUTTONUP: case WM_XBUTTONDBLCLK:
    case WM_NCLBUTTONDOWN: case WM_NCLBUTTONUP: case WM_NCLBUTTONDBLCLK:
    case WM_NCRBUTTONDOWN: case WM_NCRBUTTONUP:
    case WM_MOUSEWHEEL: case WM_MOUSEHWHEEL:
      return true;
    default:
      return false;
  }
}

LRESULT CALLBACK SeeMessage(int code, WPARAM removed, LPARAM message) {
  if (code >= 0 && removed == PM_REMOVE && IsInput(reinterpret_cast<const MSG *>(message)->message)) {
    last_input.store(std::chrono::duration_cast<std::chrono::nanoseconds>(
                         std::chrono::steady_clock::now().time_since_epoch()).count());
  }
  return CallNextHookEx(nullptr, code, removed, message);
}

}  // namespace

bool OnGuiThread() {
  DWORD thread = gui_thread.load();
  if (thread == 0) gui_thread.store(thread = MainWindowThread());
  return thread == GetCurrentThreadId();
}

bool RunOnGuiThread(std::function<void()> fn) {
  if (!OnGuiThread()) return false;
  fn();
  return true;
}

InputWatch::InputWatch() { ++watches; }
InputWatch::~InputWatch() {
  if (--watches > 0 || hook == nullptr) return;
  UnhookWindowsHookEx(hook);
  hook = nullptr;
}
void InputWatch::Idle(long long now) {
  if (hook != nullptr || !OnGuiThread()) return;
  hook = SetWindowsHookExW(WH_GETMESSAGE, SeeMessage, nullptr, GetCurrentThreadId());
  if (hook != nullptr) last_input.store(now);  // nothing is known of the time before
}
bool InputWatch::Any(long long since, long long) const { return hook == nullptr || last_input.load() >= since; }

#else

// A Linux box running the unit tests: the first thread is the GUI thread, with no run loop to hand
// work to and no input to watch.
bool OnGuiThread() { return getpid() == gettid(); }

bool RunOnGuiThread(std::function<void()> fn) {
  if (!OnGuiThread()) return false;
  fn();
  return true;
}

InputWatch::InputWatch() = default;
InputWatch::~InputWatch() = default;
void InputWatch::Idle(long long) {}
bool InputWatch::Any(long long, long long) const { return true; }

#endif

void InputWindow::Idle(long long now) {
  if (last_idle_ != 0 && now - last_idle_ > kBusy) {
    busy_from_ = last_idle_;
    busy_to_ = now;
  }
  last_idle_ = now;
}

void InputWindow::Open(long long now) {
  if (last_idle_ != 0 && now - last_idle_ > kBusy) Idle(now);  // busy until this very moment
  since_ = now - kSettle;
  if (busy_to_ != 0 && busy_to_ > since_) since_ = busy_from_ - kSettle;
}

}  // namespace bridge_gui
