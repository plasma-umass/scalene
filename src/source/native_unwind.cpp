// Native (C/C++) stack unwinder for Scalene.
//
// Two collection paths:
//
//   1. Direct (Python-callable): unwind_native_stack(max_frames=64)
//      Walks the calling thread's native stack synchronously. Useful for
//      diagnostics from Python; not what production CPU sampling uses,
//      because by the time CPython dispatches a Python-level signal handler
//      the C extension that was running has already returned.
//
//   2. Signal-handler path (the production path):
//        install_signal_unwinder(sig)   - register a C-level sigaction
//                                          handler that chains to whatever
//                                          handler was previously installed
//                                          (typically CPython's trampoline).
//        drain_native_stack_buffer()    - called from the Python signal
//                                          handler, returns a list of stack
//                                          tuples captured since last drain.
//      The C handler runs synchronously inside OS signal delivery, so the
//      unwound stack reflects the actually-interrupted user code (e.g. a
//      numpy call still in progress). It writes raw IPs into a fixed-size
//      lock-free ring buffer; the Python handler later drains it.
//
//   resolve_ip(ip) -> (module, symbol, offset) | None
//      via dladdr(); called at report time, not in the signal handler.
//
// Backends:
//   Linux:   vendored libunwind (UNW_LOCAL_ONLY for the direct path,
//            unw_init_local2 + UNW_INIT_SIGNAL_FRAME for the signal path).
//   macOS:   _Unwind_Backtrace from <unwind.h> (signal-safe; from a real
//            sigaction handler it walks the interrupted stack).
//   Windows: stub; both paths return empty. Windows instead gets the
//            native CPU timer thread below (start_cpu_timer_thread).

#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <stddef.h>
#include <time.h>

#if defined(__linux__)
#  define UNW_LOCAL_ONLY
#  include <libunwind.h>
#  include <dlfcn.h>
#  include <signal.h>
#  include <sys/time.h>
#  define SCALENE_UNWIND_AVAILABLE 1
#elif defined(__APPLE__)
#  include <unwind.h>
#  include <dlfcn.h>
#  include <signal.h>
#  include <sys/time.h>
#  define SCALENE_UNWIND_AVAILABLE 1
#else
#  define SCALENE_UNWIND_AVAILABLE 0
#endif

#if defined(_WIN32)
#  ifndef WIN32_LEAN_AND_MEAN
#    define WIN32_LEAN_AND_MEAN
#  endif
#  include <windows.h>
#  include <signal.h>
#endif

// For pthread_kill and gettid
#if defined(__linux__)
#  include <sys/syscall.h>
#  include <unistd.h>
#  include <pthread.h>
#elif defined(__APPLE__)
#  include <pthread.h>
#endif

#include "frame_peek.h"

// -------- Where the main thread was at each arrival (#466) --------
//
// CPython runs the Python handler at its next safe point (a call's return,
// a loop back-edge), which can be lines later than where the signal
// arrived: `x @ y` alone on a line was charged to the next line that calls
// something, together with that call's time. So every arrival is recorded
// (up to kMaxArrivals) with the main thread's code object and bytecode
// offset (scalene_peek_frame), read on the main thread itself (Unix: only
// when the signal landed there; Windows: the timer thread suspends it), and
// while the Python handler is pending, the CPU timer keeps firing (re-armed
// here) so that a long stretch of C code spanning several lines is sampled
// on each of them. consume_arrival() hands them all over; it always runs on
// the main thread, so it also refreshes the main thread's identity.
constexpr int kMaxArrivals = 64;
struct ArrivalRecord {
  std::atomic<int> ready{0};
  int64_t wall_ns = 0;
  int64_t cpu_ns = 0;
  uintptr_t code = 0;  // 0: location unknown
  int offset = -1;
};
ArrivalRecord g_arrivals[kMaxArrivals];
std::atomic<int> g_arrival_count{0};
// Microseconds to re-arm ITIMER_VIRTUAL with after an arrival the Python
// handler hasn't consumed yet; 0: don't re-arm.
std::atomic<long> g_rearm_us{0};

std::atomic<PyThreadState*> g_main_tstate{nullptr};
#if SCALENE_UNWIND_AVAILABLE
pthread_t g_main_pthread;
std::atomic<bool> g_main_pthread_set{false};
#endif

// scalene_peek_frame, from scalene._frame_peek (null: no locations).
std::atomic<scalene_peek_frame_fn> g_peek{nullptr};
bool g_peek_tried = false;  // only touched with the GIL held

// Called with the GIL held, never from a signal handler.
void note_main_thread() {
  if (!g_peek_tried) {
    g_peek_tried = true;
    // PyCapsule_Import only follows attributes from the top-level package,
    // so import the submodule first.
    PyObject* mod = PyImport_ImportModule("scalene._frame_peek");
    Py_XDECREF(mod);
    void* fn =
        mod == nullptr ? nullptr : PyCapsule_Import(SCALENE_FRAME_PEEK_CAPSULE, 0);
    if (fn == nullptr) {
      PyErr_Clear();  // timing still works without locations
    } else {
      g_peek.store(reinterpret_cast<scalene_peek_frame_fn>(fn),
                   std::memory_order_release);
    }
  }
  g_main_tstate.store(PyThreadState_Get(), std::memory_order_release);
#if SCALENE_UNWIND_AVAILABLE
  if (!g_main_pthread_set.load(std::memory_order_acquire) ||
      !pthread_equal(g_main_pthread, pthread_self())) {
    g_main_pthread_set.store(false, std::memory_order_release);
    g_main_pthread = pthread_self();
    g_main_pthread_set.store(true, std::memory_order_release);
  }
#endif
}

// Appends an arrival, with where tstate's innermost frame is (if tstate is
// given and readable). Returns its index, or -1 if the buffer is full.
// Async-signal-safe.
int record_arrival_at(int64_t wall_ns, int64_t cpu_ns, uintptr_t code,
                      int offset) {
  int k = g_arrival_count.fetch_add(1, std::memory_order_acq_rel);
  if (k >= kMaxArrivals) return -1;
  ArrivalRecord& r = g_arrivals[k];
  r.wall_ns = wall_ns;
  r.cpu_ns = cpu_ns;
  r.code = code;
  r.offset = offset;
  r.ready.store(1, std::memory_order_release);
  return k;
}

int record_arrival(int64_t wall_ns, int64_t cpu_ns, PyThreadState* tstate) {
  uintptr_t code = 0;
  int offset = -1;
  scalene_peek_frame_fn peek = g_peek.load(std::memory_order_acquire);
  if (tstate == nullptr || peek == nullptr || !peek(tstate, &code, &offset)) {
    code = 0;
    offset = -1;
  }
  return record_arrival_at(wall_ns, cpu_ns, code, offset);
}

// ((wall age s, CPU age s, code id, offset), ...) for the arrivals recorded
// since the last call, oldest first, clearing them. The code id is the
// address of the code object (id() in Python), 0 if unknown.
PyObject* take_arrivals(int64_t now_wall, int64_t now_cpu) {
  int n = g_arrival_count.exchange(0, std::memory_order_acq_rel);
  if (n > kMaxArrivals) n = kMaxArrivals;
  PyObject* list = PyList_New(0);
  if (list == nullptr) return nullptr;
  for (int i = 0; i < n; i++) {
    ArrivalRecord& r = g_arrivals[i];
    if (r.ready.exchange(0, std::memory_order_acquire) == 0) continue;
    PyObject* item = Py_BuildValue(
        "(ddKi)", (now_wall - r.wall_ns) / 1e9, (now_cpu - r.cpu_ns) / 1e9,
        static_cast<unsigned long long>(r.code), r.offset);
    if (item == nullptr || PyList_Append(list, item) != 0) {
      Py_XDECREF(item);
      Py_DECREF(list);
      return nullptr;
    }
    Py_DECREF(item);
  }
  return list;
}

