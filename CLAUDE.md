# Scalene Development Guide

## Project Overview

Scalene is a high-performance CPU, GPU, and memory profiler for Python with AI-powered optimization proposals. It runs significantly faster than other Python profilers while providing detailed performance information. See the paper `docs/osdi23-berger.pdf` for technical details on Scalene's design.

**Key features:**
- CPU, GPU (NVIDIA/Apple), and memory profiling
- AI-powered optimization suggestions (OpenAI, Anthropic, Azure, Amazon Bedrock, Gemini, Ollama)
- Web-based GUI and CLI interfaces
- Jupyter notebook support via magic commands (`%scrun`, `%%scalene`)
- Line-by-line profiling with low overhead
- Separates Python time from native/C time

**Platform support:** Linux, macOS, WSL 2 (full support); Windows (partial support)

## Build & Test Commands

```bash
# Install in development mode
pip install -e .

# Run all tests
python3 -m pytest tests/

# Run tests for a specific Python version
python3.X -m pytest tests/

# Run linters
mypy scalene
ruff check scalene

# Run a single test file
python3 -m pytest tests/test_coverup_83.py -v
```

## Project Structure

### Core Profiler Components (`scalene/`)

- **`scalene_profiler.py`** - Main profiler class (`Scalene`). Entry point for profiling. Uses signal-based sampling for CPU profiling. Coordinates all profiling subsystems.
- **`scalene_statistics.py`** - `ScaleneStatistics` class. Collects and aggregates profiling data. Key types: `ProfilingSample`, `MemcpyProfilingSample`. Uses `RunningStats` for statistical aggregation.
- **`scalene_output.py`** - Profile output formatting for CLI/HTML
- **`scalene_json.py`** - `ScaleneJSON` class for JSON output format
- **`scalene_analysis.py`** - Profile analysis logic

### Entry Points

- **`__main__.py`** - Entry point for `python -m scalene`
- **`profile.py`** - Entry point for `--on`/`--off` control of background profiling

### Configuration & Arguments

- **`scalene_config.py`** - Version info (`scalene_version`, `scalene_date`) and constants:
  - `SCALENE_PORT = 11235` - Default port for web UI
  - `NEWLINE_TRIGGER_LENGTH` - Must match `src/include/sampleheap.hpp`
- **`scalene_arguments.py`** - `ScaleneArguments` class (extends `argparse.Namespace`) with all profiler options and their defaults defined in `ScaleneArgumentsDict`
- **`scalene_parseargs.py`** - `ScaleneParseArgs.parse_args()` builds the argument parser. `RichArgParser` provides colored help output (uses Rich on Python < 3.14, native argparse colors on 3.14+)

### Signal Handling

- **`scalene_signals.py`** - Signal definitions for CPU sampling
- **`scalene_signal_manager.py`** - Manages signal handlers
- **`scalene_sigqueue.py`** - Signal queue management
- **`scalene_client_timer.py`** - Timer for periodic profiling

### GPU Support

- **`scalene_nvidia_gpu.py`** - NVIDIA GPU profiling via `pynvml`
- **`scalene_apple_gpu.py`** - Apple GPU profiling (Metal)
- **`scalene_accelerator.py`** - Generic accelerator interface
- **`scalene_neuron.py`** - AWS Neuron support

### Library Profilers (PyTorch, JAX, TensorFlow)

- **`scalene_torch.py`**, **`scalene_jax.py`**, **`scalene_tensorflow.py`** -
  wrap each framework's own profiler (started only with `--gpu`), merged
  into per-line times by `LibraryProfilerRegistry`
  (`scalene_library_registry.py`).
