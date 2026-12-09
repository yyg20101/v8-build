#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>
#include <span>
#include <thread>

#include <sys/mman.h>

#include "libplatform/libplatform.h"
#include "v8-fast-api-calls.h"
#include "v8.h"

#if !defined(V8_POINTER_COMPRESSION) || \
    (defined(V8_COMPRESS_POINTERS) != V8_POINTER_COMPRESSION)
#error "V8_POINTER_COMPRESSION does not match the SDK's v8-gn.h"
#endif
#ifdef V8_ENABLE_SANDBOX
#error "Magma's mmap-backed ArrayBuffer allocator requires a sandbox-free SDK"
#endif

namespace {

using namespace std::chrono_literals;

constexpr auto kPointerTag = v8::kExternalPointerTypeTagDefault;
constexpr auto kDeadline = 10s;
constexpr char kCachedScript[] = "function answer() { return 6 * 7; } answer()";
constexpr std::array<uint8_t, 39> kWasm = {
    0x00, 0x61, 0x73, 0x6d, 1, 0, 0, 0,          // header
    1, 5, 1, 0x60, 0, 1, 0x7f,                  // () -> i32
    3, 2, 1, 0,                                 // one function
    7, 10, 1, 6, 'a', 'n', 's', 'w', 'e', 'r', 0, 0,  // export answer
    10, 6, 1, 4, 0, 0x41, 42, 0x0b,             // i32.const 42
};
// Imports env.tick(i32) -> i32; exports run(n) summing env.tick(0..n-1) and lazy() -> 42.
constexpr std::array<uint8_t, 102> kProductionWasm = {
    0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00,
    0x01, 0x0a, 0x02, 0x60, 0x01, 0x7f, 0x01, 0x7f, 0x60, 0x00, 0x01, 0x7f,
    0x02, 0x0c, 0x01, 0x03, 0x65, 0x6e, 0x76, 0x04, 0x74, 0x69, 0x63, 0x6b, 0x00, 0x00,
    0x03, 0x03, 0x02, 0x00, 0x01,
    0x07, 0x0e, 0x02, 0x03, 0x72, 0x75, 0x6e, 0x00, 0x01, 0x04, 0x6c, 0x61, 0x7a, 0x79, 0x00, 0x02,
    0x0a, 0x2d, 0x02,
    0x26, 0x01, 0x02, 0x7f, 0x02, 0x40, 0x03, 0x40,
    0x20, 0x01, 0x20, 0x00, 0x48, 0x45, 0x0d, 0x01,
    0x20, 0x02, 0x20, 0x01, 0x10, 0x00, 0x6a, 0x21, 0x02,
    0x20, 0x01, 0x41, 0x01, 0x6a, 0x21, 0x01, 0x0c, 0x00,
    0x0b, 0x0b, 0x20, 0x02, 0x0b,
    0x04, 0x00, 0x41, 0x2a, 0x0b,
};

v8::Local<v8::String> String(v8::Isolate* isolate, const char* text) {
  return v8::String::NewFromUtf8(isolate, text).ToLocalChecked();
}

v8::MaybeLocal<v8::Value> Run(v8::Local<v8::Context> context, const char* text) {
  v8::Local<v8::Script> script;
  if (!v8::Script::Compile(context, String(v8::Isolate::GetCurrent(), text))
           .ToLocal(&script)) {
    return {};
  }
  return script->Run(context);
}

bool Check(bool passed, const char* surface) {
  if (!passed) std::fprintf(stderr, "Magma V8 smoke failed: %s\n", surface);
  return passed;
}

class MmapAllocator final : public v8::ArrayBuffer::Allocator {
 public:
  void* Allocate(size_t size) override { return AllocateUninitialized(size); }

  void* AllocateUninitialized(size_t size) override {
    if (size == 0) return nullptr;
    void* data = mmap(nullptr, size, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANON, -1, 0);
    if (data == MAP_FAILED) return nullptr;
    ++outstanding;
    return data;
  }

  void Free(void* data, size_t size) override {
    if (data && munmap(data, size) == 0) --outstanding;
  }

