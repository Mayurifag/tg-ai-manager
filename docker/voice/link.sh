set -eu

em++ -O3 -msimd128 -fwasm-exceptions -Iinclude voice.cpp lib/*.a \
	-sALLOW_MEMORY_GROWTH -sENVIRONMENT=worker -sMODULARIZE -sEXPORTED_FUNCTIONS=_malloc \
	-sEXPORTED_RUNTIME_METHODS=FS,HEAPF32 -o /out/engine.mjs
