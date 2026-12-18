#include <emscripten.h>
#include <transcribe.h>
#include <cstdio>

extern "C" EMSCRIPTEN_KEEPALIVE
int recognize(const float *samples, int count) {
    transcribe_model_load_params load;
    transcribe_model_load_params_init(&load);
    load.no_mmap = true;
    transcribe_session_params params;
    transcribe_session_params_init(&params);
    params.n_threads = 1;
    transcribe_session *session = nullptr;
    auto status = transcribe_open("model.gguf", &load, &params, &session);
    std::remove("model.gguf");
    if (status != TRANSCRIBE_OK) return status;

    status = transcribe_run(session, samples, count, nullptr);
    if (status == TRANSCRIBE_OK) {
        EM_ASM({ postMessage({ text: UTF8ToString($0) }); }, transcribe_full_text(session));
    }
    transcribe_session_free(session);
    return status;
}