  std::atomic<unsigned> outstanding{0};
};

bool CheckArrayBuffer(v8::Local<v8::Context> context, MmapAllocator& allocator) {
  auto* isolate = v8::Isolate::GetCurrent();
  constexpr size_t kBytes = 64 * 1024;
  auto allocated = v8::ArrayBuffer::New(isolate, kBytes);
  if (allocated->ByteLength() != kBytes || allocator.outstanding == 0) {
    return false;
  }

  auto* data = static_cast<uint8_t*>(allocator.Allocate(kBytes));
  if (!data) return false;
  auto store = v8::ArrayBuffer::NewBackingStore(
      data, kBytes, [](void* memory, size_t size, void* owner) {
        static_cast<MmapAllocator*>(owner)->Free(memory, size);
      },
      &allocator);
  auto external = v8::ArrayBuffer::New(isolate, std::move(store));
  v8::Local<v8::Value> result;
  return external->GetBackingStore()->Data() == data && data[0] == 0 &&
         context->Global()->Set(context, String(isolate, "external"), external)
             .FromMaybe(false) &&
         Run(context, "new Uint8Array(external)[0] = 42").ToLocal(&result) &&
         data[0] == 42;
}

struct FastCalls {
  int fast = 0;
  int slow = 0;
  v8::Isolate* isolate;
};

int32_t FastAnswer(v8::Local<v8::Object>, int32_t value,
                   v8::FastApiCallbackOptions& options) {
  auto* calls = static_cast<FastCalls*>(
      options.DataV2().As<v8::External>()->Value(kPointerTag));
  if (options.isolate != calls->isolate) return -1;
  ++calls->fast;
  return value + 1;
}

void SlowAnswer(const v8::FunctionCallbackInfo<v8::Value>& info) {
  auto* calls = static_cast<FastCalls*>(
      info.DataV2().As<v8::External>()->Value(kPointerTag));
  ++calls->slow;
  auto context = info.GetIsolate()->GetCurrentContext();
  info.GetReturnValue().Set(info[0]->Int32Value(context).FromMaybe(0) + 1);
}

bool CheckFastApi(v8::Local<v8::Context> context) {
  auto* isolate = v8::Isolate::GetCurrent();
  FastCalls calls{0, 0, isolate};
  const auto fast = v8::CFunction::Make(FastAnswer);
  auto function = v8::FunctionTemplate::New(
      isolate, SlowAnswer, v8::External::New(isolate, &calls, kPointerTag),
      {}, 1, v8::ConstructorBehavior::kThrow, v8::SideEffectType::kHasSideEffect,
      &fast);
  v8::Local<v8::Function> callback;
  auto name = String(isolate, "fastAnswer");
  if (!function->GetFunction(context).ToLocal(&callback) ||
      !context->Global()->Set(context, name, callback).FromMaybe(false)) {
    return false;
  }
  v8::Local<v8::Value> result;
  const bool passed = Run(context, R"js(
    (() => {
      function hot(value) { return fastAnswer(value); }
      %PrepareFunctionForOptimization(hot);
      for (let i = 0; i < 200; ++i) if (hot(i) !== i + 1) return false;
      %OptimizeFunctionOnNextCall(hot);
      for (let i = 0; i < 200; ++i) if (hot(i) !== i + 1) return false;
      return true;
    })()
  )js").ToLocal(&result) && result->IsTrue() && calls.fast > 0 && calls.slow > 0;
  return context->Global()->Delete(context, name).FromMaybe(false) && passed;
}

struct WasmInput {
  std::span<const uint8_t> cached;
  bool cache_accepted = false;
};

void StreamWasm(const v8::FunctionCallbackInfo<v8::Value>& info) {
  auto* isolate = info.GetIsolate();
  auto stream = v8::WasmStreaming::Unpack(isolate, info.DataV2());
  if (!stream) return;
  auto* input = static_cast<WasmInput*>(isolate->GetData(0));
  if (!input) return;
  if (!input->cached.empty()) stream->SetHasCompiledModuleBytes();
  stream->OnBytesReceived(kWasm.data(), 8);
  stream->OnBytesReceived(kWasm.data() + 8, kWasm.size() - 8);
  if (input->cached.empty()) {
    stream->Finish({});
  } else {
    stream->Finish([&](v8::WasmStreaming::ModuleCachingInterface& cache) {
      input->cache_accepted = std::ranges::equal(cache.GetWireBytes(), kWasm) &&
                              cache.SetCachedCompiledModuleBytes(input->cached);
    });
  }
}

bool CheckWasm(v8::Local<v8::Context> context, v8::Platform* platform,
               v8::OwnedBuffer& bytes) {
  auto* isolate = v8::Isolate::GetCurrent();
  WasmInput input{bytes.as_span()};
  isolate->SetData(0, &input);
  v8::Local<v8::Value> result;
  if (!Run(context, "WebAssembly.compileStreaming(Promise.resolve(null))")
           .ToLocal(&result) || !result->IsPromise()) {
    isolate->SetData(0, nullptr);
    return false;
  }
  auto promise = result.As<v8::Promise>();
  const auto deadline = std::chrono::steady_clock::now() + kDeadline;
  while (promise->State() == v8::Promise::kPending &&
         std::chrono::steady_clock::now() < deadline) {
    bool ran_task = v8::platform::PumpMessageLoop(platform, isolate);
    isolate->PerformMicrotaskCheckpoint();
    if (!ran_task) std::this_thread::sleep_for(1ms);
  }
  isolate->SetData(0, nullptr);
  if (promise->State() != v8::Promise::kFulfilled ||
      !promise->Result()->IsWasmModuleObject()) {
    return false;
  }
  auto module = promise->Result().As<v8::WasmModuleObject>();
  if (bytes.empty()) {
    auto compiled = module->GetCompiledModule();
    bytes = compiled.Serialize();
    if (bytes.empty() ||
        !v8::WasmModuleObject::FromCompiledModule(isolate, compiled).ToLocal(&module)) {
      return false;
    }
  } else if (!input.cache_accepted) {
    return false;
  }
  return context->Global()->Set(context, String(isolate, "wasmModule"), module)
             .FromMaybe(false) &&
         Run(context, "new WebAssembly.Instance(wasmModule).exports.answer()")
             .ToLocal(&result) &&
         result->Int32Value(context).FromMaybe(0) == 42;
}

using CodeCache = std::unique_ptr<v8::ScriptCompiler::CachedData>;

bool CheckCodeCache(v8::Local<v8::Context> context, CodeCache& cache) {
  auto* isolate = v8::Isolate::GetCurrent();
  const bool consume = cache != nullptr;
  v8::ScriptCompiler::Source source(String(isolate, kCachedScript), cache.release());
  v8::Local<v8::UnboundScript> script;
  if (!v8::ScriptCompiler::CompileUnboundScript(
           isolate, &source, consume ? v8::ScriptCompiler::kConsumeCodeCache
                                     : v8::ScriptCompiler::kNoCompileOptions)
           .ToLocal(&script)) {
    return false;
  }
  v8::Local<v8::Value> result;
  if (!script->BindToCurrentContext()->Run(context).ToLocal(&result) ||
      result->Int32Value(context).FromMaybe(0) != 42) {
    return false;
  }
  if (consume) return !source.GetCachedData()->rejected;
  cache.reset(v8::ScriptCompiler::CreateCodeCache(script));
  return cache && cache->length > 0;
}

size_t NearHeapLimit(void* data, size_t current, size_t) {
  ++*static_cast<std::atomic<unsigned>*>(data);
  return current + 16 * 1024 * 1024;
}

bool CheckNearHeapLimit(v8::Local<v8::Context> context) {
  auto* isolate = v8::Isolate::GetCurrent();
  std::atomic<unsigned> count{0};
  isolate->AddNearHeapLimitCallback(NearHeapLimit, &count);
  bool passed = !Run(context, "globalThis.retained = []").IsEmpty();
  for (int batch = 0; passed && count == 0 && batch < 64; ++batch) {
    passed = !Run(context, R"js(
      for (let i = 0; i < 2048; ++i) retained.push(new Array(128).fill(i));
    )js").IsEmpty();
  }
  isolate->RemoveNearHeapLimitCallback(NearHeapLimit, 0);
  return passed && count > 0;
}

struct LoopState {
  std::mutex mutex;
  std::condition_variable ready;
  bool started = false;
};

void SignalLoop(const v8::FunctionCallbackInfo<v8::Value>& info) {
  auto& state = *static_cast<LoopState*>(
      info.DataV2().As<v8::External>()->Value(kPointerTag));
  std::lock_guard lock(state.mutex);
  state.started = true;
  state.ready.notify_one();
}

bool CheckTermination(v8::Local<v8::Context> context) {
  auto* isolate = v8::Isolate::GetCurrent();
  LoopState state;
  v8::Local<v8::Function> signal;
  v8::Local<v8::Script> loop;
  auto name = String(isolate, "signalLoop");
  if (!v8::Function::New(context, SignalLoop,
                         v8::External::New(isolate, &state, kPointerTag)).ToLocal(&signal) ||
      !context->Global()->Set(context, name, signal).FromMaybe(false) ||
      !v8::Script::Compile(context, String(isolate, "signalLoop(); for (;;) {}"))
           .ToLocal(&loop)) {
    return false;
  }

  bool started = false;
  std::thread interrupt([&] {
    {
      std::unique_lock lock(state.mutex);
      started = state.ready.wait_for(lock, kDeadline, [&] { return state.started; });
    }
    isolate->TerminateExecution();
  });
  bool interrupted;
  {
    v8::TryCatch caught(isolate);
    const bool empty = loop->Run(context).IsEmpty();
    interrupt.join();
    interrupted = started && empty && caught.HasTerminated();
    isolate->CancelTerminateExecution();
  }
  v8::Local<v8::Value> result;
  return interrupted && context->Global()->Delete(context, name).FromMaybe(false) &&
         Run(context, "6 * 7").ToLocal(&result) &&
         result->Int32Value(context).FromMaybe(0) == 42;
}

bool RunIsolate(v8::Platform* platform, MmapAllocator& allocator,
                v8::OwnedBuffer& wasm, CodeCache& cache, bool consume) {
  v8::Isolate::CreateParams params;
  params.array_buffer_allocator = &allocator;
  params.constraints.set_max_old_generation_size_in_bytes(24 * 1024 * 1024);
  auto dispose = [](v8::Isolate* isolate) { isolate->Dispose(); };
  std::unique_ptr<v8::Isolate, decltype(dispose)> isolate(v8::Isolate::New(params));
  isolate->SetWasmStreamingCallback(StreamWasm);
  v8::Isolate::Scope isolate_scope(isolate.get());
  v8::HandleScope handles(isolate.get());
  auto context = v8::Context::New(isolate.get());
  v8::Context::Scope context_scope(context);
  if (consume) {
    return Check(CheckCodeCache(context, cache), "consume JS code cache") &&
           Check(CheckWasm(context, platform, wasm), "deserialize and execute streamed Wasm");
  }
  return Check(CheckFastApi(context), "optimized Fast API with callback data") &&
         Check(CheckArrayBuffer(context, allocator), "mmap-backed ArrayBuffer") &&
         Check(CheckWasm(context, platform, wasm), "stream, serialize and execute Wasm") &&
         Check(CheckCodeCache(context, cache), "generate JS code cache") &&
         Check(CheckTermination(context), "interrupt and resume JavaScript") &&
         Check(CheckNearHeapLimit(context), "near-heap-limit callback");
}

bool WaitForPromise(v8::Local<v8::Promise> promise, v8::Isolate* isolate,
                    v8::Platform* platform) {
  const auto deadline = std::chrono::steady_clock::now() + kDeadline;
  while (promise->State() == v8::Promise::kPending &&
         std::chrono::steady_clock::now() < deadline) {
    bool ran_task = v8::platform::PumpMessageLoop(platform, isolate);
    isolate->PerformMicrotaskCheckpoint();
    if (!ran_task) std::this_thread::sleep_for(1ms);
  }
  return promise->State() == v8::Promise::kFulfilled;
}

bool CheckProductionMaglevAsync(v8::Local<v8::Context> context,
                                v8::Platform* platform) {
  auto* isolate = v8::Isolate::GetCurrent();
  v8::Local<v8::Value> result;
  if (!Run(context, R"js(
    (async () => {
      function hotKernel(x, seed) {
        let acc = seed | 0;
        for (let i = 0; i < 64; ++i) {
          acc = (Math.imul(acc ^ (x + i), 31) + (i & 7)) | 0;
        }
        return acc;
      }
      async function asyncStep(index, seed) {
        let value = await Promise.resolve((index + 1) & 255);
        for (let i = 0; i < 8; ++i) value = hotKernel(value + i, seed ^ value);
        return value;
      }
      let checksum = 17;
      for (let round = 0; round < 600; ++round) {
        checksum = await asyncStep(round, checksum);
      }
      let syncCheck = 0;
      for (let i = 0; i < 8000; ++i) {
        syncCheck = (syncCheck + hotKernel(i, syncCheck)) | 0;
      }
      return (checksum ^ syncCheck) !== 0;
    })()
  )js").ToLocal(&result) || !result->IsPromise()) {
    return false;
  }
  auto promise = result.As<v8::Promise>();
  return WaitForPromise(promise, isolate, platform) && promise->Result()->IsTrue();
}

bool CheckProductionWasmFastApi(v8::Local<v8::Context> context,
                                v8::Platform* platform) {
  auto* isolate = v8::Isolate::GetCurrent();
  FastCalls calls{0, 0, isolate};
  const auto fast = v8::CFunction::Make(FastAnswer);
  auto function = v8::FunctionTemplate::New(
      isolate, SlowAnswer, v8::External::New(isolate, &calls, kPointerTag),
      {}, 1, v8::ConstructorBehavior::kThrow, v8::SideEffectType::kHasSideEffect,
      &fast);
  v8::Local<v8::Function> callback;
  auto tick_name = String(isolate, "prodTick");
  auto bytes_name = String(isolate, "prodWasmBytes");
  auto buffer = v8::ArrayBuffer::New(isolate, kProductionWasm.size());
  std::memcpy(buffer->GetBackingStore()->Data(), kProductionWasm.data(),
              kProductionWasm.size());
  auto view = v8::Uint8Array::New(buffer, 0, kProductionWasm.size());
  if (!function->GetFunction(context).ToLocal(&callback) ||
      !context->Global()->Set(context, tick_name, callback).FromMaybe(false) ||
      !context->Global()->Set(context, bytes_name, view).FromMaybe(false)) {
    return false;
  }
  constexpr int kWasmRounds = 60;
  constexpr int kWasmLoop = 2000;
  constexpr int kMaxJsRounds = 600;
  constexpr int kMinJsRounds = 20;
  constexpr int kJsLoop = 500;
  v8::Local<v8::Value> result;
  const bool setup = Run(context, R"js(
    globalThis.prodInstance = new WebAssembly.Instance(
      new WebAssembly.Module(prodWasmBytes), {env: {tick: prodTick}});
    globalThis.prodJsHot = function(n) {
      let sum = 0;
      for (let i = 0; i < n; ++i) sum += prodTick(i);
      return sum;
    };
    true;
  )js").ToLocal(&result) && result->IsTrue();
  bool passed = setup;
  for (int round = 0; passed && round < kWasmRounds; ++round) {
    passed = Run(context, "prodInstance.exports.run(2000)").ToLocal(&result) &&
             result->Int32Value(context).FromMaybe(0) == (kWasmLoop * (kWasmLoop + 1)) / 2;
    v8::platform::PumpMessageLoop(platform, isolate);
  }
  int js_rounds = 0;
  for (; passed && js_rounds < kMaxJsRounds; ++js_rounds) {
    passed = Run(context, "prodJsHot(500)").ToLocal(&result) &&
             result->Int32Value(context).FromMaybe(0) == (kJsLoop * (kJsLoop + 1)) / 2;
    v8::platform::PumpMessageLoop(platform, isolate);
    if (calls.fast > 0 && js_rounds + 1 >= kMinJsRounds) {
      ++js_rounds;
      break;
    }
    if (calls.fast == 0 && (js_rounds & 15) == 15) {
      std::this_thread::sleep_for(1ms);
    }
  }
  if (passed) {
    passed = Run(context, "prodInstance.exports.lazy()").ToLocal(&result) &&
             result->Int32Value(context).FromMaybe(0) == 42;
  }
  const int expected_calls = kWasmRounds * kWasmLoop + js_rounds * kJsLoop;
  passed = passed && calls.fast > 0 && (calls.fast + calls.slow) == expected_calls;
  const bool cleaned =
      context->Global()->Delete(context, tick_name).FromMaybe(false) &&
      context->Global()->Delete(context, bytes_name).FromMaybe(false) &&
      context->Global()->Delete(context, String(isolate, "prodInstance")).FromMaybe(false) &&
      context->Global()->Delete(context, String(isolate, "prodJsHot")).FromMaybe(false);
  return cleaned && passed;
}

bool CheckProductionStreamingWasm(v8::Local<v8::Context> context,
                                  v8::Platform* platform) {
  auto* isolate = v8::Isolate::GetCurrent();
  WasmInput input{{}};
  isolate->SetData(0, &input);
  v8::Local<v8::Value> result;
  if (!Run(context, "WebAssembly.compileStreaming(Promise.resolve(null))")
           .ToLocal(&result) || !result->IsPromise()) {
    isolate->SetData(0, nullptr);
    return false;
  }
  auto promise = result.As<v8::Promise>();
  const bool fulfilled = WaitForPromise(promise, isolate, platform);
  isolate->SetData(0, nullptr);
  if (!fulfilled || !promise->Result()->IsWasmModuleObject()) {
    return false;
  }
  return context->Global()->Set(context, String(isolate, "prodStreamModule"),
                                promise->Result())
             .FromMaybe(false) &&
         Run(context, "new WebAssembly.Instance(prodStreamModule).exports.answer()")
             .ToLocal(&result) &&
         result->Int32Value(context).FromMaybe(0) == 42;
}

bool RunProductionIsolate(v8::Platform* platform, MmapAllocator& allocator) {
  v8::Isolate::CreateParams params;
  params.array_buffer_allocator = &allocator;
  params.constraints.set_max_old_generation_size_in_bytes(32 * 1024 * 1024);
  auto dispose = [](v8::Isolate* isolate) { isolate->Dispose(); };
  std::unique_ptr<v8::Isolate, decltype(dispose)> isolate(v8::Isolate::New(params));
  isolate->SetWasmStreamingCallback(StreamWasm);
  v8::Isolate::Scope isolate_scope(isolate.get());
  v8::HandleScope handles(isolate.get());
  auto context = v8::Context::New(isolate.get());
  v8::Context::Scope context_scope(context);
  return Check(CheckProductionMaglevAsync(context, platform),
               "production Maglev/Turbolev async and Promise tier-up") &&
         Check(CheckProductionWasmFastApi(context, platform),
               "production Wasm lazy compilation and Fast API") &&
         Check(CheckArrayBuffer(context, allocator),
               "production mmap-backed ArrayBuffer") &&
         Check(CheckProductionStreamingWasm(context, platform),
               "production Liftoff streaming Wasm");
}

int RunMagmaSmoke(bool production_tiers) {
  if (production_tiers) {
    v8::V8::SetFlagsFromString("--wasm-lazy-compilation --wasm-fast-api");
  } else {
    v8::V8::SetFlagsFromString("--turbo-fast-api-calls --allow-natives-syntax "
                               "--no-maglev --no-concurrent-recompilation "
                               "--no-wasm-lazy-compilation --no-liftoff");
  }
  auto platform = v8::platform::NewDefaultPlatform(2);
  v8::V8::InitializePlatform(platform.get());
  v8::V8::Initialize();
  MmapAllocator allocator;
  bool passed = false;
  if (production_tiers) {
    passed = RunProductionIsolate(platform.get(), allocator);
  } else {
    v8::OwnedBuffer wasm;
    CodeCache cache;
    passed = RunIsolate(platform.get(), allocator, wasm, cache, false) &&
             RunIsolate(platform.get(), allocator, wasm, cache, true);
  }
  v8::V8::Dispose();
  v8::V8::DisposePlatform();
  return passed && Check(allocator.outstanding == 0, "mmap backing-store release") ? 0 : 1;
}

}  // namespace

// Export this entry point so Android's section GC retains the embedder path.
extern "C" __attribute__((visibility("default"))) int magma_v8_smoke() {
  return RunMagmaSmoke(false);
}

#if defined(MAGMA_V8_SMOKE_MAIN)
int main(int argc, char** argv) {
  if (argc == 1) return magma_v8_smoke();
  if (argc == 2 && std::strcmp(argv[1], "--production-tiers") == 0) {
    return RunMagmaSmoke(true);
  }
  std::fprintf(stderr, "Usage: %s [--production-tiers]\n", argv[0]);
  return 2;
}
#endif