namespace {

constexpr int kMaxStackDepth = 64;
constexpr int kRingSize = 4096;  // power of 2; must outpace one drain interval
constexpr int kPerThreadRingSize = 1024;  // per-thread sampling ring
constexpr int kMaxTrackedThreads = 256;   // max threads we track for sampling

// Per-tick cap on threads pthread_kill'd from signal_all_threads().
// Each signaled thread runs the per-thread sampler (stack unwind + ring
// write); measured on M1 at ~12 us per signaled thread. Without a cap,
// a process with hundreds of registered threads sees signal_all_threads
// dominate CPU at the 100 Hz cpu-sampling cadence. We walk a shuffled
// permutation of the registry across calls so every registered thread is
// still sampled, just at a lower per-thread frequency
// (100 Hz * kSignalAllBatch / live_count). The permutation is regenerated
// when exhausted, which avoids the contiguous-scan bias where neighboring
// slots (e.g. workers registered back-to-back) always sample together
// within a single sweep.
// See https://github.com/plasma-umass/scalene/issues/1056.
constexpr int kSignalAllBatch = 32;

#if SCALENE_UNWIND_AVAILABLE

// -------- Keeping libscalene out of the unwinder --------
//
// libunwind copies and allocates while holding an internal lock. Under
// --memory, libscalene interposes those calls, and when it samples one it
// asks for the GIL (whereInPython) -- with libunwind's lock still held. If
// the thread holding the GIL is then interrupted by Scalene's CPU signal,
// its handler waits for libunwind's lock: deadlock (issue #1133; threads in
// the per-thread SIGPROF sampler hit it within ~100 thread-churn runs). So
// unwinding runs with libscalene's sampling suspended on that thread.
// libscalene is preloaded only when profiling memory; the hooks are looked
// up once, outside any signal handler.
using SuspendSamplingFn = int (*)();
using ResumeSamplingFn = void (*)(int);
std::atomic<SuspendSamplingFn> g_suspend_sampling{nullptr};
std::atomic<ResumeSamplingFn> g_resume_sampling{nullptr};

// libscalene's EINTR-retry interposer (eintr_retry.hpp) retries a wait that
// Scalene's timer interrupted only if setitimer was called since the wait
// began, meaning Scalene's Python handler ran and re-armed the timer. The
// re-arms in this file happen while that handler is still pending, so they
// go through libscalene's untracked setitimer, or the interposer would retry
// Python-level waits (select.poll() and friends) without ever letting
// CPython run the handler -- and a program waiting there for its own timer
// signal, which that handler delivers, would hang.
using SetitimerFn = int (*)(int, const struct itimerval*, struct itimerval*);
std::atomic<SetitimerFn> g_untracked_setitimer{nullptr};

int untracked_setitimer(int which, const struct itimerval* nv) {
  SetitimerFn fn = g_untracked_setitimer.load(std::memory_order_acquire);
  // Without libscalene (CPU-only profiling) nothing interposes setitimer.
  return fn != nullptr ? fn(which, nv, nullptr) : setitimer(which, nv, nullptr);
}

void resolve_sampling_hooks() {
  if (g_untracked_setitimer.load(std::memory_order_acquire) == nullptr) {
    g_untracked_setitimer.store(reinterpret_cast<SetitimerFn>(dlsym(
                                    RTLD_DEFAULT, "scalene_setitimer_untracked")),
                                std::memory_order_release);
  }
  if (g_suspend_sampling.load(std::memory_order_acquire) != nullptr) return;
  auto suspend = reinterpret_cast<SuspendSamplingFn>(
      dlsym(RTLD_DEFAULT, "scalene_suspend_sampling"));
  auto resume = reinterpret_cast<ResumeSamplingFn>(
      dlsym(RTLD_DEFAULT, "scalene_resume_sampling"));
  if (suspend == nullptr || resume == nullptr) return;
  g_resume_sampling.store(resume, std::memory_order_release);
  g_suspend_sampling.store(suspend, std::memory_order_release);
}

class SamplingSuspended {
 public:
  SamplingSuspended()
      : _resume(g_resume_sampling.load(std::memory_order_acquire)),
        _was(0) {
    auto suspend = g_suspend_sampling.load(std::memory_order_acquire);
    if (suspend == nullptr || _resume == nullptr) {
      _resume = nullptr;
    } else {
      _was = suspend();
    }
  }
  ~SamplingSuspended() {
    if (_resume != nullptr) _resume(_was);
  }
  SamplingSuspended(const SamplingSuspended&) = delete;
  SamplingSuspended& operator=(const SamplingSuspended&) = delete;

