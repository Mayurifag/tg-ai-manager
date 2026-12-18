set -eu

curl -fsSL https://static.crates.io/crates/transcribe-cpp-sys/transcribe-cpp-sys-0.6.0.crate -o source.tar.gz
echo '7f20aca77f01e07a7080ee850286b03518e65514b7478348287d2c7a7c69473e  source.tar.gz' | sha256sum -c -
tar -xzf source.tar.gz --strip-components=1
emcmake cmake -B build -DTRANSCRIBE_BUILD_TESTS=OFF -DTRANSCRIBE_BUILD_EXAMPLES=OFF \
	-DCMAKE_CXX_FLAGS="-msimd128 -fwasm-exceptions" -DCMAKE_C_FLAGS=-msimd128 \
	-DCMAKE_ARCHIVE_OUTPUT_DIRECTORY="$PWD/lib"
cmake --build build --parallel 6 --target transcribe
mkdir /out
cat LICENSE ggml/LICENSE THIRD-PARTY-LICENSES.md >/out/licenses.txt
