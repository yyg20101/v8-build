#include <memory>

#include "libplatform/libplatform.h"
#include "v8.h"

// Export this entry point so Android's section GC retains the embedder path.
extern "C" __attribute__((visibility("default"))) int magma_v8_smoke() {
  auto platform = v8::platform::NewDefaultPlatform();
  v8::V8::InitializePlatform(platform.get());
  v8::V8::Initialize();
  std::unique_ptr<v8::ArrayBuffer::Allocator> allocator(
      v8::ArrayBuffer::Allocator::NewDefaultAllocator());
  v8::Isolate::CreateParams params;
  params.array_buffer_allocator = allocator.get();
  v8::Isolate* isolate = v8::Isolate::New(params);
  bool passed = false;
  {
    v8::Isolate::Scope isolate_scope(isolate);
    v8::HandleScope handles(isolate);
    auto context = v8::Context::New(isolate);
    v8::Context::Scope context_scope(context);
    auto source = v8::String::NewFromUtf8Literal(
        isolate,
        "6 * 7 === 42 && WebAssembly.validate("
        "Uint8Array.of(0x00, 0x61, 0x73, 0x6d, 1, 0, 0, 0))");
    v8::Local<v8::Script> script;
    v8::Local<v8::Value> result;
    passed = v8::Script::Compile(context, source).ToLocal(&script) &&
             script->Run(context).ToLocal(&result) && result->IsTrue();
  }
  isolate->Dispose();
  v8::V8::Dispose();
  v8::V8::DisposePlatform();
  return passed ? 0 : 1;
}

#if defined(MAGMA_V8_SMOKE_MAIN)
int main() {
  return magma_v8_smoke();
}
#endif