 private:
  ResumeSamplingFn _resume;
  int _was;
};

// -------- Direct (in-thread, current stack) unwind --------
//
// MUST be async-signal-safe: no malloc, no Python C API.

#if defined(__APPLE__)
struct UnwindState {
  void** ips;
  int n;
  int max_frames;
};

extern "C" _Unwind_Reason_Code unwind_cb(struct _Unwind_Context* ctx,
                                         void* arg) {
  UnwindState* s = static_cast<UnwindState*>(arg);
  if (s->n >= s->max_frames) return _URC_END_OF_STACK;
  uintptr_t ip = _Unwind_GetIP(ctx);
  if (ip == 0) return _URC_END_OF_STACK;
  s->ips[s->n++] = reinterpret_cast<void*>(ip);
  return _URC_NO_REASON;
}
#endif

int unwind_into(void** ips, int max_frames) {
  SamplingSuspended no_sampling;
#if defined(__linux__)
  unw_context_t ctx;
  unw_cursor_t cursor;
  if (unw_getcontext(&ctx) != 0) return 0;
  if (unw_init_local(&cursor, &ctx) < 0) return 0;
  int n = 0;
  while (n < max_frames) {
    unw_word_t ip = 0;
    if (unw_get_reg(&cursor, UNW_REG_IP, &ip) < 0) break;
    ips[n++] = reinterpret_cast<void*>(ip);
    int step = unw_step(&cursor);
    if (step <= 0) break;
  }
  return n;
#elif defined(__APPLE__)
  UnwindState s = { ips, 0, max_frames };
  _Unwind_Backtrace(unwind_cb, &s);
  return s.n;
#endif
}

// -------- Signal-handler unwind path --------

struct StackEntry {
  // n == 0 means "empty / not yet written"; written last with release ordering
  std::atomic<int> n;
  void* ips[kMaxStackDepth];
};

// Static storage; zero-initialized by the loader. No constructors run, which
// matters because writes happen from a signal handler.
StackEntry g_ring[kRingSize];
std::atomic<uint64_t> g_write_idx{0};
uint64_t g_read_idx = 0;  // touched only from the Python-level drain
std::atomic<uint64_t> g_dropped{0};  // ring overruns
std::atomic<uint64_t> g_handler_invocations{0};  // diagnostic
std::atomic<uint64_t> g_handler_unwound{0};      // diagnostic: nonzero unwinds

struct sigaction g_prev_action[NSIG];

// -------- CPU-signal arrival timestamps --------
//
// The CPU timer's C-level handler records when the signal actually arrived
// (wall and process-CPU clocks), before CPython defers the Python-level
// handler to the next safe point. Scalene's Python handler reads how much
// CPU time passed since arrival: that deferral happens only while C code
// runs, so it is native time. Time before arrival (including OS timer
// leeway, which on macOS can be several times the interval) is not.
//
// Only the earliest arrival since the last consume is kept.
std::atomic<int> g_arrival_pending{0};
#if SCALENE_UNWIND_AVAILABLE
// Set by the one handler invocation that owns the pending arrival, with a
// single exchange, cleared by consume_arrival(). A process-directed signal
// can be delivered to any thread, so two handler invocations can overlap
// (the second timer expiry lands on another thread while the first runs on
// the main thread, or the first is preempted mid-handler). Checking
// g_arrival_pending and then setting it let both see "none pending": a
// SIGALRM reload was recorded as a second arrival, and the earliest-arrival
// times could be overwritten by a later one.
std::atomic<int> g_arrival_claimed{0};
#endif
std::atomic<int64_t> g_arrival_wall_ns{0};
std::atomic<int64_t> g_arrival_cpu_ns{0};
// Stack capture into g_ring is opt-in (--stacks); timestamps are not.
std::atomic<bool> g_unwind_enabled{false};

inline int64_t clock_ns(clockid_t clock) {
  struct timespec ts;
  if (clock_gettime(clock, &ts) != 0) return 0;  // async-signal-safe
  return static_cast<int64_t>(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
}

// Forward declaration
int unwind_signal_frame_into(void* ucontext, void** ips, int max_frames);

// -------- Per-thread sampling infrastructure --------
//
// For sampling all threads, we use a separate signal (SIGPROF by default)
// that doesn't chain to Python. Each thread's handler captures its stack
// with its thread ID into a shared ring buffer.

struct PerThreadStackEntry {
  std::atomic<int> n;           // 0 = empty, >0 = valid stack
  uint64_t thread_id;           // pthread_self() or similar
  void* ips[kMaxStackDepth];
};

PerThreadStackEntry g_perthread_ring[kPerThreadRingSize];
std::atomic<uint64_t> g_perthread_write_idx{0};
uint64_t g_perthread_read_idx = 0;
std::atomic<uint64_t> g_perthread_dropped{0};
std::atomic<uint64_t> g_perthread_handler_count{0};

// Signal used for per-thread sampling (set by install_perthread_sampler)
std::atomic<int> g_perthread_signal{0};

// Thread registry for pthread_kill broadcasting
struct ThreadRegistry {
  std::atomic<int> count{0};
  pthread_t threads[kMaxTrackedThreads];
  std::atomic<bool> valid[kMaxTrackedThreads];  // slot validity
};
ThreadRegistry g_thread_registry;

// Permutation over registry slots [0..kMaxTrackedThreads). signal_all_threads()
// walks this in order, signaling up to kSignalAllBatch live threads per call;
// when the cursor wraps, the permutation is regenerated for the next sweep.
// Compared to a fixed contiguous scan, this removes the artefact where
// adjacent slots (e.g. workers registered back-to-back) consistently sample
// together every tick during a single sweep.
//
// Both the permutation and the cursor are only touched from
// py_signal_all_threads, which is invoked from the single Python-level
// cpu_signal_handler, so no synchronization is needed beyond the existing
// cursor atomic.
static_assert(kMaxTrackedThreads <= 256,
              "g_signal_all_perm entries are uint8_t");
uint8_t g_signal_all_perm[kMaxTrackedThreads];
bool g_signal_all_perm_initialized = false;

// wyrand PRNG used to shuffle g_signal_all_perm. Pure arithmetic on a
// single uint64_t state — no allocation, no library calls (so this is
// safe to invoke from any context that's allergic to malloc, even though
// signal_all_threads itself is called from a regular Python handler).
// Seeded lazily from a stack address (ASLR-derived). Quality isn't
// security-critical here; using wyrand keeps us consistent with the RNG
// family the rest of the project / DieHard uses.
uint64_t g_signal_all_rng_state = 0;

uint64_t signal_all_rng_next() {
  uint64_t s = g_signal_all_rng_state;
  if (s == 0) {
    uintptr_t a = reinterpret_cast<uintptr_t>(&s);
    s = static_cast<uint64_t>(a) ^ 0x9E3779B97F4A7C15ull;
    if (s == 0) s = 0xDEADBEEFDEADBEEFull;
  }
  s += 0xA0761D6478BD642Full;
  __uint128_t t = static_cast<__uint128_t>(s) *
                  static_cast<__uint128_t>(s ^ 0xE7037ED1A0B428DBull);
  uint64_t r = static_cast<uint64_t>(t >> 64) ^ static_cast<uint64_t>(t);
  g_signal_all_rng_state = s;
  return r;
}

void signal_all_reshuffle() {
  if (!g_signal_all_perm_initialized) {
    for (int i = 0; i < kMaxTrackedThreads; i++) {
      g_signal_all_perm[i] = static_cast<uint8_t>(i);
    }
    g_signal_all_perm_initialized = true;
  }
  // Fisher-Yates over the full array.
  for (int i = kMaxTrackedThreads - 1; i > 0; i--) {
    uint64_t j = signal_all_rng_next() % static_cast<uint64_t>(i + 1);
    uint8_t tmp = g_signal_all_perm[i];
    g_signal_all_perm[i] = g_signal_all_perm[static_cast<size_t>(j)];
    g_signal_all_perm[static_cast<size_t>(j)] = tmp;
  }
}

// Cursor into g_signal_all_perm. Wraps back to 0 (with a fresh shuffle) at
// the end of each sweep.
std::atomic<uint32_t> g_signal_all_cursor{0};

// Get a unique thread ID (platform-specific)
inline uint64_t get_thread_id() {
#if defined(__linux__)
  return static_cast<uint64_t>(syscall(SYS_gettid));
#elif defined(__APPLE__)
  uint64_t tid = 0;
  pthread_threadid_np(nullptr, &tid);
  return tid;
#else
  return reinterpret_cast<uint64_t>(pthread_self());
#endif
}

// Per-thread signal handler - does NOT chain, just captures stack
void perthread_signal_handler(int sig, siginfo_t* si, void* ucontext) {
  (void)sig;
  (void)si;

  g_perthread_handler_count.fetch_add(1, std::memory_order_relaxed);

  uint64_t idx = g_perthread_write_idx.fetch_add(1, std::memory_order_relaxed);
  PerThreadStackEntry* e = &g_perthread_ring[idx % kPerThreadRingSize];

  int prev_n = e->n.load(std::memory_order_relaxed);
  if (prev_n != 0) {
    g_perthread_dropped.fetch_add(1, std::memory_order_relaxed);
  }

  void* tmp[kMaxStackDepth];
  int n = unwind_signal_frame_into(ucontext, tmp, kMaxStackDepth);
  if (n > 0) {
    e->thread_id = get_thread_id();
    std::memcpy(e->ips, tmp, n * sizeof(void*));
  }
  e->n.store(n, std::memory_order_release);
}

// Walk the interrupted stack starting from the kernel-supplied ucontext.
// On Linux libunwind takes the ucontext directly via unw_init_local2 and
// knows how to step through the signal trampoline. On macOS _Unwind_Backtrace
// from inside a sigaction handler also walks the interrupted stack
// correctly.
int unwind_signal_frame_into(void* ucontext, void** ips, int max_frames) {
  (void)ucontext;
  SamplingSuspended no_sampling;
  // Only ever called from signal handlers: leave errno as the interrupted
  // code had it. libunwind's lookups can fail internally (e.g. a missing
  // file sets ENOENT); on aarch64 that surfaced in numpy's import as
  // "Could not parse python long as longdouble: 1 (No such file or
  // directory)", because numpy checks errno right after strtold().
  struct ErrnoGuard {
    int saved = errno;
    ~ErrnoGuard() { errno = saved; }
  } errno_guard;
#if defined(__linux__)
  unw_cursor_t cursor;
  unw_context_t* uc = static_cast<unw_context_t*>(ucontext);
  if (unw_init_local2(&cursor, uc, UNW_INIT_SIGNAL_FRAME) < 0) return 0;
  int n = 0;
  while (n < max_frames) {
    unw_word_t ip = 0;
    if (unw_get_reg(&cursor, UNW_REG_IP, &ip) < 0) break;
    ips[n++] = reinterpret_cast<void*>(ip);
#if defined(__aarch64__)
    // Stop at a frame without DWARF unwind info. For such a frame,
    // libunwind's aarch64 unw_step() falls back to get_frame_state(), which
    // finds the function start with get_proc_name(): it maps and parses the
    // ELF file to look up symbols. That is not async-signal-safe, and it
    // segfaulted here when a CPU sample interrupted OpenBLAS's hand-written
    // dgemm kernels (dgemm_kernel_NEOVERSEN2, no CFI) during a numpy matmul
    // (_Uelf64_lookup_symbol_closeness <- _Uelf64_get_proc_name <-
    // _ULaarch64_step). unw_get_proc_info() consults only DWARF info, so it
    // is a safe check. We keep this frame's IP and lose its callers.
    // (unwind_into() above runs outside signal handlers and keeps the
    // fallback.)
    unw_proc_info_t pi;
    if (unw_get_proc_info(&cursor, &pi) < 0) break;
#endif
    int step = unw_step(&cursor);
    if (step <= 0) break;
  }
  return n;
#elif defined(__APPLE__)
  UnwindState s = { ips, 0, max_frames };
  _Unwind_Backtrace(unwind_cb, &s);
  return s.n;
#endif
}

void scalene_signal_unwinder(int sig, siginfo_t* si, void* ucontext);
void scalene_extra_arrival(int sig, siginfo_t* si, void* ucontext);

// While the Python handler is pending, keep a CPU-time timer (ITIMER_VIRTUAL,
// SIGVTALRM) running so that C code spanning several lines before CPython
// reaches a safe point is sampled on each line (#466). Only the CPU-time
// timer: it can't fire during a blocking system call, so this adds no
// EINTRs. In virtual-time mode SIGVTALRM is Scalene's CPU signal; in
// wall-clock mode (SIGALRM) scalene_extra_arrival handles it, only
// recording. Never arms a timer whose signal isn't one of these handlers.
void rearm_cpu_timer() {
  long us = g_rearm_us.load(std::memory_order_relaxed);
  if (us <= 0) return;
  int saved_errno = errno;
  struct sigaction cur;
  if (sigaction(SIGVTALRM, nullptr, &cur) == 0 && (cur.sa_flags & SA_SIGINFO) &&
      (cur.sa_sigaction == scalene_signal_unwinder ||
       cur.sa_sigaction == scalene_extra_arrival)) {
    struct itimerval timer;
    if (getitimer(ITIMER_VIRTUAL, &timer) == 0 && timer.it_value.tv_sec == 0 &&
        timer.it_value.tv_usec == 0) {
      std::memset(&timer, 0, sizeof(timer));
      timer.it_value.tv_sec = us / 1000000;
      timer.it_value.tv_usec = us % 1000000;
      untracked_setitimer(ITIMER_VIRTUAL, &timer);
    }
  }
  errno = saved_errno;
}

bool on_main_thread() {
  return g_main_pthread_set.load(std::memory_order_acquire) &&
         pthread_equal(pthread_self(), g_main_pthread);
}

// SIGVTALRM in wall-clock mode: an extra arrival for the pending sample, if
// there is one; otherwise the timer lapses.
void scalene_extra_arrival(int /*sig*/, siginfo_t* /*si*/, void* /*uc*/) {
  if (g_arrival_pending.load(std::memory_order_acquire) == 0) return;
  int k = record_arrival(
      clock_ns(CLOCK_MONOTONIC), clock_ns(CLOCK_PROCESS_CPUTIME_ID),
      on_main_thread() ? g_main_tstate.load(std::memory_order_acquire)
                       : nullptr);
  if (k >= 0 && k + 1 < kMaxArrivals) rearm_cpu_timer();
}

// Chain to the previously installed handler so CPython's pending-signal
// dispatch (which eventually invokes the Python-level cpu_signal_handler)
// still runs. Without this, our Python handler would never fire.
void chain_to_previous(int sig, siginfo_t* si, void* ucontext) {
  struct sigaction* prev = &g_prev_action[sig];
  if (prev->sa_flags & SA_SIGINFO) {
    if (prev->sa_sigaction) prev->sa_sigaction(sig, si, ucontext);
  } else if (prev->sa_handler != SIG_IGN && prev->sa_handler != SIG_DFL) {
    prev->sa_handler(sig);
  }
}

void scalene_signal_unwinder(int sig, siginfo_t* si, void* ucontext) {
  g_handler_invocations.fetch_add(1, std::memory_order_relaxed);

  // Wall-clock mode: Scalene's one-shot SIGALRM timer reloads every second
  // until its Python handler re-arms it (CPU_TIMER_BACKUP_INTERVAL in
  // scalene_signal_manager.py). A reload while the sample is still pending
  // isn't another sample -- the CPU-time timer records those -- but it
  // interrupts a wait that the first signal missed (it landed just before
  // the wait began), so CPython runs the handler instead of sleeping forever.
  int64_t wall = clock_ns(CLOCK_MONOTONIC);
  int64_t cpu = clock_ns(CLOCK_PROCESS_CPUTIME_ID);
  bool first = g_arrival_claimed.exchange(1, std::memory_order_acq_rel) == 0;
  if (sig == SIGALRM && !first) {
    chain_to_previous(sig, si, ucontext);
    return;
  }

  {
    // Another thread's frames can be popped and freed under us, so only
    // look when the signal landed on the main thread.
    int k = record_arrival(
        wall, cpu,
        on_main_thread() ? g_main_tstate.load(std::memory_order_acquire)
                         : nullptr);
    if (first) {
      g_arrival_wall_ns.store(wall, std::memory_order_relaxed);
      g_arrival_cpu_ns.store(cpu, std::memory_order_relaxed);
      g_arrival_pending.store(1, std::memory_order_release);
    }
    // Keep sampling until the Python handler runs (see rearm_cpu_timer).
    if (k >= 0 && k + 1 < kMaxArrivals) rearm_cpu_timer();
  }

  if (g_unwind_enabled.load(std::memory_order_relaxed)) {
    // Reserve a ring slot. relaxed is fine: drain side uses an absolute index
    // that monotonically increases, and the per-entry .n release/acquire pair
    // synchronizes the IP payload.
    uint64_t idx = g_write_idx.fetch_add(1, std::memory_order_relaxed);
    StackEntry* e = &g_ring[idx % kRingSize];

    // If a previous write to this slot hasn't yet been read, count it as a
    // drop. We still overwrite — losing old samples is preferable to losing
    // new ones in the steady state.
    int prev_n = e->n.load(std::memory_order_relaxed);
    if (prev_n != 0) g_dropped.fetch_add(1, std::memory_order_relaxed);

    void* tmp[kMaxStackDepth];
    int n = unwind_signal_frame_into(ucontext, tmp, kMaxStackDepth);
    if (n > 0) {
      g_handler_unwound.fetch_add(1, std::memory_order_relaxed);
      std::memcpy(e->ips, tmp, n * sizeof(void*));
    }
    // Publish: the IPs are visible iff the reader sees n > 0.
    e->n.store(n, std::memory_order_release);
  }

  chain_to_previous(sig, si, ucontext);
}

#endif  // SCALENE_UNWIND_AVAILABLE

#if defined(_WIN32)
// -------- Windows CPU timer: a native thread that trips the CPU signal ----
//
// Windows has no timer signals. A Python sampler thread can't stand in for
// one: it needs the GIL to run, so it is always late (a GIL handoff takes
// 10-20 ms there), and it can't see C code that holds the GIL, such as
// `big_list + big_list`, because it only runs once that code is done.
//
// Instead, a native thread that never takes the GIL sleeps one interval,
// records the arrival time, and trips Scalene's CPU signal the way a
// Ctrl-Break would (PyErr_SetInterruptEx, or raise() before 3.10). CPython
// runs the Python-level handler on the main thread at its next safe point,
// exactly as for a Unix timer signal: within microseconds while Python code
// runs, deferred while C code runs. consume_arrival() reports that
// deferral. (Py_AddPendingCall would also work on 3.12+, but before 3.12 a
// call added from a non-Python thread doesn't wake the main thread.)
//
// Like a one-shot timer, the next interval starts after the handler has
// consumed the arrival (or after a second, if it never does).

std::atomic<int> g_arrival_pending{0};
std::atomic<int64_t> g_arrival_wall_ns{0};
std::atomic<int64_t> g_arrival_cpu_ns{0};

int64_t win_wall_ns() {
  static LARGE_INTEGER freq = [] {
    LARGE_INTEGER f;
    QueryPerformanceFrequency(&f);
    return f;
  }();
  LARGE_INTEGER now;
  if (!QueryPerformanceCounter(&now) || freq.QuadPart == 0) return 0;
  return static_cast<int64_t>(static_cast<double>(now.QuadPart) * 1e9 /
                              static_cast<double>(freq.QuadPart));
}

int64_t win_cpu_ns() {
  FILETIME creation, exit_time, kernel, user;
  if (!GetProcessTimes(GetCurrentProcess(), &creation, &exit_time, &kernel,
                       &user)) {
    return 0;
  }
  auto to_100ns = [](const FILETIME& ft) {
    return (static_cast<int64_t>(ft.dwHighDateTime) << 32) | ft.dwLowDateTime;
  };
  return (to_100ns(kernel) + to_100ns(user)) * 100;
}

HANDLE g_win_thread = nullptr;
HANDLE g_win_stop = nullptr;      // manual reset: stop the timer thread
HANDLE g_win_main_thread = nullptr;  // for suspending it (#466)
HANDLE g_win_consumed = nullptr;  // auto reset: the handler took the arrival
HANDLE g_win_rearm = nullptr;     // auto reset: the handler set the interval
std::atomic<int> g_win_signum{0};
std::atomic<int64_t> g_win_interval_100ns{100000};  // 10 ms

void win_trip_signal(int signum) {
#if PY_VERSION_HEX >= 0x030A0000
  PyErr_SetInterruptEx(signum);  // no-op unless Python handles signum
#else
  raise(signum);  // runs CPython's C handler, which trips the signal
#endif
}

// Records an arrival with where the main thread is: suspends it, reads its
// innermost frame, resumes it. Nothing is allocated or locked while it is
// suspended.
void win_record_arrival() {
  HANDLE h = g_win_main_thread;
  PyThreadState* tstate = nullptr;
  bool suspended = h != nullptr && SuspendThread(h) != static_cast<DWORD>(-1);
  if (suspended) {
    // SuspendThread is asynchronous; GetThreadContext waits until the
    // thread has actually stopped.
    CONTEXT ctx;
    ctx.ContextFlags = CONTEXT_CONTROL;
    if (GetThreadContext(h, &ctx)) {
      tstate = g_main_tstate.load(std::memory_order_acquire);
    }
  }
  // Read the frame now, while the thread is stopped; but time the arrival
  // after resuming it, or the suspension (tens of microseconds or more,
  // against a 0.05 ms threshold) would count as deferral and make pure
  // Python look native.
  uintptr_t code = 0;
  int offset = -1;
  scalene_peek_frame_fn peek = g_peek.load(std::memory_order_acquire);
  if (tstate == nullptr || peek == nullptr || !peek(tstate, &code, &offset)) {
    code = 0;
    offset = -1;
  }
  if (suspended) ResumeThread(h);
  int64_t wall = win_wall_ns();
  int64_t cpu = win_cpu_ns();
  record_arrival_at(wall, cpu, code, offset);
  // Keep the earliest unconsumed arrival.
  if (g_arrival_pending.load(std::memory_order_acquire) == 0) {
    g_arrival_wall_ns.store(wall, std::memory_order_relaxed);
    g_arrival_cpu_ns.store(cpu, std::memory_order_relaxed);
    g_arrival_pending.store(1, std::memory_order_release);
  }
}

DWORD WINAPI win_timer_main(LPVOID /*arg*/) {
#ifndef CREATE_WAITABLE_TIMER_HIGH_RESOLUTION
#  define CREATE_WAITABLE_TIMER_HIGH_RESOLUTION 0x00000002
#endif
  // High-resolution timers (Windows 10 1803+) fire within ~0.5 ms; the
  // fallback is rounded up to the system tick (~1-16 ms).
  HANDLE timer = CreateWaitableTimerExW(
      nullptr, nullptr, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,
      TIMER_ALL_ACCESS);
  if (timer == nullptr) {
    timer = CreateWaitableTimerExW(nullptr, nullptr, 0, TIMER_ALL_ACCESS);
  }
  if (timer == nullptr) return 1;
  for (;;) {
    LARGE_INTEGER due;
    due.QuadPart = -g_win_interval_100ns.load(std::memory_order_relaxed);
    if (!SetWaitableTimer(timer, &due, 0, nullptr, nullptr, FALSE)) break;
    HANDLE wait_timer[2] = {g_win_stop, timer};
    if (WaitForMultipleObjects(2, wait_timer, FALSE, INFINITE) !=
        WAIT_OBJECT_0 + 1) {
      break;
    }
    win_record_arrival();
    win_trip_signal(g_win_signum.load(std::memory_order_relaxed));
    // Until the handler consumes the arrival (or for a second, if it never
    // does), keep recording one per interval, so C code that spans several
    // lines before CPython reaches a safe point is sampled on each (#466).
    HANDLE wait_consumed[2] = {g_win_stop, g_win_consumed};
    bool stop = false;
    DWORD waited_ms = 0;
    for (;;) {
      DWORD step = static_cast<DWORD>(
          g_win_interval_100ns.load(std::memory_order_relaxed) / 10000);
      if (step < 1) step = 1;
      DWORD w = WaitForMultipleObjects(2, wait_consumed, FALSE, step);
      if (w == WAIT_OBJECT_0 || w == WAIT_FAILED) {
        stop = true;
        break;
      }
      if (w == WAIT_OBJECT_0 + 1) break;  // consumed
      waited_ms += step;
      if (waited_ms >= 1000) break;
      if (g_arrival_count.load(std::memory_order_relaxed) < kMaxArrivals) {
        win_record_arrival();
      }
    }
    if (stop) break;
    // Like a one-shot timer re-armed at the end of the handler (as on
    // Unix): start the next interval once the handler has set it, not when
    // it consumed the arrival near its start. Otherwise a handler that runs
    // longer than an interval is interrupted by the next tick and nests
    // (RecursionError). A second at most, in case it never does.
    HANDLE wait_rearm[2] = {g_win_stop, g_win_rearm};
    DWORD w = WaitForMultipleObjects(2, wait_rearm, FALSE, 1000);
    if (w == WAIT_OBJECT_0 || w == WAIT_FAILED) break;
  }
  CloseHandle(timer);
  return 0;
}

void win_set_interval(double seconds) {
  int64_t ticks = static_cast<int64_t>(seconds * 1e7);
  if (ticks < 1000) ticks = 1000;  // 0.1 ms floor
  g_win_interval_100ns.store(ticks, std::memory_order_relaxed);
}

void win_stop_timer() {
  if (g_win_thread == nullptr) return;
  SetEvent(g_win_stop);
  HANDLE thread = g_win_thread;
  Py_BEGIN_ALLOW_THREADS
  WaitForSingleObject(thread, 5000);
  Py_END_ALLOW_THREADS
  CloseHandle(thread);
  g_win_thread = nullptr;
}
#endif  // _WIN32

PyObject* py_unwind_native_stack(PyObject* /*self*/, PyObject* args) {
  int max_frames = 64;
  if (!PyArg_ParseTuple(args, "|i", &max_frames)) return nullptr;
  if (max_frames < 0) max_frames = 0;
  if (max_frames > 512) max_frames = 512;

#if SCALENE_UNWIND_AVAILABLE
  void* ips[512];
  int n;
  Py_BEGIN_ALLOW_THREADS
  n = unwind_into(ips, max_frames + 2 > 512 ? 512 : max_frames + 2);
  Py_END_ALLOW_THREADS

  int skip = n >= 2 ? 2 : n;
  int kept = n - skip;
  if (kept > max_frames) kept = max_frames;

  PyObject* tup = PyTuple_New(kept);
  if (!tup) return nullptr;
  for (int i = 0; i < kept; i++) {
    PyObject* v = PyLong_FromVoidPtr(ips[i + skip]);
    if (!v) { Py_DECREF(tup); return nullptr; }
    PyTuple_SET_ITEM(tup, i, v);
  }
  return tup;
#else
  (void)max_frames;
  return PyTuple_New(0);
#endif
}

PyObject* py_resolve_ip(PyObject* /*self*/, PyObject* arg) {
#if SCALENE_UNWIND_AVAILABLE
  void* ip = PyLong_AsVoidPtr(arg);
  if (PyErr_Occurred()) return nullptr;
  Dl_info info;
  if (dladdr(ip, &info) == 0 || info.dli_sname == nullptr) {
    Py_RETURN_NONE;
  }
  const char* fname = info.dli_fname ? info.dli_fname : "";
  long offset = static_cast<long>(
      reinterpret_cast<const char*>(ip) -
      reinterpret_cast<const char*>(info.dli_saddr));
  return Py_BuildValue("(ssl)", fname, info.dli_sname, offset);
#else
  (void)arg;
  Py_RETURN_NONE;
#endif
}

PyObject* py_warmup(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  resolve_sampling_hooks();
  void* ips[8];
  unwind_into(ips, 8);
#endif
  Py_RETURN_NONE;
}

PyObject* install_cpu_signal_hook(PyObject* arg, bool force_restart);

PyObject* py_install_signal_unwinder(PyObject* /*self*/, PyObject* arg) {
#if SCALENE_UNWIND_AVAILABLE
  g_unwind_enabled.store(true, std::memory_order_relaxed);
#endif
  return install_cpu_signal_hook(arg, /*force_restart=*/true);
}

PyObject* py_install_arrival_timestamper(PyObject* /*self*/, PyObject* arg) {
  // Same C handler, without enabling stack capture. Keeps the current
  // handler's SA_RESTART/SA_ONSTACK choice, so installing it (on every Unix
  // run) doesn't change how blocking system calls react to the timer.
  return install_cpu_signal_hook(arg, /*force_restart=*/false);
}

// (wall s, CPU s, arrivals): seconds since the earliest unconsumed arrival,
// and every arrival since the last consume (see take_arrivals).
#if SCALENE_UNWIND_AVAILABLE || defined(_WIN32)
PyObject* arrival_tuple(int64_t wall, int64_t cpu, int64_t now_wall,
                        int64_t now_cpu) {
  PyObject* arrivals = take_arrivals(now_wall, now_cpu);
  if (arrivals == nullptr) return nullptr;
  if (wall == 0 || cpu == 0 || now_wall == 0 || now_cpu == 0) {
    Py_DECREF(arrivals);
    Py_RETURN_NONE;
  }
  return Py_BuildValue("(ddN)", (now_wall - wall) / 1e9,
                       (now_cpu - cpu) / 1e9, arrivals);
}
#endif

// Stop reading the main thread's frames: called at exit (atexit), before
// CPython frees the thread state.
PyObject* py_forget_main_thread(PyObject* /*self*/, PyObject* /*args*/) {
  g_main_tstate.store(nullptr, std::memory_order_release);
  g_peek.store(nullptr, std::memory_order_release);
  Py_RETURN_NONE;
}

PyObject* py_set_arrival_rearm_interval(PyObject* /*self*/, PyObject* arg) {
#if SCALENE_UNWIND_AVAILABLE
  double seconds = PyFloat_AsDouble(arg);
  if (PyErr_Occurred()) return nullptr;
  long us = seconds > 0 ? static_cast<long>(seconds * 1e6) : 0;
  if (seconds > 0 && us < 100) us = 100;
  g_rearm_us.store(us, std::memory_order_relaxed);
  // Wall-clock mode: nothing handles SIGVTALRM yet, so take it for the
  // extra arrivals. Leave it alone if anything else does.
  struct sigaction cur;
  if (us > 0 && sigaction(SIGVTALRM, nullptr, &cur) == 0 &&
      !(cur.sa_flags & SA_SIGINFO) && cur.sa_handler == SIG_DFL) {
    struct sigaction sa;
    std::memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = scalene_extra_arrival;
    sa.sa_flags = SA_SIGINFO | SA_RESTART;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGVTALRM, &sa, nullptr);
  }
#else
  (void)arg;
#endif
  Py_RETURN_NONE;
}

PyObject* py_consume_arrival(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  if (g_arrival_pending.load(std::memory_order_acquire) == 0) Py_RETURN_NONE;
  int64_t wall = g_arrival_wall_ns.load(std::memory_order_relaxed);
  int64_t cpu = g_arrival_cpu_ns.load(std::memory_order_relaxed);
  int64_t now_wall = clock_ns(CLOCK_MONOTONIC);
  int64_t now_cpu = clock_ns(CLOCK_PROCESS_CPUTIME_ID);
  g_arrival_pending.store(0, std::memory_order_release);
  // After pending: a handler that claims the next arrival publishes it only
  // once this one is consumed.
  g_arrival_claimed.store(0, std::memory_order_release);
  note_main_thread();
  return arrival_tuple(wall, cpu, now_wall, now_cpu);
#elif defined(_WIN32)
  if (g_arrival_pending.load(std::memory_order_acquire) == 0) Py_RETURN_NONE;
  int64_t wall = g_arrival_wall_ns.load(std::memory_order_relaxed);
  int64_t cpu = g_arrival_cpu_ns.load(std::memory_order_relaxed);
  int64_t now_wall = win_wall_ns();
  int64_t now_cpu = win_cpu_ns();
  PyObject* result = arrival_tuple(wall, cpu, now_wall, now_cpu);
  g_arrival_pending.store(0, std::memory_order_release);
  if (g_win_consumed) SetEvent(g_win_consumed);  // stop recording arrivals
  return result;
#else
  Py_RETURN_NONE;
#endif
}

PyObject* py_start_cpu_timer_thread(PyObject* /*self*/, PyObject* args) {
#if defined(_WIN32)
  int signum;
  double interval;
  if (!PyArg_ParseTuple(args, "id", &signum, &interval)) return nullptr;
  win_stop_timer();
  if (g_win_stop == nullptr) {
    g_win_stop = CreateEventW(nullptr, TRUE, FALSE, nullptr);
  }
  if (g_win_consumed == nullptr) {
    g_win_consumed = CreateEventW(nullptr, FALSE, FALSE, nullptr);
  }
  if (g_win_rearm == nullptr) {
    g_win_rearm = CreateEventW(nullptr, FALSE, FALSE, nullptr);
  }
  if (g_win_stop == nullptr || g_win_consumed == nullptr ||
      g_win_rearm == nullptr) {
    PyErr_SetFromWindowsErr(0);
    return nullptr;
  }
  note_main_thread();
  if (g_win_main_thread == nullptr &&
      !DuplicateHandle(GetCurrentProcess(), GetCurrentThread(),
                       GetCurrentProcess(), &g_win_main_thread,
                       THREAD_SUSPEND_RESUME | THREAD_GET_CONTEXT, FALSE, 0)) {
    g_win_main_thread = nullptr;  // no locations; timing still works
  }
  ResetEvent(g_win_stop);
  ResetEvent(g_win_consumed);
  ResetEvent(g_win_rearm);
  g_arrival_pending.store(0, std::memory_order_release);
  g_win_signum.store(signum, std::memory_order_relaxed);
  win_set_interval(interval);
  g_win_thread = CreateThread(nullptr, 0, win_timer_main, nullptr, 0, nullptr);
  if (g_win_thread == nullptr) {
    PyErr_SetFromWindowsErr(0);
    return nullptr;
  }
  Py_RETURN_TRUE;
#else
  (void)args;
  Py_RETURN_FALSE;
#endif
}

PyObject* py_set_cpu_timer_interval(PyObject* /*self*/, PyObject* arg) {
#if defined(_WIN32)
  double seconds = PyFloat_AsDouble(arg);
  if (PyErr_Occurred()) return nullptr;
  win_set_interval(seconds);
  if (g_win_rearm) SetEvent(g_win_rearm);  // start the next interval
#else
  (void)arg;
#endif
  Py_RETURN_NONE;
}

PyObject* py_stop_cpu_timer_thread(PyObject* /*self*/, PyObject* /*args*/) {
#if defined(_WIN32)
  win_stop_timer();
#endif
  Py_RETURN_NONE;
}

PyObject* install_cpu_signal_hook(PyObject* arg, bool force_restart) {
#if SCALENE_UNWIND_AVAILABLE
  resolve_sampling_hooks();
  note_main_thread();  // Scalene installs it from the main thread
  long sig_l = PyLong_AsLong(arg);
  if (PyErr_Occurred()) return nullptr;
  if (sig_l <= 0 || sig_l >= NSIG) {
    PyErr_SetString(PyExc_ValueError, "signal number out of range");
    return nullptr;
  }
  int sig = static_cast<int>(sig_l);

  // Always (re-)install. Scalene's enable_signals() is called more than once
  // and each call routes signal.signal() through CPython, which replaces our
  // C handler with CPython's trampoline. Re-install captures whichever
  // trampoline is current as the chained "previous" handler.
  struct sigaction sa;
  std::memset(&sa, 0, sizeof(sa));
  sa.sa_sigaction = scalene_signal_unwinder;
  struct sigaction cur;
  int cur_flags = 0;
  if (sigaction(sig, nullptr, &cur) == 0) {
    cur_flags = cur.sa_flags & (SA_ONSTACK | SA_RESTART);
  }
  sa.sa_flags = SA_SIGINFO | cur_flags | (force_restart ? SA_RESTART : 0);
  sigemptyset(&sa.sa_mask);

  // Block the signal while we swap, so our handler can't fire mid-update of
  // g_prev_action (which it reads to chain).
  sigset_t blocked;
  sigset_t prev_mask;
  sigemptyset(&blocked);
  sigaddset(&blocked, sig);
  pthread_sigmask(SIG_BLOCK, &blocked, &prev_mask);

  struct sigaction old;
  int rc = sigaction(sig, &sa, &old);

  // Avoid chaining-to-self: if a prior call already installed our handler,
  // keep the previous-previous as the chain target.
  if (rc == 0 && old.sa_sigaction != scalene_signal_unwinder) {
    g_prev_action[sig] = old;
  }

  pthread_sigmask(SIG_SETMASK, &prev_mask, nullptr);

  if (rc != 0) {
    PyErr_SetFromErrno(PyExc_OSError);
    return nullptr;
  }
  Py_RETURN_TRUE;
#else
  (void)arg;
  (void)force_restart;
  Py_RETURN_FALSE;
#endif
}

PyObject* py_drain_native_stack_buffer(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  uint64_t end = g_write_idx.load(std::memory_order_acquire);
  uint64_t start = g_read_idx;
  if (end - start > static_cast<uint64_t>(kRingSize)) {
    // Reader fell behind by more than the ring; skip ahead, but count drops.
    g_dropped.fetch_add((end - start) - kRingSize, std::memory_order_relaxed);
    start = end - kRingSize;
  }

  PyObject* result = PyList_New(0);
  if (!result) return nullptr;

  for (uint64_t i = start; i < end; i++) {
    StackEntry* e = &g_ring[i % kRingSize];
    int n = e->n.load(std::memory_order_acquire);
    if (n <= 0) continue;
    PyObject* tup = PyTuple_New(n);
    if (!tup) { Py_DECREF(result); return nullptr; }
    for (int j = 0; j < n; j++) {
      PyObject* v = PyLong_FromVoidPtr(e->ips[j]);
      if (!v) { Py_DECREF(tup); Py_DECREF(result); return nullptr; }
      PyTuple_SET_ITEM(tup, j, v);
    }
    if (PyList_Append(result, tup) != 0) {
      Py_DECREF(tup); Py_DECREF(result); return nullptr;
    }
    Py_DECREF(tup);
    // Mark slot as consumed so a subsequent overwrite isn't counted as a drop.
    e->n.store(0, std::memory_order_release);
  }
  g_read_idx = end;
  return result;
#else
  return PyList_New(0);
#endif
}

PyObject* py_handler_status(PyObject* /*self*/, PyObject* arg) {
#if SCALENE_UNWIND_AVAILABLE
  long sig_l = PyLong_AsLong(arg);
  if (PyErr_Occurred()) return nullptr;
  int sig = static_cast<int>(sig_l);
  struct sigaction cur;
  std::memset(&cur, 0, sizeof(cur));
  if (sigaction(sig, nullptr, &cur) != 0) {
    PyErr_SetFromErrno(PyExc_OSError);
    return nullptr;
  }
  void* current_handler;
  if (cur.sa_flags & SA_SIGINFO) {
    current_handler = reinterpret_cast<void*>(cur.sa_sigaction);
  } else {
    current_handler = reinterpret_cast<void*>(cur.sa_handler);
  }
  void* our_handler = reinterpret_cast<void*>(&scalene_signal_unwinder);
  return Py_BuildValue("(KKi)",
                       (unsigned long long)current_handler,
                       (unsigned long long)our_handler,
                       cur.sa_flags);
#else
  (void)arg;
  Py_RETURN_NONE;
#endif
}

PyObject* py_dropped_count(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  return PyLong_FromUnsignedLongLong(
      g_dropped.load(std::memory_order_relaxed));
#else
  return PyLong_FromLong(0);
#endif
}

PyObject* py_diag_counts(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  return Py_BuildValue("(KKK)",
      (unsigned long long)g_handler_invocations.load(std::memory_order_relaxed),
      (unsigned long long)g_handler_unwound.load(std::memory_order_relaxed),
      (unsigned long long)g_write_idx.load(std::memory_order_relaxed));
#else
  return Py_BuildValue("(KKK)", 0ULL, 0ULL, 0ULL);
#endif
}

// -------- Per-thread sampling Python API --------

PyObject* py_install_perthread_sampler(PyObject* /*self*/, PyObject* arg) {
#if SCALENE_UNWIND_AVAILABLE
  resolve_sampling_hooks();
  long sig_l = PyLong_AsLong(arg);
  if (PyErr_Occurred()) return nullptr;
  if (sig_l <= 0 || sig_l >= NSIG) {
    PyErr_SetString(PyExc_ValueError, "signal number out of range");
    return nullptr;
  }
  int sig = static_cast<int>(sig_l);

  // Install our per-thread handler (no chaining needed)
  struct sigaction sa;
  std::memset(&sa, 0, sizeof(sa));
  sa.sa_sigaction = perthread_signal_handler;
  sa.sa_flags = SA_SIGINFO | SA_RESTART;
  sigemptyset(&sa.sa_mask);

  sigset_t blocked, prev_mask;
  sigemptyset(&blocked);
  sigaddset(&blocked, sig);
  pthread_sigmask(SIG_BLOCK, &blocked, &prev_mask);

  int rc = sigaction(sig, &sa, nullptr);
  g_perthread_signal.store(sig, std::memory_order_release);

  pthread_sigmask(SIG_SETMASK, &prev_mask, nullptr);

  if (rc != 0) {
    PyErr_SetFromErrno(PyExc_OSError);
    return nullptr;
  }
  Py_RETURN_TRUE;
#else
  (void)arg;
  Py_RETURN_FALSE;
#endif
}

PyObject* py_register_thread(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  pthread_t self = pthread_self();

  // Find an empty slot or existing entry for this thread
  for (int i = 0; i < kMaxTrackedThreads; i++) {
    if (!g_thread_registry.valid[i].load(std::memory_order_acquire)) {
      // Try to claim this slot
      bool expected = false;
      if (g_thread_registry.valid[i].compare_exchange_strong(
              expected, true, std::memory_order_acq_rel)) {
        g_thread_registry.threads[i] = self;
        g_thread_registry.count.fetch_add(1, std::memory_order_relaxed);
        return PyLong_FromLong(i);
      }
    } else if (pthread_equal(g_thread_registry.threads[i], self)) {
      // Already registered
      return PyLong_FromLong(i);
    }
  }
  // Registry full
  PyErr_SetString(PyExc_RuntimeError, "Thread registry full");
  return nullptr;
#else
  return PyLong_FromLong(-1);
#endif
}

PyObject* py_unregister_thread(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  pthread_t self = pthread_self();

  for (int i = 0; i < kMaxTrackedThreads; i++) {
    if (g_thread_registry.valid[i].load(std::memory_order_acquire) &&
        pthread_equal(g_thread_registry.threads[i], self)) {
      g_thread_registry.valid[i].store(false, std::memory_order_release);
      g_thread_registry.count.fetch_sub(1, std::memory_order_relaxed);
      Py_RETURN_TRUE;
    }
  }
  Py_RETURN_FALSE;
#else
  Py_RETURN_FALSE;
#endif
}

PyObject* py_signal_all_threads(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  int sig = g_perthread_signal.load(std::memory_order_acquire);
  if (sig <= 0) {
    PyErr_SetString(PyExc_RuntimeError,
                    "Per-thread sampler not installed (call install_perthread_sampler first)");
    return nullptr;
  }

  int signaled = 0;
  int errors = 0;
  pthread_t self = pthread_self();

  // Walk a shuffled permutation of registry slots, resuming where the
  // previous call left off, so every registered thread eventually gets
  // signaled across successive ticks. The permutation is regenerated each
  // time the cursor wraps, removing the contiguous-scan bias where
  // adjacent slots sample together every tick within a single sweep.
  //
  // We walk at most kMaxTrackedThreads positions (one full pass) so a
  // registry with fewer than kSignalAllBatch live threads still
  // terminates promptly.
  uint32_t cursor = g_signal_all_cursor.load(std::memory_order_relaxed);
  if (cursor >= kMaxTrackedThreads) cursor = 0;  // defensive
  if (cursor == 0) {
    // Start of a new sweep (or first-ever call): generate fresh permutation.
    signal_all_reshuffle();
  }
  int scanned = 0;
  while (scanned < kMaxTrackedThreads && signaled < kSignalAllBatch) {
    uint32_t i = g_signal_all_perm[cursor];
    if (g_thread_registry.valid[i].load(std::memory_order_acquire)) {
      pthread_t target = g_thread_registry.threads[i];
      // Don't signal ourselves - the main thread gets sampled via the timer
      if (!pthread_equal(target, self)) {
        int rc = pthread_kill(target, sig);
        if (rc == 0) {
          signaled++;
        } else if (rc == ESRCH) {
          // Thread no longer exists, clean up
          g_thread_registry.valid[i].store(false, std::memory_order_release);
          g_thread_registry.count.fetch_sub(1, std::memory_order_relaxed);
        } else {
          errors++;
        }
      }
    }
    cursor++;
    if (cursor >= kMaxTrackedThreads) {
      // End of this sweep; reshuffle so the next iteration (or the next
      // call) starts a fresh random pass.
      signal_all_reshuffle();
      cursor = 0;
    }
    scanned++;
  }
  // Stash the resume position. If we hit the batch cap, resume at `cursor`
  // so the next tick continues with fresh threads; if we made a full sweep
  // without filling the batch, every live thread was already covered and
  // `cursor` is at a fresh permutation position.
  g_signal_all_cursor.store(cursor, std::memory_order_relaxed);

  return Py_BuildValue("(ii)", signaled, errors);
#else
  return Py_BuildValue("(ii)", 0, 0);
#endif
}

PyObject* py_drain_perthread_stacks(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  uint64_t end = g_perthread_write_idx.load(std::memory_order_acquire);
  uint64_t start = g_perthread_read_idx;
  if (end - start > static_cast<uint64_t>(kPerThreadRingSize)) {
    g_perthread_dropped.fetch_add((end - start) - kPerThreadRingSize,
                                   std::memory_order_relaxed);
    start = end - kPerThreadRingSize;
  }

  PyObject* result = PyList_New(0);
  if (!result) return nullptr;

  for (uint64_t i = start; i < end; i++) {
    PerThreadStackEntry* e = &g_perthread_ring[i % kPerThreadRingSize];
    int n = e->n.load(std::memory_order_acquire);
    if (n <= 0) continue;

    // Build (thread_id, (ip1, ip2, ...)) tuple
    PyObject* ips = PyTuple_New(n);
    if (!ips) { Py_DECREF(result); return nullptr; }
    for (int j = 0; j < n; j++) {
      PyObject* v = PyLong_FromVoidPtr(e->ips[j]);
      if (!v) { Py_DECREF(ips); Py_DECREF(result); return nullptr; }
      PyTuple_SET_ITEM(ips, j, v);
    }

    PyObject* entry = Py_BuildValue("(KN)",
                                     (unsigned long long)e->thread_id,
                                     ips);
    if (!entry) { Py_DECREF(result); return nullptr; }
    if (PyList_Append(result, entry) != 0) {
      Py_DECREF(entry);
      Py_DECREF(result);
      return nullptr;
    }
    Py_DECREF(entry);
    e->n.store(0, std::memory_order_release);
  }
  g_perthread_read_idx = end;
  return result;
#else
  return PyList_New(0);
#endif
}

PyObject* py_perthread_diag(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  return Py_BuildValue("(iKKK)",
      g_thread_registry.count.load(std::memory_order_relaxed),
      (unsigned long long)g_perthread_handler_count.load(std::memory_order_relaxed),
      (unsigned long long)g_perthread_write_idx.load(std::memory_order_relaxed),
      (unsigned long long)g_perthread_dropped.load(std::memory_order_relaxed));
#else
  return Py_BuildValue("(iKKK)", 0, 0ULL, 0ULL, 0ULL);
#endif
}

PyObject* py_get_thread_id(PyObject* /*self*/, PyObject* /*args*/) {
#if SCALENE_UNWIND_AVAILABLE
  return PyLong_FromUnsignedLongLong(get_thread_id());
#else
  return PyLong_FromLong(0);
#endif
}

PyMethodDef methods[] = {
    {"unwind_native_stack", py_unwind_native_stack, METH_VARARGS,
     "Walk the calling thread's native stack now; return a tuple of IPs."},
    {"resolve_ip", py_resolve_ip, METH_O,
     "Resolve an IP to (module, symbol, offset) via dladdr; None if unresolved."},
    {"warmup", py_warmup, METH_NOARGS,
     "Pre-fault the unwinder so first call from a signal handler is safe."},
    {"install_signal_unwinder", py_install_signal_unwinder, METH_O,
     "Install a sigaction handler on the given signal that captures the "
     "interrupted stack into the ring buffer and chains to the previous "
     "handler. Idempotent. Returns True on first install, False thereafter."},
    {"install_arrival_timestamper", py_install_arrival_timestamper, METH_O,
     "Install the CPU-signal C handler (chaining to the previous handler) "
     "to timestamp signal arrival, without capturing stacks."},
    {"forget_main_thread", py_forget_main_thread, METH_NOARGS,
     "Stop recording where the main thread is (call at exit)."},
    {"set_arrival_rearm_interval", py_set_arrival_rearm_interval, METH_O,
     "set_arrival_rearm_interval(seconds): while the Python handler for a "
     "SIGVTALRM arrival is pending, re-arm ITIMER_VIRTUAL with this interval "
     "so long C code keeps being sampled; 0 disables."},
    {"consume_arrival", py_consume_arrival, METH_NOARGS,
     "Return (wall_seconds, cpu_seconds, arrivals): seconds elapsed since "
     "the earliest CPU signal arrival not yet consumed, and each arrival "
     "since the last call as (wall age, CPU age, code id, byte offset), "
     "oldest first; clears them. None if none pending."},
    {"start_cpu_timer_thread", py_start_cpu_timer_thread, METH_VARARGS,
     "Windows: start a native thread that, every interval seconds, records "
     "an arrival time and trips signal signum (handled by CPython on the "
     "main thread), waiting for consume_arrival() before the next interval. "
     "Returns False elsewhere."},
    {"set_cpu_timer_interval", py_set_cpu_timer_interval, METH_O,
     "Windows: set the interval before the next timer tick."},
    {"stop_cpu_timer_thread", py_stop_cpu_timer_thread, METH_NOARGS,
     "Windows: stop the CPU timer thread."},
    {"drain_native_stack_buffer", py_drain_native_stack_buffer, METH_NOARGS,
     "Return a list of stack tuples captured by the signal handler since the "
     "last drain. Each tuple is innermost-first IPs."},
    {"dropped_count", py_dropped_count, METH_NOARGS,
     "Total samples lost to ring-buffer overrun (drain-side fell behind)."},
    {"handler_status", py_handler_status, METH_O,
     "Diagnostic: returns (current_handler_addr, our_handler_addr, flags) "
     "for the given signal. If addrs don't match, our handler was replaced."},
    {"diag_counts", py_diag_counts, METH_NOARGS,
     "Diagnostic: (handler_invocations, successful_unwinds, write_idx)."},
    // Per-thread sampling API
    {"install_perthread_sampler", py_install_perthread_sampler, METH_O,
     "Install a signal handler for per-thread sampling. Does not chain."},
    {"register_thread", py_register_thread, METH_NOARGS,
     "Register the calling thread for per-thread sampling. Returns slot index."},
    {"unregister_thread", py_unregister_thread, METH_NOARGS,
     "Unregister the calling thread from per-thread sampling."},
    {"signal_all_threads", py_signal_all_threads, METH_NOARGS,
     "Send the per-thread sampling signal to all registered threads (except self). "
     "Returns (num_signaled, num_errors)."},
    {"drain_perthread_stacks", py_drain_perthread_stacks, METH_NOARGS,
     "Drain per-thread stacks. Returns list of (thread_id, (ip, ...)) tuples."},
    {"perthread_diag", py_perthread_diag, METH_NOARGS,
     "Diagnostic: (registered_threads, handler_count, write_idx, dropped)."},
    {"get_thread_id", py_get_thread_id, METH_NOARGS,
     "Get the native thread ID for the calling thread."},
    {nullptr, nullptr, 0, nullptr},
};

PyModuleDef moduledef = {
    PyModuleDef_HEAD_INIT, "_scalene_unwind", nullptr, -1, methods,
    nullptr, nullptr, nullptr, nullptr,
};

}  // namespace

extern "C" PyObject* PyInit__scalene_unwind(void) {
  PyObject* m = PyModule_Create(&moduledef);
  if (!m) return nullptr;
#ifdef Py_GIL_DISABLED
  // Declare free-threaded safety so importing this module does not silently
  // re-enable the GIL on free-threaded (3.13t/3.14t) builds. Without this,
  // CPython restores the GIL with a RuntimeWarning, so Scalene never actually
  // runs free-threaded -- matches pywhere.cpp and get_line_atomic.cpp.
  PyUnstable_Module_SetGIL(m, Py_MOD_GIL_NOT_USED);
#endif
  PyModule_AddIntConstant(m, "available", SCALENE_UNWIND_AVAILABLE);
  // Expose the per-call cap so callers (and tests) read the single
  // source of truth instead of hard-coding the value.
  PyModule_AddIntConstant(m, "signal_all_batch", kSignalAllBatch);
  return m;
}
