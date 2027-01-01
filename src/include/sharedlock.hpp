#pragma once
#ifndef SHAREDLOCK_H
#define SHAREDLOCK_H

// The lock guarding a sample log shared by a program and the processes it
// forks (see samplefile.hpp). It lives in shared memory, so it outlives its
// holder: with a plain spin lock, a child killed while writing a record left
// the log locked for good, and every other process spun at its next sample
// (issue #551). This one records who holds it, so a waiter can take it over
// from a holder that no longer exists.
//
// Taking over needs no repair: a record only becomes part of the log when the
// write position moves past it, which is the last thing a writer does.

#if defined(_WIN32)

#include <heaplayers.h>

using SharedLock = HL::SpinLock;

#else

#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/types.h>
#include <unistd.h>

#include <atomic>

#if defined(__linux__)
#include <sys/syscall.h>
#elif defined(__APPLE__)
#include <sys/sysctl.h>
#endif

class SharedLock {
 public:
  void lock() {
    const int32_t self = currentId();
    if (!tryAcquire(0, self)) {
      contendedLock(self);
    }
  }

  void unlock() { _holder.store(0, std::memory_order_release); }

 private:
  static constexpr int SPINS_PER_YIELD = 1000;
  static constexpr int YIELDS_PER_CHECK = 100;

  // The id of the thread or process holding the lock; 0 if it is free.
  std::atomic<int32_t> _holder{0};

  bool tryAcquire(int32_t expected, int32_t self) {
    return _holder.compare_exchange_strong(expected, self,
                                           std::memory_order_acquire,
                                           std::memory_order_relaxed);
  }

  __attribute__((noinline)) void contendedLock(int32_t self) {
    int yields = 0;
    while (!tryAcquire(0, self)) {
      int spins = 0;
      while (_holder.load(std::memory_order_relaxed) != 0 &&
             spins < SPINS_PER_YIELD) {
        spins++;
      }
      if (spins < SPINS_PER_YIELD) {
        continue;
      }
      sched_yield();
      if (++yields % YIELDS_PER_CHECK == 0) {
        const int32_t holder = _holder.load(std::memory_order_relaxed);
        // If several waiters see the same dead holder, one of them wins.
        if (holder != 0 && !isRunning(holder) && tryAcquire(holder, self)) {
          return;
        }
      }
    }
  }

  // Threads, where the system lets us look them up: one can disappear while
  // its process lives on (when another thread calls exec).
  static int32_t currentId() {
#if defined(__linux__)
    return static_cast<int32_t>(syscall(SYS_gettid));
#else
    return static_cast<int32_t>(getpid());
#endif
  }

  // False only if the holder is certainly gone. A zombie counts as gone: it
  // stays one until its parent, which may be waiting here, reaps it.
  // We may be inside malloc or free, so this doesn't allocate, and it leaves
  // errno alone.
  static bool isRunning(int32_t id) {
    const int saved_errno = errno;
    const bool running =
        !(kill(id, 0) == -1 && errno == ESRCH) && !isZombie(id);
    errno = saved_errno;
    return running;
  }

  static bool isZombie(int32_t id) {
#if defined(__linux__)
    char buf[128];
    snprintf(buf, sizeof(buf), "/proc/%d/stat", static_cast<int>(id));
    const int fd = open(buf, O_RDONLY | O_CLOEXEC);
    if (fd == -1) {
      return false;
    }
    const ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) {
      return false;
    }
    buf[n] = '\0';
    // "pid (name) state ...", where the name can contain anything.
    const char* state = strrchr(buf, ')');
    return state != nullptr && (strncmp(state, ") Z", 3) == 0 ||
                                strncmp(state, ") X", 3) == 0);
#elif defined(__APPLE__)
    int mib[] = {CTL_KERN, KERN_PROC, KERN_PROC_PID, id};
    struct kinfo_proc info;
    size_t size = sizeof(info);
    return sysctl(mib, 4, &info, &size, nullptr, 0) == 0 &&
           size == sizeof(info) && info.kp_proc.p_stat == SZOMB;
#else
    return false;
#endif
  }
};

static_assert(sizeof(SharedLock) == sizeof(int32_t),
              "SharedLock must be plain shared memory");

#endif  // !_WIN32

#endif  // SHAREDLOCK_H