- **Never import a framework at module level** (#1177). These modules are
  imported by `scalene_profiler.py` on every run; when they imported their
  framework, a program using none of them took 7 s under `scalene run --cpu`
  (TensorFlow + JAX installed) instead of 0.7 s, and found them in
  `sys.modules`. `is_*_available()` checks with `find_spec` only
  (`module_installed()`); the framework is imported by the profiler's
  `start()` (`_load_torch()` etc.).
- **Profilers start when the program imports the framework.**
  `start_all()` starts those whose `module_name` is already in
  `sys.modules` and puts an `_ImportWatcher` at the front of
  `sys.meta_path` for the rest: it wraps the real loader's `exec_module`
  for that one module, so the profiler starts right after the framework
  finishes importing, in the importing thread (never in a signal handler),
  and then removes itself.
- **The torch profiler records only in short sample windows**
  (`TorchProfiler.step()`, called on every CPU sample). Processing a
  window's events (`prof.events()`) runs in the signal handler and costs
  ~20 us per op: a 0.25 s window of small CPU ops took 5 s. So windows are
  sized to cost ~`_WINDOW_COST_TARGET` to process (the first ends at the
  first CPU sample), one left long by a late sample is discarded, torch's
  profiler is *off* between windows (recording continuously slowed CUDA
  work ~25%), and stopping/restarting it counts against
  `_PROCESS_BUDGET`. Totals are scaled by total time / sampled time.
  Window lengths at most double (from `_FIRST_SAMPLE_WINDOW`): on CUDA the
  first window spans device setup (few ops, no CPU samples for 150-250 ms),
  and the 0.25 s window sized from it, landing in a loop of small ops, took
  1.2 s to stop and process.
- **Never stop torch's profiler inside a trace callback.** `step()`
  returns at once when `scalene._frame_peek.in_trace_callback()`
  (`tstate->tracing > 0`) is true. torch's `with_stack` profile callback
  (`PythonTracer::pyProfileFn`) calls `repr()` on each C callable the first
  time a session sees it (`ValueCache::store<PyCCall>`); that can run
  Python code, so CPython runs pending signal handlers *inside* the
  callback, and a window stop there frees the tracer state the callback
  then writes to: SIGSEGV in `pyProfileFn` or `abort()` in `free()` under
  `flat_hash_map::emplace_new_key` (torch 2.11, Python 3.13; gdb showed the
  stop's backtrace running under `pyProfileFn` -> `pybind11::repr`).
  Plain torch reproduces it (a SIGALRM handler toggling a CPU-only
  `with_stack` profiler every 5 ms: 10 of 10 runs). Guarded: 0 of 90
  Scalene runs crashed vs 3 of 30; it postponed one window end in 24 runs.
- **The first torch profiler window records no Python stacks**
  (`with_stack=False`; it isn't processed, and the next window ends at the
  next CPU sample). Before the guard above, this cut `--gpu` crashes from
  ~25% to ~0.6% (the first session after `import torch` meets the most new
  callables). Tests that drive `TorchProfiler` directly call `step()` once
  after `start()`, as the first CPU sample would.
- **macOS builds probe `-arch` support with the build's own flags**
  (`compiler_archs()` in `setup.py`; `ARCHFLAGS`, if set, wins). Probing
  without them made conda-forge's osx-64 build (`-march=core2`) try arm64
  slices too and fail.
- **Kineto keeps CUPTI attached after a profiling session** (torch 2.11,
  CUDA): once torch's profiler has run, even CPU-only and stopped, small CUDA
  ops stay ~30% slower for the rest of the process. This is most of what is
  left of `--gpu`'s overhead on small CUDA ops (6.6 s vs 3.9 s unprofiled
  and 4.4 s without the torch profiler; NVIDIA T4G).
  `TEARDOWN_CUPTI=1` removes it (5.0 s), but **don't set it**: with it, plain torch
  hangs at interpreter exit after a profiler session that starts before
  CUDA is initialized (as Scalene's does, at `import torch`), and GPU kernel
  time went missing (0.08 s of a true 0.25 s).

### Memory Profiling

- **`scalene_memory_profiler.py`** - Memory profiling logic
- **`scalene_leak_analysis.py`** - Memory leak detection (experimental, `--memory-leak-detector`)
- **`scalene_mapfile.py`** - `ScaleneMapFile` for memory-mapped communication with native extension
- **`scalene_preload.py`** - Sets up `LD_PRELOAD`/`DYLD_INSERT_LIBRARIES` for native memory tracking

### Jupyter Integration

- **`scalene_magics.py`** - Jupyter magic commands (`%scrun` for line mode, `%%scalene` for cell mode)
- **`scalene_jupyter.py`** - Jupyter notebook support utilities

### Pytest Integration

- **`pytest_scalene.py`** - Pytest plugin (registered via the `pytest11` entry
  point in `pyproject.toml`). Adds `pytest --scalene` (in-process CPU
  profiling), `--scalene-memory`/`--scalene-gpu` (re-exec under `scalene run`
  so libscalene is preloaded), `--scalene-outfile`, and `--scalene-args`. The
  `@pytest.mark.scalene` marker narrows profiling to only the marked tests.
  Resolves [issue #70](https://github.com/plasma-umass/scalene/issues/70).
  Relies on two `Scalene` accessors added for programmatic entry points:
  `get_initialized()` (detect we're already under `scalene run`) and
  `set_program_path()` (point tracing at the test rootdir instead of pytest's
  site-packages location). When running under `scalene run -m pytest`, the
  plugin repoints the program path so the test files are profiled instead of
  producing an empty profile.
- **pytest-xdist:** a distributed run (`-n N`, `--dist`) also takes the re-exec
  path, even for plain `--scalene`. Under `scalene run`, xdist's execnet
  launches its workers through Scalene's python alias, so each worker runs as a
  child (`scalene run --pid=<controller>`), dumps its stats, and
  `ScaleneStatistics.merge_stats` folds them into one profile — per-line
  samples summed, `elapsed_time` maxed, which is correct for parallel workers.
  Every pickled field must be merged (#1180): per-line memory aggregates and
  allocation velocity are summed (average = aggregate / summed count), the
  Python share of the peak goes with `max_footprint`, task names are
  unioned, and leak scores keep, per line, the process most likely to leak
  (#1181; summing let weak per-process evidence add up to a false leak).
  A parent with the leak detector off passes `--no-memory-leak-detector`
  (hidden) to its children.
  `-n 0` is *not* distributed (xdist leaves `dist == "no"`) and stays
  in-process. `--cpu-only` is passed on this re-exec unless the user asked for
  memory/GPU, so `--scalene` keeps meaning CPU.
- **Memory profiling in `-c`-launched processes:** `Scalene.set_program_path()`
  re-registers pywhere's native `TraceConfig` (via `_register_files_to_profile`)
  when memory profiling is on. This matters far more than it looks:
  `whereInPython` returns 0 outright when that config is missing, and
  `sampleheap.hpp` only writes an allocation record when `where(...)` returns
  non-zero — so a missing TraceConfig means libscalene records **nothing**, not
  merely mis-attributed lines. Scalene's normal startup registers it while
  preparing to run a program file; an interpreter started as `python -c ...`
  (how xdist's execnet launches workers) never takes that path. Symptom when
  broken: `max_footprint_mb == 0`, empty memory timeline, and 0 MB on every
  line, for a workload that reports tens of MB serially.

### Child Python Processes

Python processes a program starts go through an alias of `sys.executable`
that runs `scalene run --pid=<parent> ... --- -c <code>`; they dump their
stats for the parent to merge. That includes multiprocessing's "spawn"
workers. (They ran unprofiled from February to December 2026, on the theory
that the timer signal corrupted their pipes; thousands of transfers of up to
2 MB under 1-2 ms sampling show no such thing.) Two rules:

- **A child never writes the profile file**, even with no samples: it can
  finish after its parent, and an empty `{}` then replaces the real profile
  (it did, with the default output file name).
- `multiprocessing.resource_tracker` runs unprofiled: it isn't the program's
  code, and it outlives the parent.

**Windows** needs its own way in for multiprocessing
(`scalene_windows_spawn.py`), whose handles must go to the very process that
`CreateProcess()` starts: not a `.bat` alias, nor a venv's launcher. So it
starts the real Python with `-m scalene run` added. `terminate()` there kills
at once, so it first asks the worker to save its stats (a named event).
`Pool.terminate()` also makes idle workers finish by themselves; only one of
the worker's two threads may save, or the other ends the process midway (that
lost a worker's data in 15 of 181 runs, and 0 of 181 since). Until December
2026 the argument parser also dropped `--pid` on Windows, so no child's stats
were ever merged there. `tests/test_spawn_worker_numbers.py` compares the
profile with times the program measures itself.

### Replacement Modules (`replacement_*.py`)

These modules monkey-patch standard library functions to capture profiling data during blocking operations:
- **`replacement_fork.py`** - Tracks `os.fork()`
- **`replacement_exit.py`** - Tracks `sys.exit()`
- **`replacement_lock.py`**, **`replacement_mp_lock.py`**, **`replacement_sem_lock.py`** - Lock acquisition timing
- **`replacement_thread_join.py`**, **`replacement_pjoin.py`** - Thread/process join timing
- **`replacement_signal_fns.py`** - Signal function replacements
- **`replacement_poll_selector.py`** - I/O polling timing
- **`replacement_get_context.py`** - Multiprocessing context

### Utilities

- **`runningstats.py`** - `RunningStats` class for online statistical calculations (mean, variance)
- **`scalene_funcutils.py`** - Function utilities
- **`scalene_utility.py`** - General utilities
- **`sparkline.py`** - Sparkline generation for memory visualization
- **`syntaxline.py`** - Syntax-highlighted source code lines
- **`adaptive.py`** - Adaptive sampling logic
- **`time_info.py`** - Time measurement utilities
- **`sorted_reservoir.py`** - Reservoir sampling for bounded-size sample collection
  (per-line CPU sample times)
- **`timeline_reservoir.py`** - Bounded-size memory timelines. Keeps the
  lowest, highest and last point of each time slice, doubling the slice length
  when there are too many. Don't sample a *curve* uniformly: a uniform
  reservoir of allocation events drew a program with four 400 MB spikes at 23%
  of its true peak, and turned a slow 252 MB rise and fall between two busy
  phases into a flat line. The GUI draws it with `step-after` (sloped lines
  between samples were wrong by up to 16% of the peak even with every event
  kept), and the CLI sparklines show each slice's highest value

### GUI (`scalene/scalene-gui/`)

Web-based GUI built with TypeScript, bundled with esbuild.

**Core Files:**
- **`index.html.template`** - Jinja2 template for main GUI page (rendered by `scalene_utility.py`)
- **`scalene-gui.ts`** - Main TypeScript entry point, UI event handlers, initialization
- **`scalene-gui-bundle.js`** - Bundled JavaScript output (generated, do not edit directly)

**AI Provider Modules:**
- **`openai.ts`** - OpenAI API integration (`sendPromptToOpenAI`, `fetchOpenAIModels`). Uses the Responses API for api.openai.com (the only API serving the `-pro` models) and Chat Completions for a custom OpenAI-compatible URL
- **`anthropic.ts`** - Anthropic Claude API integration
- **`gemini.ts`** - Google Gemini API integration (`sendPromptToGemini`, `fetchGeminiModels`)
- **`optimizations.ts`** - Provider dispatch logic, prompt generation
- **`persistence.ts`** - localStorage persistence with environment variable fallbacks

**Support Files:**
- **`launchbrowser.py`** - Opens browser to GUI (default port 11235)
- **`find_browser.py`** - Cross-platform browser detection

**Vendored Assets (for offline support):**
- **`jquery-3.6.0.slim.min.js`** - jQuery (vendored locally, not loaded from CDN)
- **`bootstrap.min.css`** - Bootstrap 5.1.3 CSS
- **`bootstrap.bundle.min.js`** - Bootstrap 5.1.3 JS with Popper
- **`prism.css`** - Syntax highlighting styles
- **`favicon.ico`** - Scalene favicon
- **`scalene-image.png`** - Scalene logo

These assets are copied, with the page, into a fresh private (0700) temp directory that `launchbrowser.py` serves and deletes on exit, enabling the GUI to work in air-gapped/offline environments. Never serve the shared system temp dir itself.

**Building the GUI:**
```bash
npm --prefix scalene/scalene-gui run build
```
The `build` script in `scalene/scalene-gui/package.json` invokes esbuild
with `--minify --sourcemap --target=es2020`. The minified bundle is what
gets checked in (≈1.1 MB vs ≈2.5 MB unminified). A `build:dev` variant
(no minification) is available for debugging.

### Native Extensions (`src/`)

C++ code for low-overhead memory allocation tracking:

**Headers (`src/include/`):**
- **`sampleheap.hpp`** - Sampling heap allocator. Key constant `NEWLINE` must match Python config.
- **`memcpysampler.hpp`** - Intercepts `memcpy` to track copy volume
- **`pywhere.hpp`** - Tracks Python file/line info for allocations
- **`samplefile.hpp`** - File-based communication with Python
- **`sampler.hpp`**, **`poissonsampler.hpp`**, **`thresholdsampler.hpp`** - Sampling strategies
- **`scaleneheader.hpp`** - Common header definitions

**Sources (`src/source/`):**
- **`libscalene.cpp`** - Main native library (loaded via `LD_PRELOAD`)
- **`pywhere.cpp`** - Python location tracking implementation
- **`get_line_atomic.cpp`** - Atomic line number access
- **`traceconfig.cpp`** - Trace configuration

### Vendor Libraries (`vendor/`)

- **`Heap-Layers/`** - Memory allocator infrastructure (by Emery Berger)
- **`printf/`** - Async-signal-safe printf implementation

## Key Patterns

### Python Version Compatibility

The codebase supports Python 3.8-3.14. Version-specific code uses:

```python
if sys.version_info >= (3, 14):
    # Python 3.14+ specific code
else:
    # Older Python versions
```

**Type Annotation Compatibility (Python 3.8/3.9):**
- **Do NOT use `X | Y` union syntax** in runtime-evaluated annotations (PEP 604 requires Python 3.10+). Use `Optional[X]` or `Union[X, Y]` from `typing` instead.
- **Do NOT use `list[X]`, `dict[K, V]`, `tuple[X, ...]`** in runtime-evaluated annotations (PEP 585 lowercase generics require Python 3.9+). Use `List`, `Dict`, `Tuple` from `typing` for 3.8 support.
- Adding `from __future__ import annotations` makes all annotations strings (not evaluated at runtime), which allows modern syntax on older Python. However, this can break code that inspects annotations at runtime (e.g., dataclasses, pydantic).
- The safest approach for this codebase: use `typing.Optional`, `typing.Union`, `typing.List`, `typing.Tuple`, `typing.Dict` in all annotation positions that are evaluated at runtime (function signatures, variable annotations outside `if TYPE_CHECKING` blocks).

**Python 3.13 Changes (`dis` module):**
- `dis.Instruction.starts_line` changed from `int | None` (line number) to `bool`
- New `dis.Instruction.line_number` attribute (`int | None`) added for the actual line number
- On Python < 3.13, `starts_line` is only set on the **first** instruction of each source line; use a line-tracking loop to propagate line numbers to subsequent instructions

**Bytecode/Opcode Compatibility (`dis` module):**
- **Never match specific opcode names** (e.g., `JUMP_BACKWARD`, `JUMP_ABSOLUTE`, `POP_JUMP_IF_TRUE`). Opcode names change across Python versions — for example, Python 3.10 while loops use `POP_JUMP_IF_TRUE` for backward jumps, Python 3.11+ uses `JUMP_BACKWARD`, and `JUMP_ABSOLUTE` was removed in 3.12.
- **Always use abstract `dis` module categories** when possible: `dis.hasjabs` (absolute jump opcodes), `dis.hasjrel` (relative jump opcodes), `dis.hasconst`, `dis.hasname`, etc. These are maintained by CPython and work across all versions.
- For call detection, matching `opname.startswith("CALL")` is acceptable since that prefix has been stable, but prefer opcode integer sets over name strings for hot paths.
- When checking jump direction (forward vs backward), use `instr.argval` (which `dis` resolves to an absolute offset) and compare against `instr.offset`, rather than relying on opcode names to imply direction.

**Python 3.14 Changes:**
- `argparse` now has built-in colored help output (`color=True` parameter)
- `RichArgParser` uses Rich for colors on Python < 3.14, native argparse colors on 3.14+

### Argument Parsing (`scalene_parseargs.py`)

```python
class RichArgParser(argparse.ArgumentParser):
    """ArgumentParser that uses Rich for colored output on Python < 3.14."""

    def __init__(self, *args, **kwargs):
        if sys.version_info < (3, 14):
            from rich.console import Console
            self._console = Console()
        else:
            self._console = None
        super().__init__(*args, **kwargs)
```

The `_colorize_help_for_rich()` function applies Python 3.14-style colors using Rich markup:
- `usage:` and `options:` → bold blue
- Program name → bold magenta
- Long options (`--foo`) → bold cyan
- Short options (`-h`) → bold green
- Metavars (`FOO`) → bold yellow

### GUI Patterns

**Preventing Browser Password Prompts:**
Use `autocomplete="one-time-code"` on password/API key inputs to prevent browsers from offering to save them:
```html
<input type="password" id="api-key" autocomplete="one-time-code">
```

**Show/Hide Password Toggle:**
```typescript
function togglePassword(inputId: string, button: HTMLButtonElement): void {
  const input = document.getElementById(inputId) as HTMLInputElement;
  if (input.type === "password") {
    input.type = "text";
    button.textContent = "Hide";
  } else {
    input.type = "password";
    button.textContent = "Show";
  }
}
```

**Provider Field Visibility:**
Use CSS classes to show/hide provider-specific fields:
```typescript
function toggleServiceFields(): void {
  const service = (document.getElementById("service") as HTMLSelectElement).value;
  // Hide all provider sections
  document.querySelectorAll(".provider-section").forEach((el) => {
    (el as HTMLElement).style.display = "none";
  });
  // Show selected provider section
  const section = document.querySelector(`.${service}-fields`);
  if (section) (section as HTMLElement).style.display = "block";
}
```

**Persistent Form Elements:**
Add class `persistent` to inputs that should be saved/restored from localStorage:
```html
<input type="text" id="api-key" class="persistent">
```
The `persistence.ts` module handles save/restore automatically.

**Standalone HTML Generation:**
The `generate_html()` function in `scalene_utility.py` supports a `standalone` parameter:
- When `standalone=False` (default): Assets are referenced as local files (e.g., `<script src="jquery-3.6.0.slim.min.js">`)
- When `standalone=True`: All assets are embedded inline (JS/CSS as text, images as base64)

The Jinja2 template uses conditionals:
```html
{% if standalone %}
<script>{{ jquery_js }}</script>
<style>{{ bootstrap_css }}</style>
{% else %}
<script src="jquery-3.6.0.slim.min.js"></script>
<link href="bootstrap.min.css" rel="stylesheet">
{% endif %}
```

### Module Imports

When importing submodules, be explicit:

```python
# Correct - mypy can verify this
import importlib.util
importlib.util.find_spec(mod_name)

# Wrong - mypy error: Module has no attribute "util"
import importlib
importlib.util.find_spec(mod_name)
```

## Testing

### Test Files (`tests/`)

- **`test_coverup_*.py`** - Auto-generated coverage tests
- **`test_runningstats.py`** - Statistics tests (requires `hypothesis`)
- **`test_scalene_json.py`** - JSON output tests (requires `hypothesis`)
- **`test_nested_package_relative_import.py`** - Import handling tests

### Test Dependencies

```bash
pip install pytest pytest-asyncio hypothesis
```

### Running Tests Across Python Versions

```bash
for v in 3.9 3.10 3.11 3.12 3.13 3.14; do
    python$v -m pytest tests/test_coverup_83.py -v
done
```

### Flaky Smoketests

The smoketests in `test/` can be flaky due to timing/sampling issues inherent to profiling:

- **"No non-zero lines in X"** - The profiler didn't collect enough samples. This happens when the test runs too quickly or signal delivery timing varies.
- **"Expected function 'X' not returned"** - A function wasn't sampled. Common with short-running functions.

These failures are usually timing-related and pass on re-run. They're more common on CI due to variable machine load.

### Port Binding in Tests

When testing port availability, never use hardcoded ports - they may already be in use on CI runners:

```python
# Bad - port 49200 might be in use
port = 49200
sock.bind(("", port))

# Good - find an available port first
port = find_available_port(49200, 49300)
if port is None:
    return  # Skip test if no ports available
sock.bind(("", port))
```

## CI/CD (`.github/workflows/`)

- **`run-linters.yml`** - Runs mypy and ruff on Python 3.9-3.14
- **`tests.yml`** - Runs pytest on Python 3.9-3.14 (Linux, macOS); on Windows, only the tests listed in `run-tests-windows`, including multiprocessing workers' numbers. The free-threaded jobs (`3.13t`, `3.14t`) pass even when tests fail: read their logs
- **`build-wheels.yml`** - On every PR: isolated PEP 517 build (`python -m build`: sdist, then wheel from the sdist) on Linux, macOS, and Windows (Python 3.9 and 3.14); checks the sdist and wheel contents, then installs the wheel into a fresh venv and profiles a program with a pure-Python phase, a C-call phase, a numpy-operator phase and a `list +` phase (C code holding the GIL), requiring the first to be mostly Python and the others mostly native; a diagnostic step prints the runner's timer lateness and clock resolution
- **`build-and-upload.yml`** - Build and publish to PyPI

## Common Tasks

### Adding a New CLI Option

1. Add default value in `scalene_arguments.py`:
   ```python
   class ScaleneArgumentsDict(TypedDict, total=False):
       my_option: bool
   ```

2. Add argument in `scalene_parseargs.py`:
   ```python
   parser.add_argument(
       "--my-option",
       dest="my_option",
       action="store_true",
       default=defaults.my_option,
       help="Description of option",
   )
   ```

### Adding a New AI Provider

1. **Register its models in `models.ts`**: add an entry to `MODEL_REGISTRY`
   (select ID, custom-model field ID, default, curated list). Model IDs must
   not appear anywhere else (see [Model IDs](#model-ids)).

2. **Create provider module** (`scalene/scalene-gui/newprovider.ts`):
   ```typescript
   export async function sendPromptToNewProvider(
     prompt: string,
     apiKey: string,
     model: string  // resolved by the caller; don't read the DOM for it
   ): Promise<string> {
     // API call implementation. If the provider says the model doesn't
     // exist, throw new ModelNotFoundError("newprovider", model, message).
   }

   export async function fetchNewProviderModels(apiKey: string): Promise<string[]> {
     // Optional: fetch available models from API
   }
   ```

3. **Update `optimizations.ts`**:
   - Import the new module
   - Add a case in the dispatch switch that calls
     `sendWithModelRecovery("newprovider", apiKey, (model) => sendPromptToNewProvider(prompt, apiKey, model))`
   - If it can list models, add it to `listAvailableModels()` in `model-recovery.ts`

4. **Update `index.html.template`**:
   - Add option to `#service` select dropdown
   - Add provider section with API key input, an empty model `<select>`
     (filled from `models.ts`), etc.
   - Add CSS for `.newprovider-fields` visibility

5. **Update `scalene-gui.ts`**:
   - Add provider to `toggleServiceFields()` function
   - Add a `refreshModels(...)` wrapper if dynamic model fetching is supported
   - Update `getDefaultProvider()` if env var support is needed

6. **Update `persistence.ts`** (for env var support):
   - Add mapping in `envKeyMap` for new fields

7. **Update `launchbrowser.py`** (for env var support):
   - Add the field and its environment variable(s) to `ENV_API_KEY_VARIABLES`
   - Add the field to `EnvApiKeys` and `envKeyMap` in `persistence.ts`
   - Add its `scalene config` keys to `CONFIG_KEYS` (and `SECRET_KEYS`) in
     `scalene_ai_config.py`, and `default_provider`'s `PROVIDERS`

8. **Rebuild the bundle**:
   ```bash
   npm --prefix scalene/scalene-gui run build
   ```

### Model IDs

Providers retire model IDs regularly (#1123), so the GUI treats them as data
that goes stale:

- **One file.** Every model ID lives in `scalene-gui/models.ts`
  (`MODEL_REGISTRY`). Dropdowns are filled from it at load time, and
  `tests/test_model_registry.py` fails if a model ID literal appears in any
  other GUI source or the template.
- **Aliases over snapshots.** Prefer IDs that providers move forward
  themselves (`claude-sonnet-5-5`, `gemini-flash-latest`) over dated snapshots.
- **Saved selections are migrated.** `RETIRED_MODELS` maps known-dead IDs to
  replacements, per provider (providers share names: an Azure deployment can
  be called `gpt-4.1` after OpenAI retires it); `persistence.ts` applies the
  select's provider's map when restoring a model `<select>`. Saved models not
  in the curated list (e.g. picked after a refresh) are kept.
- **Recovery at request time.** Providers throw `ModelNotFoundError` when a
  model is unknown; `sendWithModelRecovery()` (`model-recovery.ts`) fetches the
  provider's live list, ranks the models in the same family newest first,
  then the default (`rankReplacements()`), tries up to two, and saves the one
  that works. Models typed into a "Custom model" field are never switched.
- **Bedrock** needs inference-profile IDs (`global.anthropic.claude-...`); bare
  `anthropic.claude-...` IDs fail with "on-demand throughput isn't
  supported". Accounts may be refused newer models (`AccessDeniedException`,
  "not available for this account"), which recovery treats like a retired
  model, falling back through the older models in the curated list.

When a provider announces a retirement: update `MODEL_REGISTRY`, add the old
ID to that provider's `RETIRED_MODELS` entry, and rebuild the bundle.

**Weekly check.** `.github/workflows/update-models.yml` runs
`scripts/update_models.mjs`, which lists each provider's models (OpenAI,
Anthropic, Gemini, and Bedrock inference profiles; whichever have secrets set)
and, for curated models no longer listed, rewrites `models.ts` (newest
same-family successor, preferring undated aliases; default moved; old ID added
to `RETIRED_MODELS`), rebuilds the bundle, and opens a PR. It never adds models
on its own (newer ones are listed in the report), and it changes nothing for a
provider if over half its curated models vanish at once. Dry run locally:
`node --experimental-strip-types scripts/update_models.mjs --dry-run`
(`tests/test_update_models.py` covers the rewrite logic).

### Environment Variable API Keys

With `scalene view --api-keys-from-env` (opt-in), the GUI prepopulates API
keys from environment variables:

| Element ID | Environment Variable | Provider |
|------------|---------------------|----------|
| `api-key` | `OPENAI_API_KEY` | OpenAI |
| `anthropic-api-key` | `ANTHROPIC_API_KEY` | Anthropic |
| `gemini-api-key` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | Gemini |
| `azure-api-key` | `AZURE_OPENAI_API_KEY` | Azure OpenAI |
| `azure-api-url` | `AZURE_OPENAI_ENDPOINT` | Azure OpenAI |
| `aws-access-key` | `AWS_ACCESS_KEY_ID` | Amazon Bedrock |
| `aws-secret-key` | `AWS_SECRET_ACCESS_KEY` | Amazon Bedrock |
| `aws-region` | `AWS_DEFAULT_REGION` or `AWS_REGION` | Amazon Bedrock |

**Saved settings (`scalene config`, #911).** `scalene config set KEY [VALUE]`
saves AI provider settings (keys, custom models and URLs, Azure API version,
Ollama host/port, `default_provider`) in `~/.scalene/config.json`
(`scalene_ai_config.py`): created 0600 in a 0700 directory, replaced
atomically, unknown keys ignored. With no VALUE it reads one hidden (or from
a pipe), keeping keys out of shell history; `scalene config` lists them
with secrets masked (CodeQL flags printing any part of one). The local
server serves them at the same endpoint *without* the flag (saving them was
the opt-in); with the flag, environment variables override them.
`CONFIG_KEYS` maps each key to its `EnvApiKeys` field in `persistence.ts`
(`tests/test_ai_config.py` checks that every one exists). `defaultProvider`
is applied by `getDefaultProvider()`, not as a field, since the provider
section is chosen before fields are restored. localStorage (what the user
last typed in the GUI) still wins over both. Tests that start the server or
call `scalene config` must point `Path.home()` (or `HOME`, plus
`PYTHONUSERBASE` to keep the user site-packages) at a temp directory.

**Flow:**
1. `scalene view --api-keys-from-env` passes the flag to `launchbrowser.py`,
   whose local server reads the env vars and serves them from memory at
   `/env-api-keys.json`, over any saved settings (only the saved settings
   without the flag)
2. `loadEnvApiKeys()` in `persistence.ts` fetches that on page load (only when
   the page is served over HTTP), before persistent fields are restored
3. `persistence.ts` uses env vars as fallbacks when localStorage is empty;
   `prefillNonPersistentEnvFields()` fills the non-persistent OpenAI key

**Never embed credentials in the generated HTML.** `scalene-profile.html` is
written to the working directory, copied to the system temp dir, and
`--standalone` files exist to be shared (#1095;
`tests/test_html_credential_security.py` enforces this). The endpoint answers
only requests whose `Host` is `localhost:<port>`/`127.0.0.1:<port>` (blocks DNS
rebinding) and whose `Sec-Fetch-Site`, if sent, is same-origin; it sends no
CORS headers. The flag is rejected with `--cli`, `--html`, and `--standalone`.

### Updating Version

Edit `scalene/scalene_config.py`:
```python
scalene_version = "X.Y.Z"
scalene_date = "YYYY.MM.DD"
```

## Dependencies

Key runtime dependencies:
- `rich` - Terminal formatting and colors
- `cloudpickle` - Serialization
- `pynvml` - NVIDIA GPU support (optional)

See `requirements.txt` for full list.

## CLI Structure

Scalene uses a verb-based CLI with two main subcommands:

```bash
# Profile a program (saves to scalene-profile.json by default)
scalene run [options] yourprogram.py

# View an existing profile
scalene view [options] [profile.json]
```

### Run Subcommand Options

```bash
scalene run prog.py                      # profile, save to scalene-profile.json
scalene run -o my.json prog.py           # save to custom file
scalene run --cpu-only prog.py           # profile CPU only (faster)
scalene run -c config.yaml prog.py       # load options from config file
scalene run prog.py --- --arg            # pass args to program
```

### View Subcommand Options

```bash
scalene view                             # open in browser
scalene view --cli                       # view in terminal
scalene view --html                      # save to scalene-profile.html
scalene view --standalone                # save as self-contained HTML (all assets embedded)
scalene view myprofile.json              # open specific profile
```

### Profile Completion Message

After profiling completes, Scalene prints instructions for viewing the profile:
```
Scalene: profile saved to scalene-profile.json
  To view in browser:  scalene view
  To view in terminal: scalene view --cli
```

The filename is only included in the command if a non-default output file was used.

### YAML Configuration

Create a `scalene.yaml` file with options:

```yaml
outfile: my-profile.json
cpu-only: true
profile-only: "mypackage,utils"
cpu-percent-threshold: 5
```

Load with: `scalene run -c scalene.yaml prog.py`

YAML 1.1 reads an unquoted `on` or `off` as a boolean, even as a key;
`_ConfigLoader` keeps keys as strings, so `off: true` works.

### Advanced Options

Use `scalene run --help-advanced` to see all options including:
- `--profile-all` - profile all code, not just the target program
- `--profile-only PATH` - only profile files containing these strings
- `--profile-exclude PATH` - exclude files containing these strings
- `--profile-system-libraries` - profile Python stdlib and installed packages (skipped by default)
- `--gpu` - profile GPU time and memory
- `--memory` - profile memory usage
- `--stacks` - collect stack traces
- `--profile-interval N` - output profiles every N seconds

### Smoke Tests

Smoke tests in `test/` use the new CLI syntax:

```python
# test/smoketest.py
cmd = [sys.executable, "-m", "scalene", "run", "-o", str(outfile), *rest, fname]
```

### GitHub Workflows

Workflows in `.github/workflows/` use the new CLI:

```yaml
# Profile with interval, then view
- run: python -m scalene run --profile-interval=2 test/testme.py && python -m scalene view --cli

# Profile with module invocation
- run: python -m scalene run --- -m import_stress_test && python -m scalene view --cli
```

## Signal Handling

Scalene uses several Unix signals for profiling. The signal assignments are in `scalene_signals.py`:

| Signal | Purpose | Platform |
|--------|---------|----------|
| `SIGVTALRM` | CPU profiling timer (default) | Unix |
| `SIGALRM` | CPU profiling timer (real time mode) | Unix |
| `SIGILL` | Start profiling (`--on`) | Unix |
| `SIGBUS` | Stop profiling (`--off`) | Unix |
| `SIGPROF` | memcpy tracking | Unix |
| `SIGXCPU` | malloc tracking | Unix |
| `SIGXFSZ` | free tracking | Unix |

`SIGTERM` is also handled (not on Windows), to save the profile. The handler
then calls `die_from_sigterm()`, which restores the default action and
re-raises the signal: exiting with 143 looks the same to a shell, but gives a
Python parent an exit code of 143 instead of -15. The relaunching process
(`setup_preload()`) does the same when its child dies that way.

### Signal Conflicts with Libraries

Libraries like PyTorch Lightning may also use these signals. The `replacement_signal_fns.py` module handles conflicts:

**On Linux:** Uses real-time signals (`SIGRTMIN+1` to `SIGRTMIN+5`) for redirection. When user code sets a handler for a Scalene signal, their handler is redirected to a real-time signal. Calls to `raise_signal()` and `kill()` are also redirected transparently.

**On macOS/other platforms:** Uses handler chaining. Both Scalene's handler and the user's handler are called when the signal fires.

```python
# Platform-specific signal handling
_use_rt_signals = sys.platform == "linux" and hasattr(signal, "SIGRTMIN")

if _use_rt_signals:
    # Linux: redirect to real-time signals
    rt_base = signal.SIGRTMIN + 1
    _signal_redirects[signal.SIGILL] = rt_base
else:
    # macOS: chain handlers
    def chained_handler(sig, frame):
        scalene_handler(sig, frame)
        user_handler(sig, frame)
```

### Windows CPU Sampling: a Native Timer Thread

Windows has no timer signals. `start_cpu_timer_thread()` in
`src/source/native_unwind.cpp` starts a native thread that never takes the
GIL: every interval it records the tick time and trips Scalene's CPU signal
(`SIGBREAK`) with `PyErr_SetInterruptEx()` (`raise()` before 3.10), the way
Ctrl-Break would. CPython runs `cpu_signal_handler` on the main thread at
its next safe point, exactly as for a Unix timer signal, and the delay from
tick to handler classifies the sample (see the next section). Like a
one-shot timer, the next interval starts once the handler has called
`consume_cpu_signal_arrival()`; until then it records another tick (and the
main thread's location, by suspending it) every interval (#466). Measured on Windows (3.9, 3.11, 3.14):
pure Python is handled within 3-11 us (p99, also with every core busy);
C calls, numpy operators, and `big_list + big_list` are deferred 0.5-80 ms.
The threshold there is 0.05 ms (`NATIVE_DEFERRAL_THRESHOLD`): before 3.11,
CPython checks for signals after almost every bytecode, so with 0.2 ms the
last 0.2 ms of each short numpy operator counted as Python (3.9 reported
numpy loops as half Python).

Windows updates a process's CPU time (`os.times()`, `process_time()`) only
every 15.6 ms, longer than the sampling interval, so one sample's CPU time
means little: it is 0 or more than the wall time. Judging each sample alone
reported half of a pure-Python loop as system time and gave it 25.6% of a
run where an equally long loop of C calls got 21.0%. `CoarseCPUClock`
(`scalene_cpu_profiler.py`) carries the difference from sample to sample.

Don't use `Py_AddPendingCall()` for this: before 3.12, a call added from a
non-Python thread doesn't wake the main thread (the eval breaker is
computed for the calling thread), so it waits until something else does.

If the timer thread can't start (an extension that is missing or out of
date), Scalene raises instead of sampling some other way: the extension is
built on every platform and Scalene can't run without its other extensions
anyway. (A Python sampler-thread fallback was removed: it could never see C
code holding the GIL.)

### Sampling from a Python Thread (Apple SME)

On Apple Silicon with SME (#1056), `MacThreadSampler`
(`scalene_mac_sampler.py`) calls `cpu_signal_handler()` from a Python
background thread, with `thread_sampled=True`. Two lessons (learned when
Windows sampled this way):

- **No GIL-releasing calls on the sampling path.** Any system call there
  (e.g. `Path.resolve()`/`realpath()`) releases the GIL, and winning it back
  from a busy main thread can take ~20 ms (Windows: `realpath()` measured
  53 ms per call). `should_trace()` and everything it calls must stay pure
  computation; `scalene_tracing.py` canonicalizes paths with
  `abspath()`+`normcase()` on Windows and precomputes the library
  directories. Violating this made short programs record no CPU time at all.
- **Lateness is not native time** for a sampler thread: it is late whenever
  it waits for the GIL. `thread_sampled` decides Python vs native from the
  bytecode at `f_lasti`: at a CALL* means native; on Python 3.11+, stopped
  anywhere other than a GIL handoff point (RESUME, loop back-edge, CALL*;
  `ScaleneFuncUtils.is_gil_handoff_point()`) means the main thread released
  the GIL inside native code, so also native. It can't see C code that
  *holds* the GIL inside an operator (`big_list + big_list`).

### Python vs Native Time on the Signal Path (Linux/macOS)

`install_cpu_signal_timestamper()` puts a C-level handler
(`scalene_signal_unwinder` in `src/source/native_unwind.cpp`, which also
does `--stacks` unwinding when enabled) on the CPU timer signal. It records
when the signal *arrives*, then chains to CPython's trampoline. CPython runs
the Python-level `cpu_signal_handler` only at the next safe point, so the
delay from arrival to handler (`consume_cpu_signal_arrival()`) says what was
running at the sample instant: ~10 us for pure Python, milliseconds when C
code was running (calls *and* operators like numpy `a @ b` or
`big_list + big_list`). `process_cpu_sample()` classifies the whole sample
as native above `NATIVE_DEFERRAL_THRESHOLD` (0.2 ms), else Python.

Don't infer native time from how late the sample is relative to the armed
interval: macOS delays one-shot timers by "leeway" (median 3.7 ms late for
10 ms on an M1 Max, 23-31 ms on the `macos-latest` runner), which made pure
Python look 60-70% native. Without the extension, the old interval-excess
rule is the fallback.

### Which Line a Sample Belongs To (#466)

CPython's safe points are a call's return, a loop back-edge and a
function's entry (not every bytecode, on any version Scalene supports), so
the handler's own frame can be lines past where the signal arrived (`x @ y` alone on a line was charged to the next line that
calls something). So the C handler also records *where* the main thread
was: `scalene_peek_frame()` reads the current code object and instruction
offset, signal-safely. It lives in its own C extension,
`scalene._frame_peek` (`src/source/frame_peek.c`), the only code that
includes CPython's internal headers (MSVC can't compile them as C++), and
`_scalene_unwind` gets it through a capsule. It reads only when the signal
landed on the main thread (on Windows the timer thread suspends the main
thread to read it).
**Never dereference what it reads directly**: the signal can land while
the frame chain is mid-update. On 3.11/3.12, `_PyEval_EvalFrameDefault`
publishes its new `_PyCFrame` before setting `current_frame`, so for a few
instructions that field is leftover stack data; under the pytest plugin
(sys.monitoring callbacks enter the eval loop constantly) it pointed at
`None`, and following it segfaulted. Every read through a frame-chain
pointer goes through `safe_copy()` (`process_vm_readv` on Linux,
`mach_vm_read_overwrite` on macOS, SEH on Windows), which fails instead of
faulting; if it is unavailable (seccomp), there is simply no location.
While the Python handler is pending, the C handler keeps a CPU-time timer
(`ITIMER_VIRTUAL`) running (armed without marking a handled tick; see "Waits
Must Still Wake Up"), so long C code is sampled on every line it
spans; in wall-clock mode a record-only C handler takes `SIGVTALRM` for
this (the CPU-time timer can't fire inside a blocking system call, so it
adds no EINTRs). `consume_cpu_signal_arrival()` returns every arrival;
`ScaleneCPUProfiler._arrival_counts()` counts them per line, dropping
arrivals whose code object is no longer on the stack (returned functions,
Scalene's own handler, other threads). When a line is known, the bytecode
guesses (loop-body spreading, preceding CALL) are skipped; in tight
pure-Python loops they had put nearly everything on one line.

**Every arrival stands for the same CPU time**: the run's average so far
(total CPU of the samples split this way over their located arrivals), not
the sample's own time over its arrivals. In a loop the handler runs at the
same safe point every time, so the stretch after the last arrival always
falls on the line before it; a one-arrival sample (on that line) got the
whole stretch, while the operator's arrivals always share a sample with the
call's. Splitting per sample gave `p = big + big` 11-13% instead of 18% on
3.12/3.13. Measured on macOS after the change: 3.11-3.14 within 1 point of
the in-process truth (`time.process_time()` around each line, run *under*
Scalene: on 3.10 profiling itself makes the concatenation 40% faster, so
compare against that, not an unprofiled run). Making the re-arm intervals
exponential as well made no measurable difference.

Big-integer arithmetic calls `PyErr_CheckSignals()` mid-operation, so its
handler runs at once and it counts as Python, as it always has.

### Waits Must Still Wake Up (wall-clock mode)

Scalene's `SIGALRM` timer is one-shot, re-armed by its Python handler, and
that handler also delivers the program's own `setitimer()` signals
(`replacement_signal_fns.py`). So anything that keeps the handler from
running during a blocking wait can hang a program waiting for its own alarm
(`tests/test_timer_wakeups.py`):

- **The timer reloads every second** (`CPU_TIMER_BACKUP_INTERVAL`, the
  `it_interval` of every arm in `scalene_signal_manager.py`) until the handler
  re-arms it. A signal landing just before a wait begins (`signal.pause()`,
  `select.poll()`) is spent at the C level, and CPython runs the handler
  only when the wait ends; without the reload nothing ends it (this hung
  `test/signal_test.py` on CI). The C handler ignores a `SIGALRM` while the
  sample is pending: it only wakes the wait, it isn't another sample.
  Windows' timer thread has the same one-second backstop.
  The reload also fires *during* a handler call that takes over a second,
  and CPython runs Python signal handlers inside one another, so
  `cpu_signal_handler` returns at once if it is already running. Without
  that guard, a torch profiler window that took seconds to stop and parse
  (`TorchProfiler.step()`) was interrupted by nested calls every 10 ms
  (each re-armed the timer), and CI's parity test ran out of memory.
  The nested signal may be the one the outer call just armed, so the outer
  call then re-arms the timer; otherwise nothing fires until the reload.
- **Save the chained handler before installing the C handler**
  (`install_cpu_signal_hook()`). Blocking the signal meanwhile isn't enough:
  that covers only the calling thread, and `SIGALRM` can go to any other. A
  first tick chained to nothing left a one-second program with no samples.
- **Arm the timer even if the program's handler raises.** Its handler runs
  inside `cpu_signal_handler` (`raise_signal(SIGUSR1)`), so a timeout's
  exception passes through it; the re-arm is in a `finally`. Without that,
  repeated 0.1 s timeouts took 1 s each, and nothing was sampled meanwhile.
- **C-handler re-arms must not look like handled ticks.** libscalene's
  EINTR-retry interposer (#1060, `eintr_retry.hpp`) retries a wait only if
  `setitimer` was called since it began, i.e. the Python handler ran. Timers
  armed from `native_unwind.cpp` go through libscalene's
  `scalene_setitimer_untracked` (found with `dlsym`); calling `setitimer`
  there (as #1140 first did) made every Python-level `poll()`/`select()`
  that a Scalene tick interrupted retry in C, so with memory profiling on, a
  wait for the program's own alarm hung every time.

### Frame Line Number Can Be None (Python 3.11+)

In Python 3.11+, `frame.f_lineno` can be `None` in edge cases (e.g., during multiprocessing cleanup). Always use a fallback:

```python
lineno = frame.f_lineno if frame.f_lineno is not None else frame.f_code.co_firstlineno
```

## Native Extension Build Issues

### C++ Standard Library Conflicts with vendor/printf

The `vendor/printf/printf.h` header defines macros that conflict with C++ standard library:

```c
#define vsnprintf vsnprintf_
#define snprintf  snprintf_
```

This breaks `std::vsnprintf` in `<string>` and other headers. **Fix:** Include C++ standard headers BEFORE vendor headers in `src/source/libscalene.cpp`:

```cpp
// Include C++ standard headers FIRST
#include <cstddef>
#include <string>

// Then vendor headers that define conflicting macros
#include <heaplayers.h>  // Eventually includes printf.h
```

## Profiling Guide

See [Scalene-Agents.md](Scalene-Agents.md) for detailed information about interpreting Scalene's profiling output, including Python vs C time, memory metrics, and optimization strategies.

## Debugging Guide

See [Scalene-Debugging.md](Scalene-Debugging.md) for signal handler debugging, async profiling debugging, the profile output pipeline (three separate renderers!), and unbounded growth prevention patterns.

## GUI Development Guide

See [Scalene-GUI.md](Scalene-GUI.md) for adding new columns, Vega-Lite chart types, pie chart best practices (two-wedge rendering, rotating pies), and the chart rendering flow.
