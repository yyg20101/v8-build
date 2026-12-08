#include <cstdio>
#include <memory>

#include "include/libplatform/libplatform.h"
#include "include/v8.h"

int main(int argc, char* argv[]) {
  if (!v8::V8::InitializeICUDefaultLocation(argv[0])) {
    std::fputs("Failed to initialize ICU\n", stderr);
    return 1;
  }

  auto platform = v8::platform::NewDefaultPlatform();
  v8::V8::InitializePlatform(platform.get());
  v8::V8::Initialize();

  std::unique_ptr<v8::ArrayBuffer::Allocator> allocator(
      v8::ArrayBuffer::Allocator::NewDefaultAllocator());
  v8::Isolate::CreateParams options;
  options.array_buffer_allocator = allocator.get();
  auto* isolate = v8::Isolate::New(options);
  int status = 1;
  {
    v8::Isolate::Scope isolate_scope(isolate);
    v8::HandleScope handles(isolate);
    auto context = v8::Context::New(isolate);
    v8::Context::Scope context_scope(context);
    v8::TryCatch error(isolate);

    auto source = v8::String::NewFromUtf8Literal(isolate, R"JS(
      if (new Intl.NumberFormat("en-US").format(1234.5) !== "1,234.5") {
        throw new Error("ICU formatting failed");
      }
      if (Temporal.PlainDate.from("2026-12-07").add({ days: 1 }).day !== 8) {
        throw new Error("Temporal date arithmetic failed");
      }
      "Hello, World!";
    )JS");
    v8::Local<v8::Script> script;
    v8::Local<v8::Value> result;
    if (v8::Script::Compile(context, source).ToLocal(&script) &&
        script->Run(context).ToLocal(&result)) {
      v8::String::Utf8Value text(isolate, result);
      std::printf("%s\nV8 %s\n", *text, v8::V8::GetVersion());
      status = 0;
    } else if (error.HasCaught()) {
      v8::String::Utf8Value text(isolate, error.Exception());
      std::fprintf(stderr, "%s\n", *text);
    }
  }

  isolate->Dispose();
  v8::V8::Dispose();
  v8::V8::DisposePlatform();
  return status;
}
